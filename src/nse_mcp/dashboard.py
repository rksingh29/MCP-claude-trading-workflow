"""Local workflow dashboard: today's trading routine, step by step, in the browser.

  nse-mcp --dashboard [--port 8765] [--no-browser]
  (double-clicking nse-mcp.exe opens it too)

Serves on 127.0.0.1 only. Every request must carry the per-launch key that is
in the URL the browser opens, so other web pages can't drive it. Steps run the
same workflow tools Claude uses; results are saved as reports in
~/.nse-trading/reports and shown here. Nothing places, changes or cancels an order.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import traceback
import webbrowser
from collections import deque
from datetime import datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from nse_core import journal as J
from nse_core.dhan_client import credentials
from nse_core.plan import home
from nse_core.timeutil import IST, now_ist

from . import __version__
from . import dhan_auth
from . import paper as PT
from .registry import by_skill, discover
from .runner import market_status, run_script, save_report
from .workflows import TRADE_AS, Workflows

# id, title, tool, IST window (start, end) or None, cadence, what it does
STEPS = [
    ("pre-open", "Before the open", "morning_routine", ("08:45", "09:10"), "daily",
     "Economic calendar, circuit breaker, market regime and exposure, CPR and pivots. Sets today's size factor."),
    ("open", "Scan and plan", "scan_and_plan", ("09:30", "11:30"), "daily",
     "ORB scan, plan for a triggered setup, time machine, position size, risk check. Gives you a ticket."),
    ("log", "Log the trade", "log_trade", None, "daily",
     "After you place the order yourself in Dhan: journal entry from the plan."),
    ("in-trade", "In the trade", "check_trade", ("09:30", "15:15"), "daily",
     "Dhan positions through the exit manager (hold, trail, tighten, exit) plus OI build-up. Square-off 15:15."),
    ("close", "After the close", "end_of_day", ("15:30", "23:59"), "daily",
     "Reconcile the journal with Dhan, today's stats, tomorrow's circuit breaker, swing screens, breakout plans."),
    ("weekly", "Weekly review", "weekly_review", None, "weekly",
     "Process review from the journal and sector rotation."),
    ("monthly", "Monthly review", "monthly_review", None, "monthly",
     "Journal trades re-costed with charges and slippage, stats by setup."),
]
STEP_BY_ID = {s[0]: s for s in STEPS}
ALERT_ACTIONS = ("EXIT", "TRAIL", "TIGHTEN", "SET STOP")


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def reports_dir() -> Path:
    return home() / "reports"


def latest_report(tool: str, since: datetime) -> tuple[Path, dict] | None:
    d = reports_dir()
    if not d.exists():
        return None
    best = None
    for p in sorted(d.glob(f"*_{tool}.json"), reverse=True):
        try:
            when = datetime.strptime(p.name[:15], "%Y-%m-%d_%H%M").replace(tzinfo=IST)
        except ValueError:
            continue
        if when >= since:
            best = p
        break
    if not best:
        return None
    try:
        return best, json.loads(best.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _since(cadence: str, now: datetime) -> datetime:
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if cadence == "weekly":
        return day0 - timedelta(days=now.weekday())
    if cadence == "monthly":
        return day0.replace(day=1)
    return day0


def step_status(step, now: datetime, report: dict | None, running: bool, market: str) -> str:
    _, _, _, window, cadence, _ = step
    if running:
        return "running"
    if report and not (report.get("summary") or {}).get("idle"):
        return "failed" if report.get("ok") is False else "done"
    if cadence != "daily":
        return "due" if (cadence == "weekly" and now.weekday() >= 4) or (cadence == "monthly" and now.day >= 25) else "upcoming"
    if market in ("weekend", "holiday"):
        return "rest"
    if not window:
        return "when needed"
    start, end = _t(window[0]), _t(window[1])
    t = now.time()
    if t < start:
        return "upcoming"
    if t <= end:
        return "now"
    return "missed"


def _brief(tool: str, rep: dict) -> dict:
    """The few lines worth showing on a step card."""
    s = rep.get("summary") or {}
    if tool == "morning_routine":
        return {k: s.get(k) for k in ("decision", "size_factor", "exposure_pct", "bias", "events_today",
                                      "max_new_risk_today_rs", "note") if s.get(k) not in (None, [], "")}
    if tool == "scan_and_plan":
        return {k: s.get(k) for k in ("instrument", "result", "why", "symbol", "verdict", "order_flow", "option", "risk_check",
                                      "ticket", "paper_trade", "states") if s.get(k) not in (None, {}, "")}
    if tool == "check_trade":
        b = {k: s.get(k) for k in ("actions", "day_pnl", "oi_read", "oi_note", "warnings") if s.get(k) not in (None, [])}
        if s.get("paper") and s.get("source") != "paper":
            b["paper"] = s["paper"].get("checked")
        if s.get("paper", {}).get("closed"):
            b["paper_closed"] = s["paper"]["closed"]
        return b
    if tool == "end_of_day":
        return {k: v for k, v in s.items() if v not in (None, [], "")}
    if tool == "log_trade":
        if s.get("idle"):
            return {"note": s.get("note")}
        return rep.get("result") or {"error": rep.get("error")}
    if s:
        return s
    steps = rep.get("steps") or {}
    return {k: ("ok" if v.get("ok") else v.get("error")) for k, v in steps.items() if isinstance(v, dict)}


env_file = dhan_auth.env_file
read_env_file = dhan_auth.read_env_file


def save_credentials(client_id: str | None, token: str | None) -> dict:
    """Option 1: client ID + the day's access token. Blank keeps the old value. Switches off automatic login."""
    cur = read_env_file()
    cid = (client_id or "").strip() or cur.get("DHAN_CLIENT_ID", "")
    tok = (token or "").strip() or cur.get("DHAN_ACCESS_TOKEN", "")
    if not cid or not tok:
        raise ValueError("enter both the client ID and the access token")
    if not cid.isdigit():
        raise ValueError("the Dhan client ID is a number")
    if any(c.isspace() for c in tok) or len(tok) < 20:
        raise ValueError("that doesn't look like a Dhan access token")
    dhan_auth.update_env_file(DHAN_CLIENT_ID=cid, DHAN_ACCESS_TOKEN=tok, DHAN_AUTH_MODE="token",
                              DHAN_TOKEN_SAVED_AT=now_ist().isoformat(timespec="seconds"),
                              DHAN_TOKEN_SOURCE="manual", DHAN_TOKEN_EXPIRY=None)
    return credential_status()


def save_auto_login(client_id: str, pin: str, totp_secret: str) -> dict:
    """Option 2: client ID + PIN + TOTP secret, stored encrypted; logs in right away to check them."""
    dhan_auth.save_login(client_id, pin, totp_secret)
    st = credential_status()
    try:
        info = dhan_auth.login()
        st = credential_status()
        st["login"] = {"ok": True, "message": f"Logged in. Token valid until {info['expires'].replace('T', ' ')} IST."}
    except Exception as e:
        st["login"] = {"ok": False, "message": f"Saved, but the login failed: {e}"}
    return st


