"""Paper trading: take a plan as a simulated trade, follow it with live prices, close it on the exit rules.

Nothing here sends an order. A paper trade is a row in ~/.nse-trading/paper/, kept apart from the real
trade journal so the circuit breaker and your real stats never mix with simulated fills.

  positions.json  open paper trades, in the exit manager's positions format (it updates stop/high-water)
  journal.json    closed paper trades with entry, exit, reason, gross and net P&L (estimated charges)

Fills are simulated: the entry fills at the live price when one is available (as a market order would),
otherwise at the plan's entry. Exits fill at the price the exit manager saw when it said EXIT.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from nse_core import charges as CH
from nse_core.plan import home
from nse_core.timeutil import now_ist

KINDS = {"future": "future", "option": "option", "equity_intraday": "equity_intraday", "equity": "equity"}


def paper_dir() -> Path:
    return home() / "paper"


def positions_file() -> Path:
    return paper_dir() / "positions.json"


def journal_file() -> Path:
    return paper_dir() / "journal.json"


def _read(p: Path) -> list:
    if not p.exists():
        return []
    try:
        v = json.loads(p.read_text(encoding="utf-8"))
        return v if isinstance(v, list) else []
    except ValueError:
        return []


def _write(p: Path, rows: list) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, indent=2, default=str), encoding="utf-8")
    tmp.replace(p)


def open_positions() -> list[dict]:
    return _read(positions_file())


def closed_trades() -> list[dict]:
    return _read(journal_file())


def position_from_plan(p: dict, qty: int, now: datetime) -> dict:
    """An exit-manager position for a plan (same fields the exit manager builds for --plan)."""
    inst = p["instrument"]
    pos = {"id": f"paper-{p['id']}", "plan_id": p["id"], "paper": True, "symbol": p.get("symbol"),
           "contract": p.get("contract") or p["symbol"], "instrument": inst, "side": p["side"], "qty": int(qty),
           "entry": float(p["entry"]), "stop": float((p.get("exit") or {}).get("stop", p["stop"])),
           "target": p.get("target"), "security_id": p.get("security_id"),
           "segment": p.get("segment") or ("NSE_EQ" if inst.startswith("equity") else "NSE_FNO"),
           "intraday": inst != "equity", "entry_time": now.isoformat(timespec="seconds"),
           "plan_entry": float(p["entry"]), "setup": p.get("setup") or p.get("created_by")}
    for k in ("trail_pct", "trail_after_pct", "max_hold_minutes"):
        if p.get(k) is not None:
            pos[k] = p[k]
    if inst == "option" and p.get("option"):
        pos["expiry"] = p["option"].get("expiry")
        if p["option"].get("security_id"):
            pos["security_id"] = p["option"]["security_id"]
    if p.get("intraday") is not None:
        pos["intraday"] = bool(p["intraday"])
    if p.get("legs"):
        pos["legs"] = p["legs"]
        pos["security_id"] = None
    ul = p.get("underlying_levels")
    if ul and inst != "option":
        pos["spot_invalidation"] = {"below" if p["side"] == "long" else "above": ul["stop"]}
    return pos


def plan_quantity(p: dict) -> tuple[int | None, str]:
    """Units to trade on paper: the sizer's quantity, cut to the circuit breaker's budget on REDUCE."""
    size = p.get("size") or {}
    qty = size.get("quantity") or p.get("qty")
    if not qty:
        return None, "the plan has no size yet: run Scan and plan (it runs the position sizer)"
    qty = int(qty)
    rc = p.get("risk_check") or {}
    if rc.get("result") == "BLOCK":
        return None, f"the circuit breaker blocks this plan: {rc.get('why')}"
    cap = rc.get("max_qty_within_budget")
    if rc.get("result") == "REDUCE" and cap is not None and int(cap) < qty:
        if int(cap) <= 0:
            return None, f"REDUCE leaves no room in today's risk budget: {rc.get('why')}"
        return int(cap), f"cut from {qty} to {int(cap)} units to fit today's risk budget"
    return qty, "as sized"


def take(p: dict, ltp: float | None = None, now: datetime | None = None) -> dict:
    """Open a paper trade for plan p. Refuses a second paper trade for the same plan."""
    now = now or now_ist()
    rows = open_positions()
    pid = f"paper-{p['id']}"
    if any(r.get("id") == pid for r in rows) or any(r.get("id") == pid for r in closed_trades()):
        return {"ok": False, "error": "this plan was already taken as a paper trade"}
    qty, why_qty = plan_quantity(p)
    if not qty:
        return {"ok": False, "error": why_qty}
    pos = position_from_plan(p, qty, now)
    if ltp is not None:
        # a live fill: entering past the stop would be an instant loss, so refuse it like a trader would
        sgn = 1 if pos["side"] == "long" else -1
        if sgn * (float(ltp) - pos["stop"]) <= 0:
            return {"ok": False, "error": f"price {ltp} is already past the stop {pos['stop']}: setup failed, not taken"}
        pos["entry"] = float(ltp)
        pos["fill"] = "live price"
    else:
        pos["fill"] = "plan entry (no live price)"
    pos["high_water"] = pos["entry"]
    pos["initial_stop"] = pos["stop"]
    pos["qty_note"] = why_qty
    rows.append(pos)
    _write(positions_file(), rows)
    return {"ok": True, "position": pos}


def _close_row(pos: dict, price: float, reason: str, now: datetime) -> dict:
    side, qty, entry = pos["side"], int(pos["qty"]), float(pos["entry"])
    sgn = 1 if side == "long" else -1
    gross = round(sgn * (price - entry) * qty, 2)
    try:
        cost = CH.round_trip(KINDS.get(pos.get("instrument"), "future"), entry, price, qty, side)["total"]
        if pos.get("legs"):
            cost = round(cost * len(pos["legs"]), 2)  # each leg is traded both ways
    except Exception:  # charges are an estimate; never block a close on them
        cost = None
    risk = abs(entry - float(pos.get("initial_stop") or pos.get("stop") or entry))
    return {**{k: pos.get(k) for k in ("id", "plan_id", "symbol", "contract", "instrument", "side", "qty",
                                       "entry", "entry_time", "fill", "setup")},
            "initial_stop": pos.get("initial_stop", pos.get("stop")), "exit": round(float(price), 2),
            "exit_time": now.isoformat(timespec="seconds"), "exit_reason": reason,
            "gross_pnl": gross, "charges": cost, "net_pnl": round(gross - cost, 2) if cost is not None else gross,
            "r_multiple": round(sgn * (price - entry) / risk, 2) if risk else None, "paper": True}


def close(pid: str, price: float, reason: str, now: datetime | None = None) -> dict:
    now = now or now_ist()
    rows = open_positions()
    pos = next((r for r in rows if r.get("id") == pid), None)
    if not pos:
        return {"ok": False, "error": f"no open paper trade {pid}"}
    row = _close_row(pos, float(price), reason, now)
    _write(journal_file(), closed_trades() + [row])
    _write(positions_file(), [r for r in rows if r.get("id") != pid])
    return {"ok": True, "closed": row}


def apply_checks(results: list[dict], now: datetime | None = None) -> dict:
    """Record what the exit manager said for each paper position; close the ones it says EXIT."""
    now = now or now_ist()
    by_id = {r.get("id"): r for r in results or [] if isinstance(r, dict)}
    rows = open_positions()
    closed, still = [], []
    for pos in rows:
        r = by_id.get(pos.get("id"))
        if not r:
            still.append(pos)
            continue
        pos.update(last_ltp=r.get("ltp"), last_action=r.get("action"), last_reason=r.get("reason"),
                   last_pnl_rs=r.get("pnl_rs"), last_checked=now.isoformat(timespec="seconds"))
        if r.get("action") == "EXIT" and r.get("ltp") is not None:
            row = _close_row(pos, float(r["ltp"]), r.get("reason") or "exit rule", now)
            closed.append(row)
        else:
            still.append(pos)
    if closed:
        _write(journal_file(), closed_trades() + closed)
    _write(positions_file(), still)
    return {"closed": closed, "open": still}


def stats(day: str | None = None) -> dict:
    rows = closed_trades()
    if day:
        rows = [r for r in rows if str(r.get("exit_time", ""))[:10] == day]
    wins = [r for r in rows if (r.get("net_pnl") or 0) > 0]
    net = round(sum(float(r.get("net_pnl") or 0) for r in rows), 2)
    return {"trades": len(rows), "wins": len(wins), "losses": len(rows) - len(wins),
            "win_rate_pct": round(100 * len(wins) / len(rows), 1) if rows else None,
            "gross_pnl": round(sum(float(r.get("gross_pnl") or 0) for r in rows), 2), "net_pnl": net,
            "avg_r": round(sum(float(r.get("r_multiple") or 0) for r in rows) / len(rows), 2) if rows else None}


def status(now: datetime | None = None) -> dict:
    now = now or now_ist()
    today = now.date().isoformat()
    opened = open_positions()
    return {"open": [{k: p.get(k) for k in ("id", "contract", "side", "qty", "entry", "stop", "target", "last_ltp",
                                            "last_pnl_rs", "last_action", "last_reason", "last_checked", "fill")}
                     for p in opened],
            "open_pnl_rs": round(sum(float(p.get("last_pnl_rs") or 0) for p in opened), 2),
            "today": stats(today), "all_time": stats(),
            "closed_today": [r for r in closed_trades() if str(r.get("exit_time", ""))[:10] == today],
            "files": {"positions": str(positions_file()), "journal": str(journal_file())}}
