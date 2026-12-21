"""The daily routine as a few MCP tools. Each one chains skill scripts; none places orders.

  morning_routine   8:45-9:10  calendar -> circuit breaker -> regime + exposure -> levels
  scan_and_plan     9:30-11:30 ORB scan -> plan.json -> time machine -> sizer -> circuit breaker
  log_trade         after you place the order yourself in Dhan
  check_trade       in the trade: Dhan positions -> exit manager, plus OI build-up
  end_of_day        after 15:30: reconcile journal with Dhan, breaker, swing screeners
  weekly_review / monthly_review

Today's results are kept in ~/.nse-trading/session/<date>.json so later steps
use the morning's size factor without asking again.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from nse_core import plan as PL
from nse_core.plan import home
from nse_core.timeutil import now_ist

from . import paper as PT
from .registry import SkillTool
from .runner import data_delay, market_status, run_script, save_report

EVENT_HALF_SIZE = {"high", "expiry"}
INDEX_SYMBOLS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "NIFTY 50", "NIFTY BANK"}


TRADE_AS = {"futures": None, "option_buy": "buy", "option_sell": "sell", "option_spread": "spread"}
OPTION_LABEL = {"option_buy": "index options: buy CE on a long signal, PE on a short",
                "option_sell": "index options: sell PE on a long signal, CE on a short (naked, intraday only)",
                "option_spread": "index options: credit spread in the signal's direction (hedged, may be held overnight)"}


def orb_instrument(symbols: str, orb_args: list[str] | None = None, trade_as: str = "futures") -> str:
    """What the ORB scan trades for these symbols (the scanner's own defaults)."""
    if trade_as in OPTION_LABEL:
        return OPTION_LABEL[trade_as]
    syms = {x.strip().upper() for x in symbols.split(",") if x.strip()}
    if syms and syms <= INDEX_SYMBOLS:
        return "index futures (front month)"
    if "--stock-futures" in (orb_args or []):
        return "stock futures (front month)" if not syms & INDEX_SYMBOLS else "index and stock futures"
    return "stocks, cash intraday" if not syms & INDEX_SYMBOLS else "index futures and cash stocks"


class Workflows:
    def __init__(self, tools: dict[str, SkillTool], runner=run_script):
        self.t = tools
        self.run_script = runner

    # ---- helpers ---------------------------------------------------------
    def run(self, key: str, args: list[str], **kw) -> dict:
        t = self.t[key]
        return self.run_script(t.script, args, json_flag=t.json_flag, uses_market_data=t.uses_market_data,
                               name=t.name, **kw)

    @staticmethod
    def session_path(day: str | None = None) -> Path:
        return home() / "session" / f"{day or now_ist().date().isoformat()}.json"

    def session(self) -> dict:
        p = self.session_path()
        return json.loads(p.read_text()) if p.exists() else {}

    def save_session(self, **kv) -> dict:
        s = self.session()
        s.update(kv)
        p = self.session_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(s, indent=2, default=str))
        return s

    @staticmethod
    def _envelope(name: str, uses_market: bool, steps: dict, summary: dict, save: bool) -> dict:
        now = now_ist()
        out = {"tool": name, "generated_at": now.isoformat(timespec="seconds"),
               "data_delay": data_delay(uses_market, now), "market": market_status(now),
               "summary": summary, "steps": steps,
               "reminder": "Analysis only. Nothing here places, changes or cancels an order."}
        if save:
            out["report_path"] = str(save_report(name, out, now))
        return out

    @staticmethod
    def _dump(res: dict, name: str) -> str | None:
        """Save a step's JSON result for skills that read files (exposure coach)."""
        if not res.get("ok") or "result" not in res:
            return None
        p = home() / "regime" / f"{name}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(res["result"], indent=2, default=str))
        return str(p)

    # ---- 1-4: before the open ---------------------------------------------
    def morning_routine(self, capital: float, symbols: str = "NIFTY,BANKNIFTY", style: str = "intraday",
                        include_breadth: bool = False, breadth_universe: str = "nifty50",
                        flows_args: list[str] | None = None, save: bool = True) -> dict:
        steps: dict[str, Any] = {}
        today = now_ist().date().isoformat()

        cal = self.run("nse-economic-calendar", ["--days", "3"])
        steps["calendar"] = cal
        events_today = [e for e in (cal.get("result") or {}).get("events", []) if str(e.get("date")) == today]
        event_flags = [e for e in events_today if e.get("impact") in EVENT_HALF_SIZE or e.get("impact") == "holiday"]
        holiday = any(e.get("impact") == "holiday" for e in events_today)
        event_factor = 0.5 if any(e.get("impact") in EVENT_HALF_SIZE for e in events_today) else 1.0

        cb = self.run("nse-drawdown-circuit-breaker", ["--capital", capital])
        steps["circuit_breaker"] = cb
        cbr = cb.get("result") or {}
        decision = cbr.get("decision", "UNKNOWN")
        summary: dict[str, Any] = {"date": today, "decision": decision,
                                   "events_today": [f"{e.get('time') or ''} {e.get('event')} ({e.get('impact')})".strip()
                                                    for e in events_today],
                                   "event_size_factor": event_factor}
        if holiday:
            summary["note"] = "NSE holiday today: no trading."
        if decision == "HALT" or holiday:
            summary.update(size_factor=0.0, trade_today=False,
                           why=cbr.get("reasons") or ["holiday"])
            self.save_session(morning=summary)
            return self._envelope("morning_routine", True, steps, summary, save)

        regime_files: list[str] = []
        for key, args, fname in (("nse-uptrend-analyzer", [], "trend"), ("nse-ftd-detector", [], "ftd"),
                                 ("nse-vix-regime", [], "vix"), ("nse-sector-rotation", [], "sectors")):
            r = self.run(key, args)
            steps[fname] = r
            f = self._dump(r, fname)
            if f:
                regime_files += [f"--{fname}", f]
        if include_breadth:
            r = self.run("nse-market-breadth", ["--universe", breadth_universe])
            steps["breadth"] = r
            f = self._dump(r, "breadth")
            if f:
                regime_files += ["--breadth", f]
        if flows_args:
            r = self.run("nse-fii-dii-flows", flows_args)
            steps["flows"] = r
            f = self._dump(r, "flows")
            if f:
                regime_files += ["--flows", f]
        cbf = self._dump(cb, "circuit")
        if cbf:
            regime_files += ["--circuit", cbf]
        ex = self.run("nse-exposure-coach", regime_files + ["--style", style])
        steps["exposure"] = ex
        exr = ex.get("result") or {}
        exposure_factor = exr.get("size_factor", 1.0) if ex.get("ok") else 1.0

        levels = {}
        for sym in [s.strip() for s in symbols.split(",") if s.strip()]:
            levels[sym] = self.run("nse-technical-analyst", ["--symbol", sym])
        steps["levels"] = levels

        size_factor = round(min(float(cbr.get("size_factor", 1.0)), float(exposure_factor), event_factor), 2)
        summary.update(
            size_factor=size_factor, trade_today=size_factor > 0,
            exposure_pct=exr.get("exposure_pct"), stance=exr.get("stance"), bias=exr.get("bias"),
            max_new_risk_today_rs=cbr.get("max_new_risk_today_rs"),
            factors={"circuit_breaker": cbr.get("size_factor"), "exposure": exposure_factor, "events": event_factor},
            failed_steps=[k for k, v in steps.items() if isinstance(v, dict) and v.get("ok") is False])
        self.save_session(morning=summary, capital=capital)
        return self._envelope("morning_routine", True, steps, summary, save)

    # ---- 5-7: open to 11:30 --------------------------------------------------
    def scan_and_plan(self, capital: float | None = None, symbols: str = "NIFTY,BANKNIFTY", risk_pct: float = 0.5,
                      pick: str | None = None, side: str | None = None, orb_args: list[str] | None = None,
                      allow_coin_flip: bool = False, save: bool = True, paper: bool = False,
                      trade_as: str = "futures", option_strike: str | None = None, spread_wing: int = 2,
                      margin_per_lot: float | None = None, order_flow: str = "gate") -> dict:
        """order_flow: gate (AGAINST skips the trade), warn (show it only) or off."""
        if trade_as not in TRADE_AS:
            raise ValueError(f"trade_as must be one of {', '.join(TRADE_AS)}")
        sess = self.session()
        capital = capital or sess.get("capital")
        if not capital:
            raise ValueError("give capital (or run morning_routine first)")
        steps: dict[str, Any] = {}
        morning = sess.get("morning") or {}
        if morning and not morning.get("trade_today", True):
            return self._envelope("scan_and_plan", False, {}, {
                "result": "NO TRADE", "why": "morning routine said HALT / no trading today"}, save)
        base = ["--symbols", symbols] + list(orb_args or [])
        scan = self.run("nse-orb-scanner", base)
        steps["scan"] = scan
        results = (scan.get("result") or {}).get("results", [])
        trig = [r for r in results if r.get("state") == "TRIGGERED"]
        target = pick or (trig[0]["symbol"] if trig else None)
        summary: dict[str, Any] = {"instrument": orb_instrument(symbols, orb_args, trade_as),
                                   "states": {r["symbol"]: r.get("state") for r in results}}
        if not target:
            summary.update(result="WAIT", why="no TRIGGERED setup yet; re-run after the next 5-minute bar (cut-off 11:30)")
            return self._envelope("scan_and_plan", True, steps, summary, save)
        wp = self.run("nse-orb-scanner", base + ["--write-plan", target] + (["--side", side] if side else []))
        steps["write_plan"] = wp
        if not wp.get("ok"):
            summary.update(result="ERROR", why=wp.get("error"))
            return self._envelope("scan_and_plan", True, steps, summary, save)
        tm = self.run("nse-intraday-time-machine", ["--write"])
        steps["time_machine"] = tm
        verdict = (tm.get("result") or {}).get("verdict")
        summary.update(symbol=target, verdict=verdict, why_verdict=(tm.get("result") or {}).get("why"))
        if verdict in ("UNFAVOURABLE", "NO TRADE") or (verdict == "COIN FLIP" and not allow_coin_flip):
            summary.update(result="SKIP", why=f"time machine: {verdict}")
            return self._envelope("scan_and_plan", True, steps, summary, save)
        if order_flow != "off":
            of = self.run("nse-order-flow", ["--from-plan", "--write"])
            steps["order_flow"] = of
            ofr = of.get("result") or {}
            if of.get("ok"):
                summary["order_flow"] = {"verdict": ofr.get("verdict"), "why": ofr.get("why")}
                if ofr.get("verdict") == "AGAINST" and order_flow == "gate":
                    summary.update(result="SKIP", why="order flow runs against the signal: " + "; ".join(ofr.get("why") or []))
                    return self._envelope("scan_and_plan", True, steps, summary, save)
            else:
                of["expected"] = True  # no depth/bars (e.g. offline data): note it, don't block the trade
                summary["order_flow"] = {"verdict": "UNAVAILABLE", "why": [str(of.get("error"))[:200]]}
        if TRADE_AS[trade_as]:
            if target.upper() not in INDEX_SYMBOLS:
                summary.update(result="ERROR", why=f"option trades are for index symbols only; {target} is a stock")
                return self._envelope("scan_and_plan", True, steps, summary, save)
            op_args = ["--from-plan", "--mode", TRADE_AS[trade_as]]
            if option_strike:
                op_args += ["--strike", option_strike]
            if trade_as == "option_spread":
                op_args += ["--wing", spread_wing]
            op = self.run("nse-options-strategy-advisor:option_plan", op_args)
            steps["option_plan"] = op
            if not op.get("ok"):
                summary.update(result="ERROR", why=f"option plan: {op.get('error')}")
                return self._envelope("scan_and_plan", True, steps, summary, save)
            o = op.get("result") or {}
            summary["option"] = {k: o.get(k) for k in ("contract", "entry", "stop", "target", "delta", "stop_note",
                                                       "holding", "max_loss_per_lot_rs", "expiry") if o.get(k) is not None}
        factor = morning.get("size_factor")
        sz_args = ["plan", "--capital", capital, "--risk-pct", risk_pct]
        if factor is not None:
            sz_args += ["--size-factor", factor]
        if margin_per_lot:
            sz_args += ["--margin-per-lot", margin_per_lot]
        sz = self.run("nse-position-sizer", sz_args)
        steps["size"] = sz
        cb = self.run("nse-drawdown-circuit-breaker", ["--capital", capital, "--plan"])
        steps["risk_check"] = cb
        pc = (cb.get("result") or {}).get("plan_check") or {}
        summary.update(result=pc.get("result", "CHECK"), risk_check=pc.get("why"), ticket=self.ticket(),
                       next="Place the order yourself in Dhan, then call log_trade.")
        if paper and summary["result"] in ("PASS", "REDUCE"):
            pt = self.paper_take(save=False)
            steps["paper_take"] = pt
            summary["paper_trade"] = pt["summary"]
            summary["next"] = ("Paper trade taken: no order sent. The in-trade check follows it and closes it on the "
                               "exit rules or at 15:15." if pt["summary"].get("ok") else
                               f"Paper trade not taken: {pt['summary'].get('error')}")
        return self._envelope("scan_and_plan", True, steps, summary, save)

    @staticmethod
    def ticket() -> dict:
        """The order to place by hand, from the latest plan.json."""
        try:
            p = PL.load()
        except (FileNotFoundError, ValueError) as e:
            return {"error": str(e)}
        size = p.get("size") or {}
        t = {"plan_id": p.get("id"), "symbol": p.get("symbol"), "contract": p.get("contract") or p.get("symbol"),
             "instrument": p.get("instrument"), "side": p.get("side"), "entry": p.get("entry"), "stop": p.get("stop"),
             "target": p.get("target"), "lots": size.get("lots") or p.get("lots"),
             "quantity": size.get("quantity") or p.get("qty"), "risk_rs": size.get("risk_rs"),
             "square_off": p.get("square_off")}
        if p.get("option"):
            t["option"] = {k: v for k, v in p["option"].items() if k in ("strike", "option_type", "expiry", "wing_strike")}
        if p.get("legs"):
            t["legs"] = ", ".join(f"{l['action']} {int(l['strike'])} {l['option_type']} @ {l.get('price')}" for l in p["legs"])
        if isinstance(p.get("order_flow"), dict):
            t["order_flow"] = p["order_flow"].get("verdict")
        if p["instrument"] == "option":
            t["holding"] = "may be held overnight (hedged)" if p.get("intraday") is False else "intraday: square off by 15:15"
        return {k: v for k, v in t.items() if v is not None}

    # ---- 8: log it -----------------------------------------------------------------
    def log_trade(self, from_plan: bool = True, args: list[str] | None = None) -> dict:
        a = ["add", "--plan"] if from_plan and not args else ["add", *(args or [])]
        return self.run("nse-trade-journal", a)

    # ---- 9: in the trade -----------------------------------------------------------
    def check_trade(self, underlying: str = "NIFTY", use_dhan_positions: bool = True,
                    plan_ltp: float | None = None, save: bool = False) -> dict:
        steps: dict[str, Any] = {}
        summary: dict[str, Any] = {}
        pos_file = str(home() / "positions.json")
        used = None
        if use_dhan_positions:
            pf = self.run("nse-portfolio", ["positions", "--write-positions", pos_file])
            steps["dhan_positions"] = pf
            exits = (pf.get("result") or {}).get("exit_positions") if pf.get("ok") else None
            if exits:
                used = "dhan"
                steps["exit"] = self.run("nse-exit-manager", ["--positions", pos_file, "--live", "--update"])
            summary["day_pnl"] = (pf.get("result") or {}).get("day_pnl")
            unlogged = [{k: x.get(k) for k in ("security_id", "contract", "instrument", "side", "qty", "entry", "stop")}
                        for x in exits or [] if str(x.get("id", "")).startswith("dhan-")]
            if unlogged:
                summary["unlogged"] = unlogged
            if (pf.get("result") or {}).get("warnings"):
                summary["warnings"] = pf["result"]["warnings"]
        paper_res = self.paper_check(save=False) if PT.open_positions() else None
        if paper_res is not None:
            steps["paper"] = paper_res
            summary["paper"] = paper_res["summary"]
            if used is None:
                used = "paper"
                steps["exit"] = {"ok": True, "result": paper_res["summary"].get("checked", [])}
        if used is None:
            args = ["--plan", "--update"] + (["--ltp", plan_ltp] if plan_ltp is not None else ["--live"])
            steps["exit"] = self.run("nse-exit-manager", args)
            used = "plan"
        steps["oi"] = self.run("nse-intraday-oi-monitor", ["futures", "--underlying", underlying])
        if not steps["oi"].get("ok") and market_status() != "open":
            # outside market hours there are no fresh intraday OI bars: that is expected, not a failure
            steps["oi"]["expected"] = True
            summary["oi_note"] = "no intraday OI outside market hours"
        ex = steps["exit"].get("result") or []
        summary.update(source=used, actions=[{k: r.get(k) for k in ("id", "contract", "ltp", "action", "reason", "new_stop")}
                                             for r in ex] if isinstance(ex, list) else ex,
                       oi_read=(steps["oi"].get("result") or {}).get("read") or (steps["oi"].get("result") or {}).get("recent"),
                       square_off="15:15 IST")
        return self._envelope("check_trade", True, steps, summary, save)

    def log_unlogged(self, security_id: str, stop: float, target: float | None = None) -> dict:
        """Journal a position that is open at Dhan but not in the journal, with your stop (and target).
        Reads the position fresh from Dhan, so quantity and average price are the broker's."""
        pf = self.run("nse-portfolio", ["positions"])
        exits = (pf.get("result") or {}).get("exit_positions") if pf.get("ok") else None
        if exits is None:
            return {"ok": False, "error": f"could not read Dhan positions: {pf.get('error')}"}
        pos = next((x for x in exits if str(x.get("security_id")) == str(security_id)), None)
        if not pos:
            return {"ok": False, "error": f"no open Dhan position with security id {security_id}"}
        if not str(pos.get("id", "")).startswith("dhan-"):
            return {"ok": False, "error": f"{pos.get('contract')} is already in the journal ({pos.get('id')})"}
        stop, entry, side = float(stop), float(pos["entry"]), pos["side"]
        if (stop >= entry) if side == "long" else (stop <= entry):
            return {"ok": False, "error": f"for a {side} position the stop must be {'below' if side == 'long' else 'above'} "
                                          f"the entry {entry}"}
        contract = str(pos["contract"])
        args = ["add", "--underlying", contract.split("-")[0].split(" ")[0], "--instrument", pos["instrument"],
                "--contract", contract, "--side", side, "--qty", int(pos["qty"]), "--entry", entry, "--stop", stop,
                "--tags", f"sid:{security_id}", "--setup", "logged from Dhan"]
        if target not in (None, ""):
            args += ["--target", float(target)]
        res = self.run("nse-trade-journal", args)
        return {"ok": bool(res.get("ok")), "contract": contract, "side": side, "qty": pos["qty"], "entry": entry,
                "stop": stop, "error": res.get("error"), "result": res.get("result")}

    # ---- paper trading: simulated fills, no orders -----------------------------------
    def _exit_check(self, pos_file: Path, update: bool) -> dict:
        return self.run("nse-exit-manager", ["--positions", str(pos_file), "--live"] + (["--update"] if update else []))

    def paper_take(self, ltp: float | None = None, save: bool = True) -> dict:
        """Take the latest plan as a paper trade, filled at the live price (or the plan's entry if there is none)."""
        steps: dict[str, Any] = {}
        try:
            p = PL.load()
        except (FileNotFoundError, ValueError) as e:
            return self._envelope("paper_take", True, steps, {"ok": False, "error": str(e)}, save)
        if ltp is None:
            qty, _ = PT.plan_quantity(p)
            probe = PT.position_from_plan(p, qty or 1, now_ist())
            tmp = PT.paper_dir() / "probe.json"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps([probe]))
            q = self._exit_check(tmp, update=False)
            steps["live_price"] = q
            got = q.get("result") if q.get("ok") else None
            if isinstance(got, list) and got:
                ltp = got[0].get("ltp")
            tmp.unlink(missing_ok=True)
        res = PT.take(p, ltp)
        summary = ({"ok": True, **{k: res["position"].get(k) for k in ("id", "contract", "side", "qty", "entry", "stop",
                                                                         "target", "fill", "qty_note")}}
                   if res.get("ok") else res)
        return self._envelope("paper_take", True, steps, summary, save)

    def paper_check(self, save: bool = False) -> dict:
        """Follow open paper trades with live prices; close the ones the exit manager says EXIT (stop, target,
        trail, 15:15 square-off)."""
        steps: dict[str, Any] = {}
        if not PT.open_positions():
            return self._envelope("paper_check", False, steps, {"open": 0, "checked": [], "closed": []}, save)
        ex = self._exit_check(PT.positions_file(), update=True)
        steps["exit"] = ex
        results = ex.get("result") if ex.get("ok") and isinstance(ex.get("result"), list) else []
        done = PT.apply_checks(results)
        checked = [{**{k: r.get(k) for k in ("id", "contract", "ltp", "action", "reason", "new_stop", "pnl_rs")},
                    "paper": True} for r in results]
        summary = {"open": len(done["open"]), "checked": checked,
                   "closed": [{k: c.get(k) for k in ("contract", "exit", "exit_reason", "net_pnl", "r_multiple")}
                              for c in done["closed"]]}
        if not ex.get("ok"):
            summary["error"] = ex.get("error")
        return self._envelope("paper_check", True, steps, summary, save)

    def paper_close(self, pid: str, price: float | None = None, save: bool = True) -> dict:
        """Close a paper trade by hand at `price`, or at the live price."""
        steps: dict[str, Any] = {}
        if price is None:
            pos = next((r for r in PT.open_positions() if r.get("id") == pid), None)
            if pos:
                tmp = PT.paper_dir() / "probe.json"
                tmp.write_text(json.dumps([pos]))
                q = self._exit_check(tmp, update=False)
                steps["live_price"] = q
                got = q.get("result") if q.get("ok") else None
                price = got[0].get("ltp") if isinstance(got, list) and got else None
                tmp.unlink(missing_ok=True)
                if price is None:
                    price = pos.get("last_ltp")
        if price is None:
            res = {"ok": False, "error": "no live price: give the exit price"}
        else:
            res = PT.close(pid, price, "closed by hand")
        return self._envelope("paper_close", True, steps, res, save)

    @staticmethod
    def paper_status() -> dict:
        return PT.status()

    # ---- 10: after the close ---------------------------------------------------------
    def end_of_day(self, capital: float | None = None, universe: str = "nifty50", reconcile: bool = True,
                   swing: bool = True, breakout_symbols: str | None = None, save: bool = True) -> dict:
        capital = capital or self.session().get("capital")
        steps: dict[str, Any] = {}
        if reconcile:
            steps["reconcile"] = self.run("nse-portfolio", ["reconcile", "--apply"])
        steps["journal_today"] = self.run("nse-trade-journal", ["stats", "--since", now_ist().date().isoformat()])
        if capital:
            steps["circuit_breaker"] = self.run("nse-drawdown-circuit-breaker", ["--capital", capital])
        if swing:
            steps["relative_strength"] = self.run("nse-relative-strength", ["--universe", universe])
            vcp = self.run("nse-vcp-screener", ["--universe", universe])
            steps["vcp"] = vcp
            vf = self._dump(vcp, "vcp")
            if vf and capital:
                steps["breakout_plans"] = self.run("nse-breakout-planner", ["--from-vcp", vf, "--capital", capital])
        if breakout_symbols and capital:
            steps["breakout_symbols"] = {s: self.run("nse-breakout-planner", ["--symbol", s, "--capital", capital])
                                         for s in breakout_symbols.split(",") if s.strip()}
        rec = (steps.get("reconcile") or {}).get("result") or {}
        summary = {"journal_in_sync": rec.get("in_sync"), "unlogged": rec.get("unlogged"),
                   "closed_in_journal": rec.get("closed_in_journal"),
                   "tomorrow_decision": ((steps.get("circuit_breaker") or {}).get("result") or {}).get("decision"),
                   "paper_today": PT.stats(now_ist().date().isoformat()) if PT.closed_trades() or PT.open_positions() else None,
                   "vcp_candidates": [x.get("symbol") for x in (((steps.get("vcp") or {}).get("result") or {}).get("vcp") or [])]}
        return self._envelope("end_of_day", True, steps, summary, save)

    def weekly_review(self, capital: float | None = None, save: bool = True) -> dict:
        capital = capital or self.session().get("capital")
        steps = {"digest": self.run("nse-weekly-digest", ["--capital", capital] if capital else []),
                 "sectors": self.run("nse-sector-rotation", [])}
        return self._envelope("weekly_review", True, steps, {}, save)

    def monthly_review(self, capital: float | None = None, save: bool = True) -> dict:
        capital = capital or self.session().get("capital")
        steps = {"backtest_journal": self.run("nse-backtest-expert", ["--journal"] + (["--capital", capital] if capital else [])),
                 "stats_by_setup": self.run("nse-trade-journal", ["stats", "--by", "setup"])}
        return self._envelope("monthly_review", False, steps,
                              {"next": "Use edge_research to test a rule and fno_tax_helper for tax."}, save)