def forget_auto_login() -> dict:
    dhan_auth.forget_login()
    return credential_status()


def credential_status() -> dict:
    """What the page may know: mode, whether a token exists, the client ID, and the token's last 4 characters."""
    f = read_env_file()
    env_cid, env_tok = os.environ.get("DHAN_CLIENT_ID"), os.environ.get("DHAN_ACCESS_TOKEN")
    try:
        auto = dhan_auth.load_login()
        auto_err = None
    except Exception as e:
        auto, auto_err = None, str(e)
    cid, tok = credentials()
    saved = f.get("DHAN_TOKEN_SAVED_AT")
    exp = dhan_auth.token_expiry(f)
    stale = bool(tok) and dhan_auth.token_needs_refresh(f) if f.get("DHAN_ACCESS_TOKEN") else False
    return {"mode": "totp" if auto else "token", "configured": bool((cid and tok) or auto),
            "client_id": (auto or {}).get("client_id") or cid, "token_hint": ("…" + tok[-4:]) if tok else None,
            "file": str(env_file()), "token_saved_at": saved,
            "token_expires": exp.isoformat(timespec="minutes") if exp else None,
            "token_maybe_expired": stale and not auto, "auto_source": (auto or {}).get("source"),
            "auto_error": auto_err, "from_environment": bool(env_cid and env_tok)}


def test_connection() -> dict:
    """In automatic mode, refresh the token if needed; then one read-only call (GET /fundlimit)."""
    from nse_core import portfolio as P
    from nse_core.dhan_client import DhanClient, DhanError
    auth = dhan_auth.ensure_token()
    if auth.get("mode") == "totp" and not auth.get("ok"):
        return {"ok": False, "message": f"Automatic login failed: {auth.get('error')}"}
    try:
        over = dhan_auth.child_env_overrides()
        c = DhanClient(over.get("DHAN_CLIENT_ID") or None, over.get("DHAN_ACCESS_TOKEN") or None)
        funds = P.normalise_funds(c.get("/fundlimit"))
        how = " (token generated automatically)" if auth.get("mode") == "totp" else ""
        return {"ok": True, "message": f"Connected{how}. Available funds Rs {funds['available']:,.0f}."}
    except DhanError as e:
        return {"ok": False, "message": str(e)}


def _failed_parts(rep: dict) -> list[str]:
    """Sub-steps of a workflow report that did not run cleanly (e.g. no Dhan data)."""
    out = []
    for k, v in (rep.get("steps") or {}).items():
        items = v.items() if isinstance(v, dict) and "ok" not in v else [(k, v)]
        for name, r in items:
            if isinstance(r, dict) and r.get("ok") is False and not r.get("expected"):
                out.append(f"{name}: {r.get('error') or 'failed'}")
    return out


