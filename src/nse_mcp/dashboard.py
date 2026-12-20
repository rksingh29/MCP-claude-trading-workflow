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
from datetime import datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from nse_core import journal as J
from nse_core.dhan_client import credentials
from nse_core.plan import home
from nse_core.timeutil import IST, now_ist

from . import __version__
from .registry import by_skill, discover
from .runner import market_status, run_script, save_report
from .workflows import Workflows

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
    if report:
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
        return {k: s.get(k) for k in ("result", "why", "symbol", "verdict", "risk_check", "ticket", "states")
                if s.get(k) not in (None, {}, "")}
    if tool == "check_trade":
        return {k: s.get(k) for k in ("actions", "day_pnl", "oi_read", "warnings") if s.get(k) not in (None, [])}
    if tool == "end_of_day":
        return {k: v for k, v in s.items() if v not in (None, [], "")}
    if tool == "log_trade":
        return rep.get("result") or {"error": rep.get("error")}
    if s:
        return s
    steps = rep.get("steps") or {}
    return {k: ("ok" if v.get("ok") else v.get("error")) for k, v in steps.items() if isinstance(v, dict)}


def env_file() -> Path:
    """The dhan.env the skills read (same rule as nse_core.dhan_client)."""
    return Path(os.environ.get("DHAN_ENV_FILE", str(Path.home() / ".nse-trading" / "dhan.env")))


def read_env_file() -> dict:
    p, out = env_file(), {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def save_credentials(client_id: str | None, token: str | None) -> dict:
    """Write DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN to dhan.env, keeping any other lines. Blank keeps the old value."""
    cur = read_env_file()
    cid = (client_id or "").strip() or cur.get("DHAN_CLIENT_ID", "")
    tok = (token or "").strip() or cur.get("DHAN_ACCESS_TOKEN", "")
    if not cid or not tok:
        raise ValueError("enter both the client ID and the access token")
    if not cid.isdigit():
        raise ValueError("the Dhan client ID is a number")
    if any(c.isspace() for c in tok) or len(tok) < 20:
        raise ValueError("that doesn't look like a Dhan access token")
    cur.update(DHAN_CLIENT_ID=cid, DHAN_ACCESS_TOKEN=tok,
               DHAN_TOKEN_SAVED_AT=now_ist().isoformat(timespec="seconds"))
    p = env_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "# Dhan API credentials for nse-mcp. Keep this file private.\n" + \
        "".join(f"{k}={v}\n" for k, v in cur.items())
    tmp = p.with_suffix(".tmp")
    tmp.write_text(body, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)
    return credential_status()


def credential_status() -> dict:
    """What the page may know: whether credentials exist, where, the ID, and the token's last 4 characters."""
    f = read_env_file()
    env_cid, env_tok = os.environ.get("DHAN_CLIENT_ID"), os.environ.get("DHAN_ACCESS_TOKEN")
    cid, tok = credentials()
    saved = f.get("DHAN_TOKEN_SAVED_AT")
    stale = bool(saved) and saved[:10] != now_ist().date().isoformat()
    return {"configured": bool(cid and tok), "client_id": cid, "token_hint": ("…" + tok[-4:]) if tok else None,
            "file": str(env_file()), "token_saved_at": saved, "token_maybe_expired": stale,
            "from_environment": bool(env_cid and env_tok)}


def test_connection() -> dict:
    """One read-only call (GET /fundlimit) to check the credentials."""
    from nse_core import portfolio as P
    from nse_core.dhan_client import DhanAuthError, DhanClient, DhanError
    try:
        funds = P.normalise_funds(DhanClient().get("/fundlimit"))
        return {"ok": True, "message": f"Connected. Available funds Rs {funds['available']:,.0f}."}
    except DhanAuthError as e:
        return {"ok": False, "message": str(e)}
    except DhanError as e:
        return {"ok": False, "message": str(e)}


def _failed_parts(rep: dict) -> list[str]:
    """Sub-steps of a workflow report that did not run cleanly (e.g. no Dhan data)."""
    out = []
    for k, v in (rep.get("steps") or {}).items():
        items = v.items() if isinstance(v, dict) and "ok" not in v else [(k, v)]
        for name, r in items:
            if isinstance(r, dict) and r.get("ok") is False:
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

    # ---- settings ----------------------------------------------------------
    def settings_path(self) -> Path:
        return home() / "dashboard.json"

    def settings(self) -> dict:
        p = self.settings_path()
        s = {"capital": None, "symbols": "NIFTY,BANKNIFTY", "risk_pct": 0.5, "underlying": "NIFTY",
             "universe": "nifty50"}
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
                          "error": self.errors.get(sid),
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
                "steps": steps, "open_trades": open_trades,
                "today": {"closed": len(closed_today),
                          "net_pnl_rs": round(sum(float(r["net_pnl"]) for r in closed_today), 2)}}

    # ---- running a step ------------------------------------------------------
    def start(self, sid: str, params: dict) -> dict:
        if sid not in STEP_BY_ID:
            raise KeyError(sid)
        with self.lock:
            if sid in self.running:
                return {"started": False, "why": "already running"}
            self.running[sid] = now_ist().isoformat(timespec="seconds")
            self.errors.pop(sid, None)
        threading.Thread(target=self._run, args=(sid, params), daemon=True).start()
        return {"started": True}

    def _run(self, sid: str, params: dict) -> None:
        s = {**self.settings(), **{k: v for k, v in params.items() if v not in (None, "")}}
        cap = float(s["capital"]) if s.get("capital") else None
        try:
            if sid == "pre-open":
                if not cap:
                    raise ValueError("set your trading capital first")
                self.wf.morning_routine(cap, symbols=s["symbols"], save=True)
            elif sid == "open":
                self.wf.scan_and_plan(cap, symbols=s["symbols"], risk_pct=float(s["risk_pct"]), save=True)
            elif sid == "log":
                res = self.wf.log_trade(True)
                save_report("log_trade", res)
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "journal add failed")
            elif sid == "in-trade":
                self.wf.check_trade(underlying=s["underlying"], save=True)
            elif sid == "close":
                self.wf.end_of_day(cap, universe=s["universe"], save=True)
            elif sid == "weekly":
                self.wf.weekly_review(cap, save=True)
            elif sid == "monthly":
                self.wf.monthly_review(cap, save=True)
        except Exception as e:  # shown on the card
            self.errors[sid] = f"{type(e).__name__}: {e}"
            traceback.print_exc()
        finally:
            with self.lock:
                self.running.pop(sid, None)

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
                if u.path == "/api/credentials/test":
                    return self._json(test_connection())
                if u.path.startswith("/api/run/"):
                    return self._json(app.start(u.path.rsplit("/", 1)[-1], body))
            except KeyError:
                return self._json({"error": "unknown step"}, 404)
            except Exception as e:
                return self._json({"error": str(e)}, 400)
            self._json({"error": "not found"}, 404)
    return H


