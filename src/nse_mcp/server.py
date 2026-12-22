"""nse-mcp: the NSE trading skills as an MCP server (stdio). Read-only: it never places orders.

Run:  uvx --from git+https://github.com/rksingh29/claude-trading-skills-nse nse-mcp
Env:  DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN (from the MCP client's env block),
      optional NSE_TRADING_HOME (default ~/.nse-trading), NSE_MCP_TIMEOUT (seconds, default 600).
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Any

try:  # mcp >= 2 renamed FastMCP to MCPServer
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # pragma: no cover - mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from . import __version__

from .registry import SkillTool, by_skill, discover
from .runner import market_status, run_script
from .workflows import Workflows

INSTRUCTIONS = """NSE (India) F&O and equity trading skills on Dhan data. Analysis, sizing and record-keeping only:
no tool places, modifies or cancels an order; the user trades in Dhan themselves.

Daily routine (IST):
- 08:45-09:10 morning_routine(capital): calendar, circuit breaker, regime/exposure, CPR and pivots. HALT means no trading.
- 09:30-11:30 scan_and_plan(): ORB scan -> plan -> time machine (skip unfavourable) -> size -> risk check.
  The user places the order in Dhan, then log_trade().
- In the trade: check_trade() every few minutes (HOLD/TRAIL/TIGHTEN/EXIT, square-off 15:15) with OI build-up.
- After 15:30: end_of_day(). Weekly: weekly_review(). Monthly: monthly_review(), edge_research, fno_tax_helper.
Every skill is also its own tool taking `args` (its command-line flags). Every result carries generated_at (IST)
and data_delay (real-time / stalled / n/a); say so when data is stalled."""


def _skill_fn(t: SkillTool):
    def fn(args: list[str] | None = None, save_report: bool = False) -> dict:
        return run_script(t.script, args or [], json_flag=t.json_flag, uses_market_data=t.uses_market_data,
                          name=t.name, save=save_report)
    fn.__name__ = t.name
    fn.__doc__ = t.description
    return fn


def build_server(tools: list[SkillTool] | None = None) -> Any:
    tools = tools if tools is not None else discover()
    srv = _Server("nse-mcp", instructions=INSTRUCTIONS)
    for t in tools:
        srv.add_tool(_skill_fn(t), name=t.name, description=t.description)
    wf = Workflows(by_skill(tools))

    @srv.tool(description="Before the open (08:45-09:10 IST): economic calendar (half size on expiry/RBI/CPI days), "
                          "drawdown circuit breaker (ALLOW/REDUCE/HALT), market regime and exposure, and CPR/pivots "
                          "for `symbols`. Returns one size_factor for the day and saves it for scan_and_plan.")
    def morning_routine(capital: float, symbols: str = "NIFTY,BANKNIFTY", style: str = "intraday",
                        include_breadth: bool = False, breadth_universe: str = "nifty50",
                        flows_args: list[str] | None = None, save_report: bool = True) -> dict:
        return wf.morning_routine(capital, symbols, style, include_breadth, breadth_universe, flows_args, save_report)

    @srv.tool(description="Open to 11:30 IST: ORB scan on `symbols`; for a TRIGGERED setup (or `pick`) save plan.json, "
                          "run the intraday time machine (skips UNFAVOURABLE / NO TRADE, and COIN FLIP unless "
                          "allow_coin_flip), size it with the morning size factor and re-check the circuit breaker. "
                          "Returns a ticket for the user to place in Dhan. Never places an order. With paper=true a PASS/REDUCE "
                          "ticket is also taken as a simulated paper trade. trade_as: futures (default), "
                          "option_buy (CE on a long signal, PE on a short), option_sell (naked, intraday only) or "
                          "option_spread (credit spread with a bought wing, may be held overnight); option_strike "
                          "atm/itm1/itm2/otm1; margin_per_lot from Dhan for shorts (estimated if left out). Before the "
                          "ticket an order-flow check (depth imbalance, volume delta, VWAP, OI) runs: order_flow=gate "
                          "skips a signal the flow is AGAINST, warn only reports it, off skips the check.")
    def scan_and_plan(capital: float | None = None, symbols: str = "NIFTY,BANKNIFTY", risk_pct: float = 0.5,
                      pick: str | None = None, side: str | None = None, orb_args: list[str] | None = None,
                      allow_coin_flip: bool = False, save_report: bool = True, paper: bool = False,
                      trade_as: str = "futures", option_strike: str | None = None, spread_wing: int = 2,
                      margin_per_lot: float | None = None, order_flow: str = "gate") -> dict:
        return wf.scan_and_plan(capital, symbols, risk_pct, pick, side, orb_args, allow_coin_flip, save_report, paper,
                                trade_as, option_strike, spread_wing, margin_per_lot, order_flow)

    @srv.tool(description="After the user has placed the order in Dhan: log it in the trade journal from the latest "
                          "plan.json, or pass journal `add` flags in args (e.g. --underlying NIFTY --entry 120 --stop 85 "
                          "--qty 65 --tags sid:<security_id>).")
    def log_trade(from_plan: bool = True, args: list[str] | None = None) -> dict:
        return wf.log_trade(from_plan, args)

    @srv.tool(description="In the trade: read open positions from Dhan (read-only), run the exit manager on them with "
                          "live LTP (HOLD/TRAIL/TIGHTEN/EXIT, square-off 15:15), and show intraday OI build-up for "
                          "`underlying`. Falls back to the latest plan.json if Dhan shows no open positions.")
    def check_trade(underlying: str = "NIFTY", use_dhan_positions: bool = True, plan_ltp: float | None = None,
                    save_report: bool = False) -> dict:
        return wf.check_trade(underlying, use_dhan_positions, plan_ltp, save_report)

    @srv.tool(description="Paper trading (simulated, never sends an order). action: 'take' the latest plan as a paper "
                          "trade filled at the live price; 'check' open paper trades with live prices and close those "
                          "the exit manager says EXIT (stop, target, trail, 15:15 square-off); 'close' paper trade `id` "
                          "at `price` or the live price; 'status' for open paper trades and paper P&L.")
    def paper_trade(action: str = "status", id: str | None = None, price: float | None = None) -> dict:
        if action == "take":
            return wf.paper_take(price)
        if action == "check":
            return wf.paper_check(save=True)
        if action == "close":
            if not id:
                return {"ok": False, "error": "give the paper trade id (see action=status)"}
            return wf.paper_close(id, price)
        if action == "status":
            return wf.paper_status()
        return {"ok": False, "error": "action must be take, check, close or status"}

    @srv.tool(description="After the close: reconcile the journal with Dhan (closes trades already flat at the broker), "
                          "today's stats, tomorrow's circuit-breaker decision, relative strength and VCP on `universe`, "
                          "and breakout plans for tomorrow.")
    def end_of_day(capital: float | None = None, universe: str = "nifty50", reconcile: bool = True,
                   swing: bool = True, breakout_symbols: str | None = None, save_report: bool = True) -> dict:
        return wf.end_of_day(capital, universe, reconcile, swing, breakout_symbols, save_report)

    @srv.tool(description="Weekly: process review from the journal (nse-weekly-digest) and sector rotation.")
    def weekly_review(capital: float | None = None, save_report: bool = True) -> dict:
        return wf.weekly_review(capital, save_report)

    @srv.tool(description="Monthly: re-cost journal trades with Indian charges and slippage (nse-backtest-expert) and "
                          "journal stats by setup.")
    def monthly_review(capital: float | None = None, save_report: bool = True) -> dict:
        return wf.monthly_review(capital, save_report)

    @srv.tool(description="NSE market status now (open / pre_open / closed / holiday / weekend) and the IST time.")
    def market_clock() -> dict:
        from nse_core.timeutil import now_ist
        return {"now_ist": now_ist().isoformat(timespec="seconds"), "market": market_status()}

    @srv.tool(description="Check whether a newer nse-mcp release exists on GitHub (current vs latest version and "
                          "release notes). Changes nothing.")
    def check_for_update() -> dict:
        from .upgrade import check
        return check()

    @srv.tool(description="Download and install the latest nse-mcp release for this computer. Only with the user's "
                          "explicit go-ahead (pass confirm=true). The standalone .exe swaps in the new version once "
                          "it stops; the user then restarts Claude Desktop. A uvx install gets the command to run.")
    def upgrade_server(confirm: bool = False) -> dict:
        from .upgrade import check, upgrade
        if not confirm:
            return {**check(), "result": "not upgraded: call again with confirm=true once the user agrees"}
        return upgrade()

    # ---- prompts: the routine as slash commands -------------------------------
    @srv.prompt(name="pre-open", description="Before the open: run the morning routine and summarise the day's stance.")
    def pre_open(capital: str) -> str:
        return (f"Run morning_routine with capital {capital}. Lead with ALLOW/REDUCE/HALT and the size factor, then "
                "today's events, exposure range and bias, then a short CPR/pivot table for each index. If data_delay "
                "is 'stalled', say the levels are from the last close. If HALT, say plainly: no trading today.")

    @srv.prompt(name="open", description="Open to 11:30: scan for ORB setups and build a sized, risk-checked ticket.")
    def open_session(symbols: str = "NIFTY,BANKNIFTY") -> str:
        return (f"Run scan_and_plan for {symbols}. If the result is WAIT, list each symbol's state and when to look "
                "again. If SKIP, give the time machine's reason. If PASS or REDUCE, show the ticket (contract, side, "
                "entry, stop, target, lots, rupee risk) and remind me to place it myself in Dhan and then log it.")

    @srv.prompt(name="in-trade", description="In the trade: hold, trail or exit, with OI context.")
    def in_trade(underlying: str = "NIFTY") -> str:
        return (f"Run check_trade for {underlying}. One line per position: action, reason, new stop if trailing. "
                "Then one line on whether OI backs the move. Warn if it is within 15 minutes of the 15:15 square-off.")

    @srv.prompt(name="close", description="After the close: reconcile, review and prepare tomorrow's swing ideas.")
    def close_session(capital: str = "") -> str:
        extra = f" with capital {capital}" if capital else ""
        return (f"Run end_of_day{extra}. Say whether the journal matches Dhan (list anything unlogged with its add "
                "command), today's net P&L, tomorrow's circuit-breaker decision, and the top swing candidates with "
                "their breakout plans.")

    @srv.prompt(name="weekly", description="Weekly process review and sector rotation.")
    def weekly() -> str:
        return "Run weekly_review. Lead with process issues (no stop, oversizing, overtrading, revenge trades), then P&L, then leading and lagging sectors."

    return srv


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--run-script"]:  # frozen build: this process is one skill script, not the server
        from .runner import run_script_inline
        return run_script_inline(argv[1], argv[2:])
    ap = argparse.ArgumentParser(prog="nse-mcp", description="NSE trading skills as an MCP server (read-only).")
    ap.add_argument("--transport", default="stdio", choices=["stdio", "sse", "streamable-http"])
    ap.add_argument("--list-tools", action="store_true", help="print the tool names and exit")
    ap.add_argument("--version", action="version", version=f"nse-mcp {__version__}")
    ap.add_argument("--check-update", action="store_true", help="compare this version with the latest GitHub release")
    ap.add_argument("--upgrade", action="store_true", help="download and install the latest release")
    ap.add_argument("--dashboard", action="store_true", help="open the workflow dashboard in your browser")
    ap.add_argument("--port", type=int, default=int(os.environ.get("NSE_MCP_PORT") or 8765),
                    help="dashboard port (default 8765, or NSE_MCP_PORT); a port in use is skipped")
    ap.add_argument("--no-browser", action="store_true", help="with --dashboard: don't open a browser")
    a = ap.parse_args(argv)
    # Started by hand (double-click or a terminal, no arguments): show the dashboard, not a silent MCP server.
    interactive = not argv and sys.stdin is not None and sys.stdin.isatty()
    if a.dashboard or interactive:
        from .dashboard import serve
        return serve(a.port, open_browser=not a.no_browser)
    if a.check_update or a.upgrade:
        from .upgrade import main_cli
        return main_cli("upgrade" if a.upgrade else "check")
    if a.list_tools:
        for t in discover():
            print(f"{t.name:45s} {t.skill}")
        return
    build_server().run(transport=a.transport)


if __name__ == "__main__":
    sys.exit(main())
