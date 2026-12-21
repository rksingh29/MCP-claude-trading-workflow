"""nse-mcp: registry, runner hygiene, workflow chaining and the MCP server surface."""
import asyncio
import json
from datetime import date, datetime
from pathlib import Path

import pytest

from nse_core.timeutil import IST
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


# ---------------- registry ----------------
def test_every_skill_is_a_tool():
    tools = registry.discover(SKILLS)
    skills = {p.parent.name for p in SKILLS.glob("*/SKILL.md")}
    assert {t.skill for t in tools} == skills
    names = [t.name for t in tools]
    assert len(names) == len(set(names))
    assert "portfolio" in names and "options_strategy_advisor_strategy" in names
    assert "fno_tax_helper" in names and not any("tax_rules" in n for n in names)
    t = {x.name: x for x in tools}
    assert t["orb_scanner"].uses_market_data and not t["position_sizer"].uses_market_data
    assert not t["trade_journal"].json_flag and t["exit_manager"].json_flag
    assert "never places orders" in t["exit_manager"].description


# ---------------- hygiene ----------------
@pytest.mark.parametrize("when,expected", [
    (datetime(2026, 12, 21, 10, 0, tzinfo=IST), "open"),
    (datetime(2026, 12, 21, 9, 5, tzinfo=IST), "pre_open"),
    (datetime(2026, 12, 21, 16, 0, tzinfo=IST), "closed"),
    (datetime(2026, 12, 20, 11, 0, tzinfo=IST), "weekend"),
])
def test_market_status(when, expected):
    assert runner.market_status(when) == expected


def test_market_status_holiday(monkeypatch):
    from nse_core import contracts
    monkeypatch.setattr(contracts, "load_holidays", lambda *a, **k: {date(2026, 12, 25)})
    assert runner.market_status(datetime(2026, 12, 25, 11, 0, tzinfo=IST)) == "holiday"


def test_data_delay():
    open_ = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    shut = datetime(2026, 12, 21, 18, 0, tzinfo=IST)
    assert runner.data_delay(True, open_) == "real-time"
    assert runner.data_delay(True, shut) == "stalled"
    assert runner.data_delay(False, open_) == "n/a"


def test_report_name():
    assert runner.report_name("morning routine", datetime(2026, 12, 21, 8, 52, tzinfo=IST)) == \
        "2026-12-21_0852_morning-routine.json"


def test_run_script_envelope_and_report(home):
    script = SKILLS / "nse-position-sizer" / "scripts" / "size.py"
    out = runner.run_script(script, ["option-buy", "--underlying", "NIFTY", "--entry", 120, "--stop", 85,
                                     "--capital", 500000], name="position_sizer", save=True)
    assert out["ok"] and out["data_delay"] == "n/a" and out["result"]["recommended_lots"] == 2
    assert datetime.fromisoformat(out["generated_at"]).utcoffset().total_seconds() == 19800
    saved = Path(out["report_path"])
    assert saved.parent == home / "reports" and saved.name.endswith("_position_sizer.json")
    assert json.loads(saved.read_text())["result"]["quantity"] == 130


def test_run_script_error_is_reported_not_raised():
    script = SKILLS / "nse-position-sizer" / "scripts" / "size.py"
    out = runner.run_script(script, ["option-buy"])
    assert out["ok"] is False and "required" in out["error"]


def test_token_never_echoed(monkeypatch):
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "supersecrettoken123")
    assert "supersecret" not in runner._scrub("auth failed for supersecrettoken123")
    assert runner._scrub('{"access-token": "abc.def"}') == '{"access-token": "***"}'


# ---------------- workflows (scripts stubbed) ----------------
class Stub:
    """Fake runner: returns canned results by tool name and records the calls."""
    def __init__(self, results):
        self.results, self.calls = results, []

    def __call__(self, script, args, **kw):
        name = kw["name"]
        self.calls.append((name, [str(a) for a in args]))
        r = self.results.get(name, {})
        r = r(args) if callable(r) else r
        return {"tool": name, "ok": True, "result": r}


def wf(stub):
    tools = registry.by_skill(registry.discover(SKILLS))
    return Workflows(tools, runner=stub)


def test_morning_halt_stops_early():
    st = Stub({"economic_calendar": {"events": []},
               "drawdown_circuit_breaker": {"decision": "HALT", "size_factor": 0.0, "reasons": ["daily loss hit"]}})
    out = wf(st).morning_routine(500000, save=False)
    assert out["summary"]["trade_today"] is False and out["summary"]["size_factor"] == 0
    assert [c[0] for c in st.calls] == ["economic_calendar", "drawdown_circuit_breaker"]


def test_morning_combines_factors_and_saves_session(home):
    today = datetime.now(IST).date().isoformat()
    st = Stub({"economic_calendar": {"events": [{"date": today, "event": "NIFTY weekly expiry", "impact": "expiry"}]},
               "drawdown_circuit_breaker": {"decision": "ALLOW", "size_factor": 1.0, "max_new_risk_today_rs": 10000},
               "exposure_coach": {"size_factor": 0.75, "exposure_pct": [40, 60], "stance": "Neutral", "bias": "neutral"},
               "technical_analyst": {"cpr": {"pivot": 26000}}})
    w = wf(st)
    out = w.morning_routine(500000, symbols="NIFTY,BANKNIFTY", save=True)
    s = out["summary"]
    assert s["size_factor"] == 0.5 and s["event_size_factor"] == 0.5 and s["factors"]["exposure"] == 0.75
    assert set(out["steps"]["levels"]) == {"NIFTY", "BANKNIFTY"}
    ex_args = dict(st.calls)["exposure_coach"]
    for flag in ("--trend", "--ftd", "--vix", "--sectors", "--circuit"):
        assert flag in ex_args
    assert w.session()["morning"]["size_factor"] == 0.5 and w.session()["capital"] == 500000
    assert Path(out["report_path"]).name.endswith("_morning_routine.json")


