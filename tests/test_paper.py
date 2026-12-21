"""Paper trading: take a plan, follow it with the real exit manager, close on the rules, keep a paper journal."""
import json
from datetime import datetime

import pytest

from nse_core import plan as PL
from nse_core.timeutil import IST
from nse_mcp import paper as PT
from nse_mcp import registry, runner
from nse_mcp.workflows import Workflows

SKILLS = registry.skills_dir()


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("NSE_TRADING_HOME", str(tmp_path))
    monkeypatch.setenv("NSE_JOURNAL", str(tmp_path / "journal.csv"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("DHAN_ENV_FILE", str(tmp_path / ".nse-trading" / "dhan.env"))
    return tmp_path


def sized_plan(qty=75, check=None):
    p = PL.new("NIFTY", "future", "long", 26090, 26000, 26270, created_by="nse-orb-scanner",
               security_id="35001", lot_size=75)
    p["size"] = {"quantity": qty, "lots": qty // 75, "risk_rs": 90 * qty}
    if check:
        p["risk_check"] = check
    PL.save(p)
    return p


class QuoteRunner:
    """Runs the real exit manager, with --live swapped for a quotes file holding `price`."""
    def __init__(self, home, price):
        self.home, self.price, self.calls = home, price, []

    def __call__(self, script, args, **kw):
        args = [str(a) for a in args]
        self.calls.append((kw["name"], args))
        if kw["name"] != "exit_manager":
            return {"tool": kw["name"], "ok": True, "result": {}}
        pos = json.loads(open(args[args.index("--positions") + 1]).read())
        q = self.home / "quotes.json"
        q.write_text(json.dumps({p["id"]: self.price for p in pos}))
        args = [a for a in args if a != "--live"] + ["--quotes", str(q), "--now", "2026-12-21T10:30"]
        return runner.run_script(script, args, json_flag=True, uses_market_data=False, name=kw["name"], save=False)


def wf(r):
    return Workflows(registry.by_skill(registry.discover(SKILLS)), runner=r)


def test_take_fills_at_live_price_and_refuses_twice(home):
    p = sized_plan()
    w = wf(QuoteRunner(home, 26100))
    out = w.paper_take(save=False)["summary"]
    assert out["ok"] and out["entry"] == 26100 and out["qty"] == 75 and out["fill"] == "live price"
    assert PT.open_positions()[0]["initial_stop"] == 26000
    assert not w.paper_take(save=False)["summary"]["ok"]
    assert not (PT.paper_dir() / "probe.json").exists()
    assert PT.open_positions()[0]["plan_id"] == p["id"]


def test_take_refuses_price_past_stop(home):
    sized_plan()
    out = wf(QuoteRunner(home, 25990)).paper_take(save=False)["summary"]
    assert out["ok"] is False and "past the stop" in out["error"]
    assert PT.open_positions() == []


def test_reduce_cuts_quantity_and_block_refuses():
    p = sized_plan(150, {"result": "REDUCE", "why": "budget", "max_qty_within_budget": 75})
    assert PT.plan_quantity(p) == (75, "cut from 150 to 75 units to fit today's risk budget")
    p["risk_check"] = {"result": "BLOCK", "why": "HALT"}
    assert PT.plan_quantity(p)[0] is None
    p.pop("size"); p.pop("risk_check")
    assert "no size" in PT.plan_quantity(p)[1]


def test_check_holds_then_target_closes_with_charges(home):
    sized_plan()
    r = QuoteRunner(home, 26100)
    w = wf(r)
    w.paper_take(save=False)
    r.price = 26150
    s = w.paper_check()["summary"]
    assert s["open"] == 1 and s["checked"][0]["action"] == "HOLD"
    assert PT.open_positions()[0]["last_pnl_rs"] == 50 * 75
    r.price = 26280
    s = w.paper_check()["summary"]
    assert s["open"] == 0 and s["closed"][0]["exit_reason"].startswith("target")
    row = PT.closed_trades()[0]
    assert row["gross_pnl"] == 180 * 75 and 0 < row["charges"] < 3000 and row["net_pnl"] < row["gross_pnl"]
    assert row["r_multiple"] == 1.8 and row["paper"] is True
    assert "--update" in r.calls[-1][1]


def test_stop_hit_closes_at_a_loss(home):
    sized_plan()
    r = QuoteRunner(home, 26100)
    w = wf(r)
    w.paper_take(save=False)
    r.price = 25990
    w.paper_check()
    row = PT.closed_trades()[0]
    assert row["exit_reason"].startswith("stop") and row["gross_pnl"] == -110 * 75 and row["r_multiple"] == -1.1


def test_square_off_at_1515():
    pos = {"id": "paper-x", "side": "short", "qty": 65, "entry": 140, "stop": 170, "instrument": "option",
           "contract": "NIFTY 25950 CE"}
    PT._write(PT.positions_file(), [pos])
    out = PT.apply_checks([{"id": "paper-x", "ltp": 120, "action": "EXIT", "reason": "intraday square-off time 15:15"}],
                          datetime(2026, 12, 21, 15, 16, tzinfo=IST))
    assert out["open"] == [] and out["closed"][0]["gross_pnl"] == 20 * 65
    st = PT.status(datetime(2026, 12, 21, 15, 30, tzinfo=IST))
    assert st["today"]["trades"] == 1 and st["today"]["wins"] == 1 and st["open"] == []


def test_manual_close_and_status(home):
    sized_plan()
    w = wf(QuoteRunner(home, 26100))
    pid = w.paper_take(save=False)["summary"]["id"]
    out = w.paper_close(pid, save=False)["summary"]
    assert out["ok"] and out["closed"]["exit"] == 26100 and out["closed"]["exit_reason"] == "closed by hand"
    assert w.paper_status()["all_time"]["trades"] == 1


def test_scan_and_plan_takes_paper_trade_on_pass(home):
    w = wf(None)
    w.save_session(morning={"size_factor": 1, "trade_today": True}, capital=400000)
    sized_plan()

    def fake(script, args, **kw):
        res = {"orb_scanner": {"results": [{"symbol": "NIFTY", "state": "TRIGGERED"}]},
               "intraday_time_machine": {"verdict": "FAVOURABLE"},
               "drawdown_circuit_breaker": {"plan_check": {"result": "PASS", "why": "fits"}},
               "exit_manager": [{"id": "x", "ltp": 26095, "action": "HOLD"}]}.get(kw["name"], {})
        return {"tool": kw["name"], "ok": True, "result": res}
    w.run_script = fake
    s = w.scan_and_plan(save=False, paper=True)["summary"]
    assert s["paper_trade"]["ok"] and s["paper_trade"]["entry"] == 26095
    assert "Paper trade taken" in s["next"]
    s2 = w.scan_and_plan(save=False)["summary"]
    assert "paper_trade" not in s2


def test_check_trade_follows_paper_when_no_dhan_positions(home):
    sized_plan()
    r = QuoteRunner(home, 26100)
    w = wf(r)
    w.paper_take(save=False)
    out = w.check_trade()
    assert out["summary"]["source"] == "paper" and out["summary"]["actions"][0]["action"] == "HOLD"
    names = [c[0] for c in r.calls]
    assert names.count("exit_manager") == 2  # take probe + paper check; no plan.json fallback




def _chain(home):
    from nse_core import io
    from nse_core.dhan_client import chain_to_rows
    rows = []
    for k in range(-6, 7):
        strike = 26000 + 50 * k
        for opt, d in (("CE", 0.5 - 0.08 * k), ("PE", -(0.5 + 0.08 * k))):
            d = max(-0.98, min(0.98, d))
            px = max(2.0, 120 - 45 * k if opt == "CE" else 120 + 45 * k)
            rows.append({"expiry": "2026-12-29", "strike": float(strike), "option_type": opt, "ltp": px, "iv": 0.12,
                         "delta": d, "gamma": 0.0011, "bid": px - 0.5, "ask": px + 0.5, "security_id": str(40000 + k * 2 + (opt == "PE"))})
    p = home / "chain.csv"
    io.save_chain(p, {"spot": 26012.4, "expiry": "2026-12-29", "rows": rows})
    return p


@pytest.mark.parametrize("trade_as,side,legs", [("option_buy", "long", 0), ("option_spread", "short", 2)])
def test_option_trade_from_scan(home, trade_as, side, legs):
    chain = _chain(home)
    w = wf(None)
    w.save_session(morning={"size_factor": 1, "trade_today": True}, capital=1000000)
    PL.save(PL.new("NIFTY", "future", "long", 26010, 25960, 26110, created_by="nse-orb-scanner", lot_size=65))
    real = runner.run_script

    def fake(script, args, **kw):
        n = kw["name"]
        if n == "orb_scanner":
            return {"ok": True, "result": {"results": [{"symbol": "NIFTY", "state": "TRIGGERED"}]}}
        if n == "intraday_time_machine":
            return {"ok": True, "result": {"verdict": "FAVOURABLE"}}
        if n == "drawdown_circuit_breaker":
            return {"ok": True, "result": {"plan_check": {"result": "PASS", "why": "fits"}}}
        if n == "options_strategy_advisor_option_plan":
            args = list(args) + ["--chain", str(chain)]
        if n == "exit_manager":
            pos = json.loads(open(args[args.index("--positions") + 1]).read())
            q = home / "q.json"
            q.write_text(json.dumps({p["id"]: pos[0]["entry"] for p in pos}))
            args = [str(a) for a in args if a != "--live"] + ["--quotes", str(q), "--now", "2026-12-21T10:30"]
        return real(script, [str(a) for a in args], json_flag=kw.get("json_flag", True), uses_market_data=False,
                    name=n, save=False)
    w.run_script = fake
    s = w.scan_and_plan(save=False, paper=True, trade_as=trade_as)["summary"]
    assert s["result"] == "PASS", s
    assert s["ticket"]["contract"].startswith("NIFTY 29DEC26") and s["ticket"]["side"] == side
    assert s["paper_trade"]["ok"], s["paper_trade"]
    pos = PT.open_positions()[0]
    assert pos["instrument"] == "option" and len(pos.get("legs") or []) == legs
    assert pos["intraday"] is (trade_as != "option_spread")