class App:
    def __init__(self):
        self.key = secrets.token_urlsafe(16)
        self.tools = by_skill(discover())
        self.wf = Workflows(self.tools)
        self.running: dict[str, str] = {}
        self.errors: dict[str, str] = {}
        self.lock = threading.Lock()
        self.autopilot_info: dict = {"on": False, "last": None, "next": None}
        self.paper_busy = False
        self.notes: dict[str, str] = {}
        self.activity: deque = deque(maxlen=300)
        self.seq = 0
        self.alert_seq = 0
        self.alerted: dict[str, str] = {}  # contract -> action already alerted

    # ---- settings ----------------------------------------------------------
    def settings_path(self) -> Path:
        return home() / "dashboard.json"

    def settings(self) -> dict:
        p = self.settings_path()
        s = {"capital": None, "symbols": "NIFTY,BANKNIFTY", "risk_pct": 0.5, "underlying": "NIFTY",
             "universe": "nifty50", "autopilot": False, "check_minutes": 5, "paper": False,
             "sound": True, "trade_as": "futures", "option_strike": "", "spread_wing": 2, "margin_per_lot": None,
             "option_check_minutes": 1, "order_flow": "gate"}
        if p.exists():
            try:
                s.update(json.loads(p.read_text()))
            except ValueError:
                pass
        return s

    def save_settings(self, new: dict) -> dict:
        s = self.settings()
        for k in ("capital", "risk_pct"):
            if new.get(k) not in (None, ""):
                s[k] = float(new[k])
        for k in ("symbols", "underlying", "universe"):
            if new.get(k):
                s[k] = str(new[k]).upper() if k != "universe" else str(new[k])
        for k in ("autopilot", "paper", "sound"):
            if k in new:
                s[k] = bool(new[k])
        if new.get("order_flow") in ("gate", "warn", "off"):
            s["order_flow"] = new["order_flow"]
        if new.get("trade_as") in TRADE_AS:
            s["trade_as"] = new["trade_as"]
        if "option_strike" in new and new["option_strike"] in ("", "atm", "itm1", "itm2", "otm1"):
            s["option_strike"] = new["option_strike"]
        if new.get("spread_wing") not in (None, ""):
            s["spread_wing"] = max(1, min(10, int(float(new["spread_wing"]))))
        if "margin_per_lot" in new:
            s["margin_per_lot"] = float(new["margin_per_lot"]) if new["margin_per_lot"] not in (None, "") else None
        if new.get("option_check_minutes") not in (None, ""):
            s["option_check_minutes"] = max(1, min(60, int(float(new["option_check_minutes"]))))
        if new.get("check_minutes") not in (None, ""):
            s["check_minutes"] = max(2, min(60, int(float(new["check_minutes"]))))
        p = self.settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(s, indent=2))
        return s

    # ---- state -------------------------------------------------------------
    def state(self) -> dict:
        now = now_ist()
        market = market_status(now)
        steps = []
        for st in STEPS:
            sid, title, tool, window, cadence, what = st
            got = latest_report(tool, _since(cadence, now))
            path, rep = got if got else (None, None)
            steps.append({"id": sid, "title": title, "tool": tool, "window": window, "cadence": cadence, "what": what,
                          "status": step_status(st, now, rep, sid in self.running, market),
                          "error": self.errors.get(sid), "note": self.notes.get(sid),
                          "last_run": rep.get("generated_at") if rep else None,
                          "data_delay": rep.get("data_delay") if rep else None,
                          "report": path.name if path else None,
                          "brief": _brief(tool, rep) if rep else None,
                          "failed_parts": _failed_parts(rep) if rep else []})
        rows = J.load()
        today = now.date().isoformat()
        open_trades = [{k: r.get(k) for k in ("id", "contract", "side", "qty", "entry", "stop", "target", "opened_at")}
                       for r in rows if r.get("status") == "open"]
        closed_today = [r for r in J.closed(rows) if str(r.get("closed_at", ""))[:10] == today]
        cid, tok = credentials()
        return {"now": now.isoformat(timespec="seconds"), "market": market, "version": __version__,
                "home": str(home()), "env_file": str(env_file()), "dhan_credentials": bool(cid and tok),
                "credentials": credential_status(), "settings": self.settings(),
                "session": self.wf.session(), "ticket": self.wf.ticket() if (home() / "plan.json").exists() else None,
                "steps": steps, "open_trades": open_trades, "autopilot": self.autopilot_info,
                "paper": PT.status(now), "paper_busy": self.paper_busy, "unlogged": self.unlogged(),
                "activity": list(self.activity)[-60:][::-1], "alert_seq": self.alert_seq,
                "today": {"closed": len(closed_today),
                          "net_pnl_rs": round(sum(float(r["net_pnl"]) for r in closed_today), 2)}}

    # ---- running a step ------------------------------------------------------
    # ---- activity log ---------------------------------------------------------
    def log(self, kind: str, text: str, alert: bool = False, now: datetime | None = None) -> dict:
        """One line in the page's Activity box, also kept in ~/.nse-trading/activity/<date>.log."""
        now = now or now_ist()
        with self.lock:
            self.seq += 1
            e = {"id": self.seq, "at": now.isoformat(timespec="seconds"), "kind": kind, "text": text, "alert": alert}
            if alert:
                self.alert_seq = self.seq
            self.activity.append(e)
        try:
            f = home() / "activity" / f"{now.date().isoformat()}.log"
            f.parent.mkdir(parents=True, exist_ok=True)
            with f.open("a", encoding="utf-8") as fh:
                fh.write(f"{now.strftime('%H:%M:%S')} {kind.upper():6} {text}\n")
        except OSError:
            pass
        return e

    def _alerts(self, actions: list, now: datetime) -> None:
        """Alert once per new EXIT/TRAIL/TIGHTEN/SET STOP on a contract, and only while NSE is open."""
        hot = {str(a.get("contract")): a for a in actions or [] if isinstance(a, dict) and a.get("action") in ALERT_ACTIONS}
        live = market_status(now) == "open"
        for c, a in hot.items():
            if self.alerted.get(c) == a["action"]:
                continue
            why = f"{a['action']} {c}" + (f" (new stop {a['new_stop']})" if a.get("new_stop") else "") + \
                  (f": {a['reason']}" if a.get("reason") else "")
            self.log("alert" if live else "note", why if live else why + " [market closed, no sound]", alert=live, now=now)
        self.alerted = {c: a["action"] for c, a in hot.items()}

    def _after(self, sid: str, res: dict | None, now: datetime) -> None:
        """Log what a finished step found."""
        title = STEP_BY_ID[sid][1]
        sm = (res or {}).get("summary") or {}
        if sid == "pre-open":
            self.log("done", f"{title}: {sm.get('decision')}, size x{sm.get('size_factor')}", now=now)
        elif sid == "open":
            line = f"{title}: {sm.get('result')}" + (f" {sm.get('symbol')}" if sm.get("symbol") else "") + \
                   (f" ({sm.get('why')})" if sm.get("why") else "")
            self.log("done", line, now=now)
            tk = sm.get("ticket") or {}
            if tk and not tk.get("error"):
                self.log("ticket", f"Ticket: {tk.get('side')} {tk.get('quantity') or ''} {tk.get('contract')} entry "
                                   f"{tk.get('entry')} stop {tk.get('stop')}" + (f" target {tk['target']}" if tk.get("target") else "")
                                   + (f", risk Rs {tk['risk_rs']}" if tk.get("risk_rs") is not None else "")
                                   + (f" ({sm['risk_check']})" if sm.get("risk_check") else "")
                                   + (f" | order flow {(sm.get('order_flow') or {}).get('verdict')}: "
                                      + "; ".join(((sm.get('order_flow') or {}).get('why') or [])[:3])
                                      if sm.get("order_flow") else ""), now=now,
                         alert=sm.get("result") in ("PASS", "REDUCE") and market_status(now) == "open")
            pt = sm.get("paper_trade")
            if pt:
                self.log("paper", (f"Paper trade taken: {pt.get('side')} {pt.get('qty')} {pt.get('contract')} at "
                                   f"{pt.get('entry')} ({pt.get('fill')}), stop {pt.get('stop')}") if pt.get("ok")
                         else f"Paper trade not taken: {pt.get('error')}", now=now)
        elif sid == "in-trade":
            acts = sm.get("actions") if isinstance(sm.get("actions"), list) else []
            line = "; ".join(f"{a.get('contract')} {a.get('action')}" + (f" ltp {a.get('ltp')}" if a.get("ltp") is not None else "")
                             for a in acts) or "no open positions"
            self.log("done", f"{title}: {line}", now=now)
            for c in ((sm.get("paper") or {}).get("closed") or []):
                self.log("paper", f"Paper trade closed: {c.get('contract')} at {c.get('exit')}, net Rs {c.get('net_pnl')} "
                                  f"({c.get('exit_reason')})", now=now)
            self._alerts(acts + ((sm.get("paper") or {}).get("checked") or [] if sm.get("source") != "paper" else []), now)
        elif sid == "close":
            self.log("done", f"{title}: journal in sync {sm.get('journal_in_sync')}, tomorrow "
                             f"{sm.get('tomorrow_decision')}", now=now)
        else:
            self.log("done", f"{title} finished", now=now)

    def start(self, sid: str, params: dict, by: str = "you") -> dict:
        if sid not in STEP_BY_ID:
            raise KeyError(sid)
        with self.lock:
            if sid in self.running:
                return {"started": False, "why": "already running"}
            self.running[sid] = now_ist().isoformat(timespec="seconds")
            self.errors.pop(sid, None)
            self.notes.pop(sid, None)
        self.log("run", f"{STEP_BY_ID[sid][1]} started" + (" by autopilot" if by == "autopilot" else ""))
        threading.Thread(target=self._run, args=(sid, params), daemon=True).start()
        return {"started": True}

    def _run(self, sid: str, params: dict) -> None:
        s = {**self.settings(), **{k: v for k, v in params.items() if v not in (None, "")}}
        cap = float(s["capital"]) if s.get("capital") else None
        res = None
        try:
            if sid == "pre-open":
                if not cap:
                    raise ValueError("set your trading capital first")
                res = self.wf.morning_routine(cap, symbols=s["symbols"], save=True)
            elif sid == "open":
                res = self.wf.scan_and_plan(cap, symbols=s["symbols"], risk_pct=float(s["risk_pct"]), save=True,
                                            paper=bool(s.get("paper")), trade_as=s.get("trade_as") or "futures",
                                            option_strike=s.get("option_strike") or None,
                                            spread_wing=int(s.get("spread_wing") or 2),
                                            margin_per_lot=s.get("margin_per_lot"),
                                            order_flow=s.get("order_flow") or "gate")
            elif sid == "log":
                if not (home() / "plan.json").exists():
                    save_report("log_trade", {"generated_at": now_ist().isoformat(timespec="seconds"), "summary": {
                        "idle": True, "note": "No plan yet, so nothing to log. Scan and plan writes one; a position you "
                                              "opened yourself in Dhan can be logged from the Not in your journal box."}})
                    self.log("done", "Log the trade: no plan yet, nothing to log")
                    return
                res = self.wf.log_trade(True)
                save_report("log_trade", res)
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "journal add failed")
                res = {"summary": {}}
            elif sid == "in-trade":
                res = self.wf.check_trade(underlying=s["underlying"], save=True)
            elif sid == "close":
                res = self.wf.end_of_day(cap, universe=s["universe"], save=True)
            elif sid == "weekly":
                self.wf.weekly_review(cap, save=True)
            elif sid == "monthly":
                self.wf.monthly_review(cap, save=True)
            if res is not None:
                self._after(sid, res, now_ist())
        except Exception as e:  # shown on the card
            self.errors[sid] = f"{type(e).__name__}: {e}"
            self.log("error", f"{STEP_BY_ID[sid][1]} failed: {self.errors[sid]}")
            traceback.print_exc()
        finally:
            with self.lock:
                self.running.pop(sid, None)

    # ---- autopilot -----------------------------------------------------------
    def autopilot_due(self, now: datetime) -> list[str]:
        """Steps the schedule says should run now. Only on trading days; analysis only, never orders."""
        s = self.settings()
        if not s.get("autopilot") or market_status(now) in ("weekend", "holiday"):
            return []
        every = timedelta(minutes=int(s.get("check_minutes") or 5))
        t, day0 = now.time(), _since("daily", now)
        due = []

        def last(tool):
            got = latest_report(tool, day0)
            if not got:
                return None, None
            rep = got[1]
            try:
                return datetime.fromisoformat(rep.get("generated_at")), rep
            except (TypeError, ValueError):
                return day0, rep

        when, _ = last("morning_routine")
        if _t("08:45") <= t <= _t("09:25") and when is None:
            due.append("pre-open")
        if _t("09:30") <= t <= _t("11:30"):
            when, rep = last("scan_and_plan")
            got_ticket = rep and (rep.get("summary") or {}).get("result") in ("PASS", "REDUCE", "SKIP", "NO TRADE", "BLOCK")
            if not got_ticket and (when is None or now - when >= every):
                due.append("open")
        if _t("09:30") <= t <= _t("15:20"):
            when, _ = last("check_trade")
            if self.option_open():
                every = timedelta(minutes=int(s.get("option_check_minutes") or 1))
            if when is None or now - when >= every:
                due.append("in-trade")
        when, _ = last("end_of_day")
        if t >= _t("15:45") and when is None:
            due.append("close")
        return due

    def option_open(self) -> bool:
        """An option position is open (paper, journal or at Dhan): check it every minute, not every five."""
        if any(p.get("instrument") == "option" for p in PT.open_positions()):
            return True
        if any(r.get("status") == "open" and r.get("instrument") == "option" for r in J.load()):
            return True
        got = latest_report("check_trade", _since("daily", now_ist()))
        acts = ((got[1].get("summary") or {}).get("actions") if got else None) or []
        return any(isinstance(a, dict) and str(a.get("contract") or "").rstrip().upper().endswith(("CE", "PE"))
                   for a in acts)

    def autopilot_tick(self, now: datetime | None = None) -> list[str]:
        now = now or now_ist()
        due = self.autopilot_due(now)
        for sid in due:
            if sid not in self.running:
                self.start(sid, {}, by="autopilot")
        on = bool(self.settings().get("autopilot"))
        self.autopilot_info = {"on": on, "last": now.isoformat(timespec="seconds") if due else self.autopilot_info.get("last"),
                               "started": due or self.autopilot_info.get("started", [])}
        return due

    def autopilot_loop(self, stop: threading.Event, every_s: float = 20.0) -> None:
        while not stop.wait(every_s):
            try:
                self.autopilot_tick()
            except Exception:
                traceback.print_exc()

    def unlogged(self) -> list[dict]:
        """Dhan positions missing from the journal, from today's latest In the trade check."""
        got = latest_report("check_trade", _since("daily", now_ist()))
        return ((got[1].get("summary") or {}).get("unlogged") or []) if got else []

    def log_dhan(self, body: dict) -> dict:
        if body.get("stop") in (None, ""):
            return {"ok": False, "error": "enter a stop"}
        res = self.wf.log_unlogged(str(body.get("security_id") or ""), float(body["stop"]),
                                   body.get("target") or None)
        if res.get("ok"):
            self.log("done", f"Logged {res['contract']} in the journal with stop {res['stop']}")
            self.alerted.pop(res["contract"], None)
            self.start("in-trade", {})  # re-check so the card shows the stop at once
        return res

    # ---- paper trading (simulated; never an order) ----------------------------
    def paper(self, action: str, body: dict) -> dict:
        with self.lock:
            if self.paper_busy:
                return {"ok": False, "error": "a paper action is already running"}
            self.paper_busy = True
        try:
            if action == "take":
                r = self.wf.paper_take(save=True)["summary"]
                self.log("paper", f"Paper trade taken by hand: {r.get('side')} {r.get('qty')} {r.get('contract')} at "
                                  f"{r.get('entry')} ({r.get('fill')})" if r.get("ok") else f"Paper trade not taken: {r.get('error')}")
                return r
            if action == "close":
                price = body.get("price")
                r = self.wf.paper_close(str(body.get("id") or ""), float(price) if price not in (None, "") else None,
                                        save=True)["summary"]
                c = r.get("closed") or {}
                self.log("paper", f"Paper trade closed by hand: {c.get('contract')} at {c.get('exit')}, net Rs "
                                  f"{c.get('net_pnl')}" if r.get("ok") else f"Paper close failed: {r.get('error')}")
                return r
            if action == "check":
                return self.wf.paper_check(save=True)["summary"]
            raise KeyError(action)
        finally:
            self.paper_busy = False

    def report(self, name: str) -> dict:
        p = (reports_dir() / Path(name).name)
        if not p.name.endswith(".json") or not p.exists():
            raise FileNotFoundError(name)
        return json.loads(p.read_text(encoding="utf-8"))


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep the console quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, default=str).encode(), "application/json")

        def _authorised(self, q) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                return False
            key = (q.get("k") or [None])[0] or self.headers.get("X-Key")
            return secrets.compare_digest(str(key or ""), app.key)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._authorised(q):
                return self._send(403, b"Open the dashboard from the link nse-mcp printed.", "text/plain")
            try:
                if u.path == "/":
                    return self._send(200, PAGE.replace("__KEY__", app.key).encode(), "text/html; charset=utf-8")
                if u.path == "/api/state":
                    return self._json(app.state())
                if u.path.startswith("/api/report/"):
                    return self._json(app.report(u.path.rsplit("/", 1)[-1]))
            except FileNotFoundError:
                return self._json({"error": "not found"}, 404)
            except Exception as e:
                return self._json({"error": str(e)}, 500)
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            u = urlparse(self.path)
            if not self._authorised(parse_qs(u.query)) or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._send(403, b"forbidden", "text/plain")
            n = min(int(self.headers.get("Content-Length") or 0), 65536)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if u.path == "/api/settings":
                    return self._json(app.save_settings(body))
                if u.path == "/api/credentials":
                    return self._json(save_credentials(body.get("client_id"), body.get("access_token")))
                if u.path == "/api/credentials/auto":
                    return self._json(save_auto_login(body.get("client_id", ""), body.get("pin", ""),
                                                      body.get("totp_secret", "")))
                if u.path == "/api/credentials/forget":
                    return self._json(forget_auto_login())
                if u.path == "/api/credentials/test":
                    return self._json(test_connection())
                if u.path == "/api/journal/log-dhan":
                    return self._json(app.log_dhan(body))
                if u.path.startswith("/api/paper/"):
                    return self._json(app.paper(u.path.rsplit("/", 1)[-1], body))
                if u.path.startswith("/api/run/"):
                    return self._json(app.start(u.path.rsplit("/", 1)[-1], body))
            except KeyError:
                return self._json({"error": "unknown step"}, 404)
            except Exception as e:
                return self._json({"error": str(e)}, 400)
            self._json({"error": "not found"}, 404)
    return H