def test_scan_waits_without_trigger():
    st = Stub({"orb_scanner": {"results": [{"symbol": "NIFTY", "state": "ARMED"}]}})
    out = wf(st).scan_and_plan(500000, save=False)
    assert out["summary"]["result"] == "WAIT" and len(st.calls) == 1


def test_scan_skips_unfavourable():
    st = Stub({"orb_scanner": {"results": [{"symbol": "NIFTY", "state": "TRIGGERED"}]},
               "intraday_time_machine": {"verdict": "UNFAVOURABLE", "why": "stop first"}})
    out = wf(st).scan_and_plan(500000, save=False)
    assert out["summary"]["result"] == "SKIP"
    assert "position_sizer" not in [c[0] for c in st.calls]


def test_scan_full_chain_uses_morning_factor(home):
    from nse_core import plan as PL
    w = wf(None)
    w.save_session(morning={"size_factor": 0.5, "trade_today": True}, capital=400000)
    PL.save(PL.new("NIFTY", "future", "long", 26090, 26000, 26270, created_by="test"))
    st = Stub({"orb_scanner": {"results": [{"symbol": "NIFTY", "state": "TRIGGERED"}]},
               "intraday_time_machine": {"verdict": "FAVOURABLE"},
               "drawdown_circuit_breaker": {"plan_check": {"result": "PASS", "why": "fits"}}})
    w.run_script = st
    out = w.scan_and_plan(save=False)
    calls = dict(st.calls)
    assert calls["position_sizer"][:3] == ["plan", "--capital", "400000"]
    assert calls["position_sizer"][-2:] == ["--size-factor", "0.5"]
    assert "--plan" in calls["drawdown_circuit_breaker"]
    assert out["summary"]["result"] == "PASS" and out["summary"]["ticket"]["entry"] == 26090
    assert [c for c in st.calls if c[0] == "orb_scanner"][1][1][-2:] == ["--write-plan", "NIFTY"]


def test_scan_respects_morning_halt():
    w = wf(Stub({}))
    w.save_session(morning={"trade_today": False}, capital=1)
    assert w.scan_and_plan(save=False)["summary"]["result"] == "NO TRADE"


def test_check_trade_prefers_dhan_positions():
    st = Stub({"portfolio": {"exit_positions": [{"id": "j1"}], "day_pnl": {"total_rs": 100}},
               "exit_manager": [{"id": "j1", "action": "TRAIL", "new_stop": 110}],
               "intraday_oi_monitor": {"recent": {"read": "Long build-up"}}})
    out = wf(st).check_trade()
    assert out["summary"]["source"] == "dhan" and out["summary"]["actions"][0]["action"] == "TRAIL"
    assert "--live" in dict(st.calls)["exit_manager"]


def test_check_trade_falls_back_to_plan():
    st = Stub({"portfolio": {"exit_positions": []}, "exit_manager": [{"id": "p", "action": "HOLD"}]})
    out = wf(st).check_trade(plan_ltp=26100)
    assert out["summary"]["source"] == "plan"
    assert dict(st.calls)["exit_manager"][:2] == ["--plan", "--update"]


# ---------------- the real server ----------------
def test_server_lists_tools_and_prompts():
    pytest.importorskip("mcp")
    from nse_mcp.server import build_server
    srv = build_server(registry.discover(SKILLS))
    tools = asyncio.run(srv.list_tools())
    names = {t.name for t in tools}
    assert {"morning_routine", "scan_and_plan", "log_trade", "check_trade", "end_of_day", "weekly_review",
            "monthly_review", "market_clock", "portfolio", "orb_scanner"} <= names
    prompts = {p.name for p in asyncio.run(srv.list_prompts())}
    assert prompts == {"pre-open", "open", "in-trade", "close", "weekly"}


@pytest.mark.parametrize("mode,flow,expect", [
    ("gate", {"ok": True, "result": {"verdict": "AGAINST", "why": ["volume delta -40% of volume runs against the long"]}}, "SKIP"),
    ("warn", {"ok": True, "result": {"verdict": "AGAINST", "why": ["x"]}}, "PASS"),
    ("gate", {"ok": False, "error": "no order book"}, "PASS"),
])
def test_order_flow_gate(home, mode, flow, expect):
    from nse_core import plan as PL
    w = wf(None)
    w.save_session(morning={"size_factor": 1, "trade_today": True}, capital=400000)
    PL.save(PL.new("NIFTY", "future", "long", 26090, 26000, 26270, created_by="test"))
    res = {"orb_scanner": {"ok": True, "result": {"results": [{"symbol": "NIFTY", "state": "TRIGGERED"}]}},
           "intraday_time_machine": {"ok": True, "result": {"verdict": "FAVOURABLE"}},
           "order_flow": flow,
           "drawdown_circuit_breaker": {"ok": True, "result": {"plan_check": {"result": "PASS", "why": "fits"}}}}
    calls = []

    def run(script, args, **kw):
        calls.append(kw["name"])
        return dict(res.get(kw["name"], {"ok": True, "result": {}}))
    w.run_script = run
    out = w.scan_and_plan(save=False, order_flow=mode)
    s = out["summary"]
    assert s["result"] == expect and "order_flow" in s
    if expect == "SKIP":
        assert "order flow runs against" in s["why"] and "position_sizer" not in calls
    if not flow["ok"]:
        assert s["order_flow"]["verdict"] == "UNAVAILABLE" and out["steps"]["order_flow"]["expected"]
