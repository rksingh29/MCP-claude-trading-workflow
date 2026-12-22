"""Workflow dashboard: step status, state, auth and running a step."""
import json
import threading
import time as _time
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer

import pytest

from nse_core.timeutil import IST
from nse_mcp import dashboard as D
from nse_mcp.runner import save_report


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("NSE_TRADING_HOME", str(tmp_path))
    monkeypatch.setenv("NSE_JOURNAL", str(tmp_path / "journal.csv"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Path.home() on Windows
    monkeypatch.setenv("DHAN_ENV_FILE", str(tmp_path / ".nse-trading" / "dhan.env"))
    monkeypatch.delenv("DHAN_CLIENT_ID", raising=False)
    monkeypatch.delenv("DHAN_ACCESS_TOKEN", raising=False)
    return tmp_path


MON = datetime(2026, 12, 21, 10, 0, tzinfo=IST)


@pytest.mark.parametrize("sid,now,expected", [
    ("pre-open", MON, "missed"), ("open", MON, "now"), ("close", MON, "upcoming"),
    ("log", MON, "when needed"), ("pre-open", datetime(2026, 12, 20, 10, 0, tzinfo=IST), "rest"),
])
def test_step_status(sid, now, expected):
    from nse_mcp.runner import market_status
    assert D.step_status(D.STEP_BY_ID[sid], now, None, False, market_status(now)) == expected


def test_step_status_done_running_failed():
    st = D.STEP_BY_ID["open"]
    assert D.step_status(st, MON, {"summary": {}}, False, "open") == "done"
    assert D.step_status(st, MON, {"ok": False}, False, "open") == "failed"
    assert D.step_status(st, MON, None, True, "open") == "running"


def test_state_reads_todays_reports():
    save_report("morning_routine", {"generated_at": "x", "summary": {"decision": "ALLOW", "size_factor": 0.5},
                                    "steps": {"vix": {"ok": False, "error": "no Dhan"}, "levels": {"NIFTY": {"ok": True}}}})
    app = D.App()
    s = app.state()
    pre = next(x for x in s["steps"] if x["id"] == "pre-open")
    assert pre["status"] == "done" and pre["brief"]["decision"] == "ALLOW"
    assert pre["failed_parts"] == ["vix: no Dhan"]
    assert s["dhan_credentials"] is False and s["open_trades"] == []


def test_settings_roundtrip():
    app = D.App()
    s = app.save_settings({"capital": "500000", "symbols": "nifty"})
    assert s["capital"] == 500000 and s["symbols"] == "NIFTY" and app.settings()["capital"] == 500000


def test_pre_open_needs_capital():
    app = D.App()
    app.start("pre-open", {})
    for _ in range(50):
        if "pre-open" not in app.running:
            break
        _time.sleep(0.05)
    assert "capital" in app.errors["pre-open"]


def test_http_requires_key_and_localhost():
    app = D.App()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), D.make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/state")
        assert e.value.code == 403
        page = urllib.request.urlopen(f"{base}/?k={app.key}").read().decode()
        assert "Today's trading workflow" in page and app.key in page
        st = json.loads(urllib.request.urlopen(f"{base}/api/state?k={app.key}").read())
        assert [x["id"] for x in st["steps"]] == [s[0] for s in D.STEPS]
        req = urllib.request.Request(f"{base}/api/run/nope?k={app.key}", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req)
        assert e.value.code == 404
        form = urllib.request.Request(f"{base}/api/run/weekly?k={app.key}", data=b"x=1", method="POST",
                                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        with pytest.raises(urllib.error.HTTPError) as e:  # cross-site form posts are refused
            urllib.request.urlopen(form)
        assert e.value.code == 403
    finally:
        srv.shutdown()


def test_credentials_saved_to_dhan_env_and_masked(home):
    tok = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzUxMiJ9.abc123WXYZ"
    st = D.save_credentials("1000000001", tok)
    env = (home / ".nse-trading" / "dhan.env").read_text()
    assert "DHAN_CLIENT_ID=1000000001" in env and f"DHAN_ACCESS_TOKEN={tok}" in env
    assert st["configured"] and st["client_id"] == "1000000001" and st["token_hint"] == "…WXYZ"
    assert tok not in json.dumps(D.App().state())  # the token never goes back to the page
    from nse_core.dhan_client import credentials
    assert credentials() == ("1000000001", tok)
    D.save_credentials("", "")  # blank keeps both
    assert D.credential_status()["client_id"] == "1000000001"


@pytest.mark.parametrize("cid,tok", [("abc", "x" * 30), ("123", "short"), ("123", "has space " * 5)])
def test_credentials_validation(cid, tok):
    with pytest.raises(ValueError):
        D.save_credentials(cid, tok)


def test_stale_token_flag(home):
    D.save_credentials("1000000001", "t" * 40)
    p = home / ".nse-trading" / "dhan.env"
    p.write_text(p.read_text().replace("DHAN_TOKEN_SAVED_AT=" + D.read_env_file()["DHAN_TOKEN_SAVED_AT"],
                                       "DHAN_TOKEN_SAVED_AT=2026-01-01T09:00:00+05:30"))
    assert D.credential_status()["token_maybe_expired"] is True


def test_connection_reports_missing_credentials():
    r = D.test_connection()
    assert r["ok"] is False and "credentials missing" in r["message"]


def test_auto_login_option(monkeypatch):
    from nse_mcp import dhan_auth as A
    monkeypatch.setattr(A, "login", lambda *a, **k: {"expires": "2026-12-21T17:30", "client_id": "1000000001"})
    st = D.save_auto_login("1000000001", "123456", "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")
    assert st["mode"] == "totp" and st["login"]["ok"] and "2026-12-21 17:30" in st["login"]["message"]
    page_state = json.dumps(D.App().state())
    assert "123456" not in page_state and "GEZDGNBV" not in page_state
    st = D.forget_auto_login()
    assert st["mode"] == "token"


def test_auto_login_bad_pin_rejected():
    with pytest.raises(ValueError):
        D.save_auto_login("1000000001", "12", "GEZDGNBVGY3TQOJQ")


def _at(h, m, day=21):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def test_autopilot_schedule(monkeypatch):
    app = D.App()
    assert app.autopilot_due(_at(9, 0)) == []  # off by default
    app.save_settings({"autopilot": True, "check_minutes": 5})
    assert app.autopilot_due(_at(9, 0)) == ["pre-open"]
    assert app.autopilot_due(_at(10, 0)) == ["open", "in-trade"]
    assert app.autopilot_due(_at(13, 0)) == ["in-trade"]
    assert app.autopilot_due(_at(16, 0)) == ["close"]
    assert app.autopilot_due(_at(10, 0, day=20)) == []  # Sunday


def test_autopilot_respects_interval_and_ticket(monkeypatch):
    app = D.App()
    app.save_settings({"autopilot": True, "check_minutes": 5})
    monkeypatch.setattr(D, "now_ist", lambda: _at(10, 0))
    import nse_mcp.runner as R
    monkeypatch.setattr(R, "now_ist", lambda: _at(10, 0))
    save_report("check_trade", {"generated_at": _at(9, 58).isoformat(), "summary": {}}, _at(9, 58))
    save_report("scan_and_plan", {"generated_at": _at(9, 58).isoformat(), "summary": {"result": "PASS"}}, _at(9, 58))
    assert app.autopilot_due(_at(10, 0)) == []
    assert app.autopilot_due(_at(10, 4)) == ["in-trade"]


def test_scan_card_says_what_it_trades():
    from nse_mcp.workflows import orb_instrument
    assert orb_instrument("NIFTY,BANKNIFTY") == "index futures (front month)"
    assert orb_instrument("RELIANCE,SBIN") == "stocks, cash intraday"
    assert orb_instrument("RELIANCE", ["--stock-futures"]) == "stock futures (front month)"


def test_paper_mode_setting_and_state():
    app = D.App()
    assert app.settings()["paper"] is False
    assert app.save_settings({"paper": True})["paper"] is True
    s = app.state()
    assert s["paper"]["open"] == [] and s["paper"]["today"]["trades"] == 0
    assert app.paper("take", {})["ok"] is False  # no plan yet
    with pytest.raises(KeyError):
        app.paper("buy", {})


def test_log_without_plan_is_a_note_not_a_failure():
    save_report("log_trade", {"ok": False, "error": "FileNotFoundError: no plan"})
    app = D.App()
    app._run("log", {})
    st = next(x for x in app.state()["steps"] if x["id"] == "log")
    assert st["status"] in ("when needed", "rest") and st["error"] is None
    assert "nothing to log" in st["brief"]["note"]


def test_expected_oi_gap_is_not_a_failed_part():
    rep = {"steps": {"oi": {"ok": False, "error": "need at least 2 bars", "expected": True},
                     "exit": {"ok": False, "error": "boom"}}}
    assert D._failed_parts(rep) == ["exit: boom"]


def test_unlogged_from_check_and_log_with_stop(monkeypatch):
    save_report("check_trade", {"generated_at": "x", "summary": {"unlogged": [
        {"security_id": "64101", "contract": "NIFTY-Dec2026-25950-CE", "side": "short", "qty": 65, "entry": 139.9}]}})
    app = D.App()
    assert app.unlogged()[0]["security_id"] == "64101"
    assert app.log_dhan({"security_id": "64101"})["error"] == "enter a stop"
    calls = []

    def fake(script, args, **kw):
        calls.append((kw["name"], [str(a) for a in args]))
        if kw["name"] == "portfolio":
            return {"ok": True, "result": {"exit_positions": [
                {"id": "dhan-64101", "security_id": "64101", "contract": "NIFTY-Dec2026-25950-CE",
                 "instrument": "option", "side": "short", "qty": 65, "entry": 139.9}]}}
        return {"ok": True, "result": {"id": "t1"}}
    app.wf.run_script = fake
    monkeypatch.setattr(app, "start", lambda sid, p: {"started": True})
    assert "above the entry" in app.log_dhan({"security_id": "64101", "stop": 120})["error"]
    r = app.log_dhan({"security_id": "64101", "stop": 175, "target": 60})
    assert r["ok"] and r["stop"] == 175
    j = calls[-1][1]
    assert calls[-1][0] == "trade_journal" and j[:3] == ["add", "--underlying", "NIFTY"]
    assert "--tags" in j and "sid:64101" in j and j[-2:] == ["--target", "60.0"]


def test_alert_once_per_new_action_and_only_in_market_hours():
    app = D.App()
    acts = [{"contract": "NIFTY 25950 CE", "action": "SET STOP", "reason": "no stop"}]
    app._alerts(acts, datetime(2026, 12, 20, 11, 0, tzinfo=IST))  # Sunday: logged, no sound
    assert app.alert_seq == 0 and app.activity[-1]["kind"] == "note"
    app.alerted.clear()
    app._alerts(acts, MON)
    assert app.alert_seq == app.activity[-1]["id"] and app.activity[-1]["alert"]
    first = app.alert_seq
    app._alerts(acts, MON)  # same action again: no new alert
    assert app.alert_seq == first
    app._alerts([{"contract": "NIFTY 25950 CE", "action": "EXIT", "reason": "stop hit"}], MON)
    assert app.alert_seq > first and "EXIT" in app.activity[-1]["text"]


def test_activity_logs_runs_and_results(home):
    app = D.App()
    app._after("open", {"summary": {"result": "PASS", "symbol": "NIFTY", "paper_trade": {
        "ok": True, "side": "long", "qty": 75, "contract": "NIFTY FUT", "entry": 26100, "fill": "live price", "stop": 26000}}}, MON)
    kinds = [e["kind"] for e in app.activity]
    assert kinds == ["done", "paper"] and "Paper trade taken" in app.activity[-1]["text"]
    s = app.state()
    assert s["activity"][0]["kind"] == "paper" and s["settings"]["sound"] is True
    assert (home / "activity").exists()


def test_open_option_checks_every_minute(monkeypatch):
    from datetime import timedelta
    from nse_mcp import paper as PT
    app = D.App()
    app.save_settings({"autopilot": True, "check_minutes": 5, "trade_as": "option_buy", "option_check_minutes": 1})
    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    save_report("check_trade", {"generated_at": t0.isoformat(), "summary": {"actions": []}}, t0)
    monkeypatch.setattr(D, "latest_report", lambda tool, since: (None, {"generated_at": t0.isoformat(),
                                                                         "summary": {"actions": []}}) if tool == "check_trade" else None)
    later = t0 + timedelta(minutes=2)
    assert "in-trade" not in app.autopilot_due(later)
    PT._write(PT.positions_file(), [{"id": "paper-1", "instrument": "option", "contract": "NIFTY 29DEC26 26000 CE"}])
    assert app.option_open() and "in-trade" in app.autopilot_due(later)
    s = app.save_settings({"trade_as": "bogus", "margin_per_lot": "", "spread_wing": "3"})
    assert s["trade_as"] == "option_buy" and s["margin_per_lot"] is None and s["spread_wing"] == 3


def test_dashboard_skips_a_port_another_program_holds():
    import socket
    other = socket.socket()
    other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    other.bind(("127.0.0.1", 0))
    other.listen()
    taken = other.getsockname()[1]
    try:
        srv = D.bind(D.App(), taken, tries=5)
        assert srv.server_address[1] != taken
        srv.server_close()
    finally:
        other.close()