class _Server(ThreadingHTTPServer):
    """Never shares a port. HTTPServer sets SO_REUSEADDR, and on Windows that lets a second program bind a port
    another one is already listening on, so the "port taken, try the next" fallback would never fire."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        import socket
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _in_use(port: int) -> bool:
    """Something already answers on 127.0.0.1:port."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def bind(app, port: int, tries: int = 20):
    """The first free port from `port` on: skip any that answers, and any we can't bind exclusively."""
    for p in range(port, port + tries):
        if _in_use(p):
            continue
        try:
            return _Server(("127.0.0.1", p), make_handler(app))
        except OSError:
            continue
    raise SystemExit(f"no free port between {port} and {port + tries - 1}: start with --port <another number>")


def serve(port: int = 8765, open_browser: bool = True) -> None:
    app = App()
    srv = bind(app, port)
    if srv.server_address[1] != port:
        print(f"Port {port} is in use by another program, so the dashboard uses {srv.server_address[1]}.", flush=True)
    url = f"http://127.0.0.1:{srv.server_address[1]}/?k={app.key}"
    print(f"nse-mcp {__version__} workflow dashboard: {url}", flush=True)
    print("Leave this window open while you use the dashboard. Close it (or Ctrl+C) to stop.")
    print("Read-only: nothing here places, changes or cancels an order.", flush=True)
    stop = threading.Event()
    threading.Thread(target=app.autopilot_loop, args=(stop,), daemon=True).start()
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>nse-mcp · Today's workflow</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d232b;--muted:#5f6b7a;--line:#e3e7ec;--accent:#2f5bea;
--done:#1f8a4c;--now:#2f5bea;--fail:#c2352b;--warn:#b26b00;--rest:#8a94a3}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--card:#1a1f26;--ink:#e7ebf0;--muted:#9aa6b4;--line:#2b323c;
--accent:#7b9cff;--done:#4cc282;--now:#7b9cff;--fail:#ff7a70;--warn:#f0b057;--rest:#7c8794}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);color:var(--ink)}
header{display:flex;flex-wrap:wrap;gap:12px 24px;align-items:baseline;padding:20px 28px 8px}
h1{font-size:20px;margin:0}.meta{color:var(--muted);font-size:14px}
.pill{display:inline-block;padding:1px 9px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid currentColor}
main{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:20px;padding:12px 28px 40px}
@media (max-width:980px){main{grid-template-columns:1fr}}
.timeline{display:flex;flex-direction:column;gap:12px}
.step{background:var(--card);border:1px solid var(--line);border-left:5px solid var(--rest);border-radius:10px;padding:14px 16px}
.step.done{border-left-color:var(--done)}.step.now,.step.running,.step.due{border-left-color:var(--now)}
.step.failed{border-left-color:var(--fail)}.step.missed{border-left-color:var(--warn)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.row h2{font-size:16px;margin:0}
.when{color:var(--muted);font-size:13px}.what{color:var(--muted);margin:4px 0 8px;font-size:14px}
.st-done{color:var(--done)}.st-now,.st-running,.st-due{color:var(--now)}.st-failed{color:var(--fail)}.st-missed{color:var(--warn)}
.st-upcoming,.st-rest,.st-when{color:var(--rest)}
button{font:inherit;font-size:14px;padding:5px 12px;border-radius:7px;border:1px solid var(--accent);background:var(--accent);color:#fff;cursor:pointer}
button.ghost{background:transparent;color:var(--accent)}button:disabled{opacity:.5;cursor:default}
.brief{font-size:14px;margin-top:6px}.brief dt{color:var(--muted);float:left;clear:left;width:150px}.brief dd{margin:0 0 2px 160px;word-break:break-word}
.err{color:var(--fail);font-size:14px;margin-top:6px}
aside{display:flex;flex-direction:column;gap:16px}.box{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.box h3{margin:0 0 8px;font-size:15px}label{display:block;font-size:13px;color:var(--muted);margin-top:6px}
select{width:100%;font:inherit;padding:5px 8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--ink)}
input{width:100%;font:inherit;padding:5px 8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--ink)}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{text-align:left;padding:3px 4px;border-bottom:1px solid var(--line)}
pre{white-space:pre-wrap;font-size:12px;max-height:60vh;overflow:auto;background:var(--bg);padding:10px;border-radius:8px}
dialog{max-width:900px;width:92vw;border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--ink)}
.note{font-size:13px;color:var(--muted)}
.modes{margin:8px 0 2px}.radio{display:flex;gap:6px;align-items:center;color:var(--ink);font-size:14px;margin:2px 0}
.radio input{width:auto}
.act{max-height:340px;overflow:auto;font-size:13px;margin-top:6px}.act div{padding:2px 0;border-bottom:1px solid var(--line)}
.act time{color:var(--muted);margin-right:8px;font-variant-numeric:tabular-nums}.act .k{display:inline-block;width:52px;font-weight:600;font-size:11px;color:var(--muted)}
.act .alert .k,.act .error .k{color:var(--fail)}.act .paper .k,.act .ticket .k{color:var(--accent)}.act .done .k{color:var(--done)}
.ptrade{font-size:14px;border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin:8px 0}
</style>
</head>
<body>
<header>
  <h1>Today's trading workflow</h1>
  <span class="meta" id="clock"></span>
  <span class="pill" id="market"></span>
  <span class="meta" id="creds"></span>