def serve(port: int = 8765, open_browser: bool = True) -> None:
    app = App()
    srv = None
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), make_handler(app))
            break
        except OSError:
            continue
    if srv is None:
        raise SystemExit(f"no free port between {port} and {port + 19}")
    url = f"http://127.0.0.1:{srv.server_address[1]}/?k={app.key}"
    print(f"nse-mcp {__version__} workflow dashboard: {url}", flush=True)
    print("Leave this window open while you use the dashboard. Close it (or Ctrl+C) to stop.")
    print("Read-only: nothing here places, changes or cancels an order.", flush=True)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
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
input{width:100%;font:inherit;padding:5px 8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--ink)}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{text-align:left;padding:3px 4px;border-bottom:1px solid var(--line)}
pre{white-space:pre-wrap;font-size:12px;max-height:60vh;overflow:auto;background:var(--bg);padding:10px;border-radius:8px}
dialog{max-width:900px;width:92vw;border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--ink)}
.note{font-size:13px;color:var(--muted)}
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
  <section class="timeline" id="steps" aria-live="polite"></section>
  <aside>
    <div class="box" id="credbox">
      <h3>Dhan connection</h3>
      <div id="credstate" class="note"></div>
      <label for="cid">Client ID</label><input id="cid" inputmode="numeric" autocomplete="off">
      <label for="tok">Access token</label><input id="tok" type="password" autocomplete="off" placeholder="paste today's token">
      <p class="note">Generate a token on web.dhan.co → My Profile → Access DhanHQ APIs. Tokens expire daily. Saved only on this computer, in <span id="credfile"></span>.</p>
      <p><button id="credsave">Save</button> <button class="ghost" id="credtest">Test connection</button></p>
      <div id="credmsg" class="note"></div>
    </div>
    <div class="box">
      <h3>Settings</h3>
      <label for="capital">Trading capital (Rs)</label><input id="capital" inputmode="decimal">
      <label for="symbols">Index symbols</label><input id="symbols">
      <label for="risk_pct">Risk per trade (%)</label><input id="risk_pct" inputmode="decimal">
      <label for="underlying">Underlying for OI</label><input id="underlying">
      <label for="universe">Swing screen universe</label><input id="universe">
      <p><button id="save">Save</button> <span class="note" id="saved"></span></p>
    </div>
    <div class="box"><h3>Today</h3><div id="today"></div></div>
    <div class="box"><h3>Ticket (latest plan)</h3><div id="ticket" class="note">No plan yet.</div></div>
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
  $("creds").textContent=c.configured?(c.token_maybe_expired?"Dhan token saved on an earlier day: paste today's token":"Dhan set up for client "+c.client_id):"Dhan not set up: enter your client ID and token";
  $("creds").style.color=c.configured&&!c.token_maybe_expired?"":"var(--warn)";
  $("credfile").textContent=c.file;
  $("credstate").textContent=c.configured?`Client ${c.client_id}, token ${c.token_hint}`+(c.token_saved_at?` saved ${new Date(c.token_saved_at).toLocaleString("en-IN",{timeZone:"Asia/Kolkata",day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"})}`:"")+(c.from_environment?" (from environment variables, which win over this file)":""):"Not set up yet.";
  if(!$("cid").value&&c.client_id)$("cid").value=c.client_id;
  $("ver").textContent="nse-mcp "+s.version;
  if(!filled){for(const k of["capital","symbols","risk_pct","underlying","universe"])$(k).value=s.settings[k]??"";filled=true}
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
      ${st.failed_parts.length?`<div class="err">Did not run cleanly: ${st.failed_parts.map(esc).join("<br>")}</div>`:""}
      ${brief(st.brief)}</article>`}).join("");
  $("today").innerHTML=`<div>Closed trades: <b>${s.today.closed}</b> · Net P&L: <b>Rs ${Number(s.today.net_pnl_rs).toLocaleString("en-IN")}</b></div>`+
    (s.session.morning?`<div class="note">Morning: ${esc(s.session.morning.decision)} · size x${esc(s.session.morning.size_factor)}</div>`:"");
  $("ticket").innerHTML=s.ticket&&!s.ticket.error?brief(s.ticket):"No plan yet.";
  $("open").innerHTML=s.open_trades.length?"<table><tr><th>Contract</th><th>Side</th><th>Qty</th><th>Entry</th><th>Stop</th></tr>"+
    s.open_trades.map(t=>`<tr><td>${esc(t.contract)}</td><td>${esc(t.side)}</td><td>${esc(t.qty)}</td><td>${esc(t.entry)}</td><td>${esc(t.stop)}</td></tr>`).join("")+"</table>":"<span class='note'>None.</span>";
}
document.addEventListener("click",async e=>{
  const run=e.target.closest("[data-run]"),rep=e.target.closest("[data-rep]");
  if(run){run.disabled=true;const r=await api("/api/run/"+run.dataset.run,{});if(r.error)alert(r.error);refresh()}
  if(rep){const r=await api("/api/report/"+encodeURIComponent(rep.dataset.rep));$("dlgT").textContent=rep.dataset.t;$("dlgB").textContent=JSON.stringify(r,null,2);$("dlg").showModal()}
});
$("dlgX").onclick=()=>$("dlg").close();
$("save").onclick=async()=>{const b={};for(const k of["capital","symbols","risk_pct","underlying","universe"])b[k]=$(k).value;await api("/api/settings",b);$("saved").textContent="Saved";setTimeout(()=>$("saved").textContent="",1500)};
$("credsave").onclick=async()=>{
  const r=await api("/api/credentials",{client_id:$("cid").value,access_token:$("tok").value});
  $("credmsg").style.color=r.error?"var(--fail)":"";$("credmsg").textContent=r.error||"Saved.";
  if(!r.error){$("tok").value="";refresh()}
};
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