</header>
<main>
  <section class="timeline">
    <div class="timeline" id="steps" aria-live="polite"></div>
    <div class="box"><div class="row"><h3 style="flex:1;margin:0">Activity</h3>
      <span class="note">also saved in <span id="actfile"></span></span></div>
      <div id="act" class="act"></div></div>
  </section>
  <aside>
    <div class="box" id="unlogbox" hidden><h3>Not in your journal</h3>
      <p class="note">Open at Dhan but not logged, so the exit manager has no stop for it. Enter your stop to log it.</p>
      <div id="unlog"></div><div id="unlogmsg" class="note"></div></div>
    <div class="box" id="apbox">
      <h3>Autopilot</h3>
      <label class="radio"><input type="checkbox" id="ap"> Run the steps on schedule</label>
      <label for="apmin">In-trade check every (minutes)</label><input id="apmin" inputmode="numeric">
      <label class="radio"><input type="checkbox" id="snd"> Beep on a new alert (market hours only)</label>
      <p class="note">On trading days, while this window is open: Before the open once between 08:45 and 09:25,
      Scan and plan every few minutes from 09:30 until it gives a ticket or 11:30, In the trade every few minutes
      from 09:30 to 15:20, After the close once from 15:45. You still place and exit every order yourself in Dhan;
      the page beeps once, and the tab title changes, when the exit manager first says EXIT, TRAIL, TIGHTEN or SET STOP
      for a position while NSE is open. Every run, alert and paper fill is listed under Activity.</p>
      <div class="note" id="apstate"></div>
    </div>
    <div class="box" id="paperbox">
      <h3>Paper trading</h3>
      <label class="radio"><input type="checkbox" id="pm"> Paper mode: take each approved ticket as a paper trade</label>
      <p class="note">No order is ever sent. When Scan and plan gives a PASS or REDUCE ticket, it is filled on paper at the
      live Dhan price. Each In the trade check follows it with live prices and closes it on the stop, target, trailing stop
      or the 15:15 square-off. Paper trades have their own journal and P&amp;L (charges estimated), apart from your real journal.
      Turn on Autopilot too and the whole day runs by itself.</p>
      <div id="paperopen"></div>
      <div id="paperstats" class="note"></div>
      <div id="papermsg" class="note"></div>
    </div>
    <div class="box" id="credbox">
      <h3>Dhan connection</h3>
      <div id="credstate" class="note"></div>
      <div class="modes" role="radiogroup" aria-label="How to log in to Dhan">
        <label class="radio"><input type="radio" name="mode" value="token"> Access token (paste daily)</label>
        <label class="radio"><input type="radio" name="mode" value="totp"> Automatic login (PIN + TOTP)</label>
      </div>
      <label for="cid">Client ID</label><input id="cid" inputmode="numeric" autocomplete="off">
      <div id="m-token">
        <label for="tok">Access token</label><input id="tok" type="password" autocomplete="off" placeholder="paste today's token">
        <p class="note">Generate it on web.dhan.co → My Profile → Access DhanHQ APIs. It expires daily.</p>
      </div>
      <div id="m-totp" hidden>
        <label for="pin">Dhan PIN (6 digits)</label><input id="pin" type="password" inputmode="numeric" autocomplete="off" maxlength="6">
        <label for="sec">TOTP secret</label><input id="sec" type="password" autocomplete="off" placeholder="from Dhan's TOTP setup">
        <p class="note">Set up TOTP on web.dhan.co (DhanHQ APIs section) first. nse-mcp then logs in once a day by itself.
        The PIN and secret stay on this PC, encrypted for your Windows user, and are never shown again.
        They are a full login to your Dhan account: keep this PC locked.</p>
      </div>
      <p class="note">Saved only on this computer, in <span id="credfile"></span>.</p>
      <p><button id="credsave">Save</button> <button class="ghost" id="credtest">Test connection</button>
         <button class="ghost" id="credforget" hidden>Forget PIN and TOTP</button></p>
      <div id="credmsg" class="note"></div>
    </div>
    <div class="box">
      <h3>Settings</h3>
      <label for="capital">Trading capital (Rs)</label><input id="capital" inputmode="decimal">
      <label for="symbols">Index symbols (NIFTY, BANKNIFTY, SENSEX, FINNIFTY, MIDCPNIFTY)</label><input id="symbols">
      <label for="risk_pct">Risk per trade (%)</label><input id="risk_pct" inputmode="decimal">
      <label for="order_flow">Order-flow check before a ticket</label>
      <select id="order_flow"><option value="gate">On: skip the trade when the flow is against it</option>
        <option value="warn">Show only: never skip</option><option value="off">Off</option></select>
      <label for="trade_as">Trade the signal as</label>
      <select id="trade_as"><option value="futures">Futures (index) / cash (stocks)</option>
        <option value="option_buy">Option buy (CE on long, PE on short)</option>
        <option value="option_sell">Option sell, naked (intraday only, 15:15 square-off)</option>
        <option value="option_spread">Option credit spread (hedged, may be held overnight)</option></select>
      <div id="optset">
      <label for="option_strike">Strike</label>
      <select id="option_strike"><option value="">Default (ATM to buy, 1 OTM to sell)</option><option value="atm">ATM</option>
        <option value="itm1">1 strike ITM</option><option value="itm2">2 strikes ITM</option><option value="otm1">1 strike OTM</option></select>
      <label for="spread_wing">Spread wing (strikes away)</label><input id="spread_wing" inputmode="numeric">
      <label for="margin_per_lot">Short margin per lot (Rs, blank = estimate)</label><input id="margin_per_lot" inputmode="decimal">
      <label for="option_check_minutes">Check an open option every (minutes)</label><input id="option_check_minutes" inputmode="numeric">
      </div>
      <label for="underlying">Underlying for OI</label><input id="underlying">
      <label for="universe">Swing screen universe</label><input id="universe">
      <p><button id="save">Save</button> <span class="note" id="saved"></span></p>
    </div>
    <div class="box"><h3>Today</h3><div id="today"></div></div>
    <div class="box"><h3>Ticket (latest plan)</h3><div id="ticket" class="note">No plan yet.</div>
      <p id="takewrap" hidden><button class="ghost" id="papertake">Take as paper trade</button></p></div>
    <div class="box"><h3>Open trades (journal)</h3><div id="open"></div></div>
    <p class="note">Read-only. Nothing here places, changes or cancels an order: you trade in Dhan yourself.
    The same steps run from Claude Desktop ("run my morning routine", "check my trade"). <span id="ver"></span></p>
  </aside>
</main>
<dialog id="dlg"><div class="row"><h2 id="dlgT" style="flex:1"></h2><button class="ghost" id="dlgX">Close</button></div><pre id="dlgB"></pre></dialog>
<script>
const K="__KEY__";
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const LABEL={done:"Done",now:"Now",running:"Running…",failed:"Failed",missed:"Missed",upcoming:"Later",rest:"Market closed today","when needed":"When needed",due:"Due"};
async function api(path,body){
  const r=await fetch(path+(path.includes("?")?"&":"?")+"k="+K,body?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}:{});
  return r.json();
}
function fmt(v){
  if(v==null)return"";
  if(Array.isArray(v))return v.map(x=>typeof x==="object"?Object.entries(x).filter(([k,y])=>y!=null&&y!=="").map(([k,y])=>k+": "+(typeof y==="object"?JSON.stringify(y):y)).join(", "):x).join("\n");
  if(typeof v==="object")return Object.entries(v).map(([k,y])=>k+": "+(typeof y==="object"?JSON.stringify(y):y)).join(", ");
  return String(v);
}
function brief(b){
  if(!b)return"";
  return "<dl class='brief'>"+Object.entries(b).map(([k,v])=>"<dt>"+esc(k.replaceAll("_"," "))+"</dt><dd>"+esc(fmt(v)).replaceAll("\n","<br>")+"</dd>").join("")+"</dl>";
}
let filled=false;
async function refresh(){
  let s;
  try{s=await api("/api/state")}catch(e){$("clock").textContent="Dashboard stopped. Start nse-mcp again.";return}
  $("clock").textContent=new Date(s.now).toLocaleString("en-IN",{timeZone:"Asia/Kolkata",weekday:"short",hour:"2-digit",minute:"2-digit",day:"numeric",month:"short"})+" IST";
  $("market").textContent="NSE "+s.market.replace("_","-");
  const c=s.credentials;
  const fmtT=t=>new Date(t).toLocaleString("en-IN",{timeZone:"Asia/Kolkata",day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"});
  $("creds").textContent=!c.configured?"Dhan not set up: open Dhan connection on the right":
    c.mode==="totp"?"Dhan: automatic login for client "+c.client_id:
    c.token_maybe_expired?"Dhan token is from an earlier day: paste today's token":"Dhan set up for client "+c.client_id;
  $("creds").style.color=c.configured&&!c.token_maybe_expired&&!c.auto_error?"":"var(--warn)";
  $("credfile").textContent=c.file;
  $("credstate").textContent=!c.configured?"Not set up yet.":
    (c.mode==="totp"?`Automatic login (${c.auto_source}). `:"Access token mode. ")+
    (c.token_hint?`Current token ${c.token_hint}`+(c.token_expires?`, valid until ${fmtT(c.token_expires)}`:c.token_saved_at?`, saved ${fmtT(c.token_saved_at)}`:""):"No token yet.")+
    (c.from_environment?" Claude Desktop's env block also sets a token.":"")+(c.auto_error?" "+c.auto_error:"");
  forgetBtn(c.mode==="totp");
  if(!modeSet){setMode(c.mode);modeSet=true}
  if(!$("cid").value&&c.client_id)$("cid").value=c.client_id;
  $("ver").textContent="nse-mcp "+s.version;
  if(!filled){for(const k of["capital","symbols","risk_pct","underlying","universe","order_flow","trade_as","option_strike","spread_wing","margin_per_lot","option_check_minutes"])$(k).value=s.settings[k]??"";
    $("ap").checked=!!s.settings.autopilot;$("snd").checked=s.settings.sound!==false;optVis();$("pm").checked=!!s.settings.paper;$("apmin").value=s.settings.check_minutes??5;filled=true}
  $("apstate").textContent=s.settings.autopilot?("On."+(s.autopilot.last?" Last started "+(s.autopilot.started||[]).join(", ")+" at "+new Date(s.autopilot.last).toLocaleTimeString("en-IN",{timeZone:"Asia/Kolkata",hour:"2-digit",minute:"2-digit"})+".":"")+(s.market==="weekend"||s.market==="holiday"?" Market closed today, so nothing runs.":"")):"Off: run each step with its button.";
  alertOnActions(s);
  paperView(s);
  unlogView(s);
  actView(s);
  $("steps").innerHTML=s.steps.map(st=>{
    const when=st.window?st.window[0]+"–"+st.window[1]+" IST":st.cadence==="daily"?"":st.cadence;
    const last=st.last_run?"Last run "+new Date(st.last_run).toLocaleTimeString("en-IN",{timeZone:"Asia/Kolkata",hour:"2-digit",minute:"2-digit"})+(st.data_delay&&st.data_delay!=="n/a"?" · data "+st.data_delay:""):"";
    return `<article class="step ${st.status.split(" ")[0]}">
      <div class="row"><h2>${esc(st.title)}</h2><span class="when">${esc(when)}</span>
      <span class="pill st-${st.status.split(" ")[0]}">${LABEL[st.status]||st.status}</span><span style="flex:1"></span>
      ${st.report?`<button class="ghost" data-rep="${esc(st.report)}" data-t="${esc(st.title)}">Details</button>`:""}
      <button data-run="${st.id}" ${st.status==="running"?"disabled":""}>${st.report?"Run again":"Run"}</button></div>
      <div class="what">${esc(st.what)}</div>
      ${last?`<div class="when">${esc(last)}</div>`:""}
      ${st.error?`<div class="err">${esc(st.error)}</div>`:""}
      ${st.note?`<div class="note">${esc(st.note)}</div>`:""}
      ${st.failed_parts.length?`<div class="err">Did not run cleanly: ${st.failed_parts.map(esc).join("<br>")}</div>`:""}
      ${brief(st.brief)}</article>`}).join("");
  $("today").innerHTML=`<div>Closed trades: <b>${s.today.closed}</b> · Net P&L: <b>Rs ${Number(s.today.net_pnl_rs).toLocaleString("en-IN")}</b></div>`+
    (s.session.morning?`<div class="note">Morning: ${esc(s.session.morning.decision)} · size x${esc(s.session.morning.size_factor)}</div>`:"");
  $("ticket").innerHTML=s.ticket&&!s.ticket.error?brief(s.ticket):"No plan yet.";
  $("takewrap").hidden=!(s.ticket&&!s.ticket.error)||s.paper.open.some(p=>p.id==="paper-"+s.ticket.plan_id);
  $("open").innerHTML=s.open_trades.length?"<table><tr><th>Contract</th><th>Side</th><th>Qty</th><th>Entry</th><th>Stop</th></tr>"+
    s.open_trades.map(t=>`<tr><td>${esc(t.contract)}</td><td>${esc(t.side)}</td><td>${esc(t.qty)}</td><td>${esc(t.entry)}</td><td>${esc(t.stop)}</td></tr>`).join("")+"</table>":"<span class='note'>None.</span>";
}
document.addEventListener("click",async e=>{
  const run=e.target.closest("[data-run]"),rep=e.target.closest("[data-rep]");
  if(run){run.disabled=true;const r=await api("/api/run/"+run.dataset.run,{});if(r.error)alert(r.error);refresh()}
  if(rep){const r=await api("/api/report/"+encodeURIComponent(rep.dataset.rep));$("dlgT").textContent=rep.dataset.t;$("dlgB").textContent=JSON.stringify(r,null,2);$("dlg").showModal()}
});
$("dlgX").onclick=()=>$("dlg").close();
$("save").onclick=async()=>{const b={};for(const k of["capital","symbols","risk_pct","underlying","universe","order_flow","trade_as","option_strike","spread_wing","margin_per_lot","option_check_minutes"])b[k]=$(k).value;await api("/api/settings",b);$("saved").textContent="Saved";setTimeout(()=>$("saved").textContent="",1500)};
let lastAlert=null;
function alertOnActions(s){
  const st=s.steps.find(x=>x.id==="in-trade");const acts=(st&&st.brief&&st.brief.actions)||[];
  const hot=s.market==="open"&&Array.isArray(acts)?acts.filter(a=>["EXIT","TRAIL","TIGHTEN","SET STOP"].includes(a.action)):[];
  document.title=hot.length?"⚠ "+hot.map(a=>a.action+" "+(a.contract||"")).join(", "):"nse-mcp · Today's workflow";
  if(lastAlert===null){lastAlert=s.alert_seq;return}   // no sound for alerts from before the page opened
  if(s.alert_seq>lastAlert){lastAlert=s.alert_seq;
    if(s.settings.sound!==false){try{const c=new AudioContext(),o=c.createOscillator();o.frequency.value=880;o.connect(c.destination);o.start();setTimeout(()=>{o.stop();c.close()},400)}catch(e){}}}
}
function actView(s){
  $("actfile").textContent=s.home.replace(/[\\/]$/,"")+(s.home.includes("\\")?"\\":"/")+"activity";
  $("act").innerHTML=s.activity.length?s.activity.map(e=>`<div class="${esc(e.kind)}"><time>${esc(new Date(e.at).toLocaleTimeString("en-IN",{timeZone:"Asia/Kolkata",hour:"2-digit",minute:"2-digit",second:"2-digit"}))}</time><span class="k">${esc(e.kind.toUpperCase())}</span>${esc(e.text)}</div>`).join(""):"<span class='note'>Nothing yet. Each run, alert and paper fill appears here.</span>";
}
async function saveAp(){await api("/api/settings",{autopilot:$("ap").checked,check_minutes:$("apmin").value});refresh()}
$("ap").onchange=saveAp;
function optVis(){$("optset").hidden=$("trade_as").value==="futures"}
$("trade_as").addEventListener("change",optVis);
$("snd").onchange=async()=>{await api("/api/settings",{sound:$("snd").checked});refresh()};$("apmin").onchange=saveAp;
$("pm").onchange=async()=>{await api("/api/settings",{paper:$("pm").checked});refresh()};
const rs=v=>"Rs "+Number(v||0).toLocaleString("en-IN",{maximumFractionDigits:2});
function paperView(s){
  const p=s.paper;
  $("paperopen").innerHTML=p.open.length?p.open.map(t=>`<div class="ptrade"><div class="row"><b style="flex:1">${esc(t.side)} ${esc(t.qty)} ${esc(t.contract)}</b>
    <button class="ghost" data-pclose="${esc(t.id)}">Close</button></div>
    <div>Entry ${esc(t.entry)} · stop ${esc(t.stop)}${t.target!=null?" · target "+esc(t.target):""}</div>
    <div>LTP ${esc(t.last_ltp??"–")} · P&L <b>${t.last_pnl_rs==null?"–":esc(rs(t.last_pnl_rs))}</b>${t.last_action?" · <span title='"+esc(t.last_reason)+"'>"+esc(t.last_action)+"</span>":""}</div></div>`).join(""):"<span class='note'>No open paper trades.</span>";
  const d=p.today,a=p.all_time;
  $("paperstats").innerHTML=`Today: ${d.trades} closed, net <b>${esc(rs(d.net_pnl))}</b>`+(p.open.length?`, open ${esc(rs(p.open_pnl_rs))}`:"")+
    `<br>All paper trades: ${a.trades}`+(a.trades?`, win rate ${a.win_rate_pct}%, avg ${a.avg_r}R, net <b>${esc(rs(a.net_pnl))}</b>`:"")+
    (p.closed_today.length?"<br>"+p.closed_today.map(c=>`${esc(c.contract)} ${esc(c.side)} ${esc(c.entry)} → ${esc(c.exit)}: ${esc(rs(c.net_pnl))} (${esc(c.exit_reason)})`).join("<br>"):"");
}
async function paperAct(action,body){$("papermsg").textContent="Working…";const r=await api("/api/paper/"+action,body);
  $("papermsg").style.color=r.ok===false||r.error?"var(--fail)":"";$("papermsg").textContent=r.error||(action==="take"?`Paper trade taken: ${r.side} ${r.qty} ${r.contract} at ${r.entry} (${r.fill}).`:action==="close"&&r.closed?`Closed at ${r.closed.exit}: ${rs(r.closed.net_pnl)} net.`:"Done.");refresh()}
let unlogKey="";
function unlogView(s){
  const u=s.unlogged||[];$("unlogbox").hidden=!u.length;
  const key=u.map(x=>x.security_id).join(",");if(key===unlogKey)return;unlogKey=key;
  $("unlog").innerHTML=u.map(x=>`<div class="ptrade"><b>${esc(x.side)} ${esc(x.qty)} ${esc(x.contract)}</b> at ${esc(x.entry)}
    <div class="row"><label style="margin:0;flex:1">Stop<input id="us-${esc(x.security_id)}" inputmode="decimal" placeholder="${x.side==="short"?"above":"below"} ${esc(x.entry)}"></label>
    <label style="margin:0;flex:1">Target<input id="ut-${esc(x.security_id)}" inputmode="decimal" placeholder="optional"></label></div>
    <p><button data-unlog="${esc(x.security_id)}">Log with this stop</button></p></div>`).join("");
}
document.addEventListener("click",async e=>{const b=e.target.closest("[data-unlog]");if(!b)return;const id=b.dataset.unlog;
  b.disabled=true;$("unlogmsg").textContent="Logging…";
  const r=await api("/api/journal/log-dhan",{security_id:id,stop:$("us-"+id).value,target:$("ut-"+id).value});
  b.disabled=false;$("unlogmsg").style.color=r.ok?"var(--done)":"var(--fail)";
  $("unlogmsg").textContent=r.ok?`Logged ${r.contract} with stop ${r.stop}. Re-checking the trade…`:(r.error||"failed");
  if(r.ok){unlogKey="";refresh()}});
$("papertake").onclick=()=>paperAct("take",{});
document.addEventListener("click",e=>{const b=e.target.closest("[data-pclose]");if(b&&confirm("Close this paper trade at the live price?"))paperAct("close",{id:b.dataset.pclose})});
let modeSet=false;
function mode(){return document.querySelector("input[name=mode]:checked")?.value||"token"}
function setMode(m){document.querySelector(`input[name=mode][value=${m}]`).checked=true;$("m-token").hidden=m!=="token";$("m-totp").hidden=m!=="totp"}
function forgetBtn(show){$("credforget").hidden=!show}
document.querySelectorAll("input[name=mode]").forEach(r=>r.onchange=()=>setMode(mode()));
function say(ok,msg){$("credmsg").style.color=ok?"var(--done)":"var(--fail)";$("credmsg").textContent=msg}
$("credsave").onclick=async()=>{
  $("credmsg").style.color="";$("credmsg").textContent="Saving…";
  const r=mode()==="totp"
    ?await api("/api/credentials/auto",{client_id:$("cid").value,pin:$("pin").value,totp_secret:$("sec").value})
    :await api("/api/credentials",{client_id:$("cid").value,access_token:$("tok").value});
  if(r.error){say(false,r.error);return}
  $("tok").value="";$("pin").value="";$("sec").value="";
  if(r.login)say(r.login.ok,r.login.message);else say(true,"Saved.");
  refresh();
};
$("credforget").onclick=async()=>{await api("/api/credentials/forget",{});setMode("token");say(true,"PIN and TOTP secret removed from this PC.");refresh()};
$("credtest").onclick=async()=>{
  $("credmsg").style.color="";$("credmsg").textContent="Checking…";
  const r=await api("/api/credentials/test",{});
  $("credmsg").style.color=r.ok?"var(--done)":"var(--fail)";$("credmsg").textContent=r.message||r.error;
};
refresh();setInterval(refresh,5000);
</script>
</body>
</html>
"""
