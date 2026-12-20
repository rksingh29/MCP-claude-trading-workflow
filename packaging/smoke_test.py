"""Smoke-test a built nse-mcp executable over a real MCP stdio session.

  python packaging/smoke_test.py dist/nse-mcp/nse-mcp.exe
"""
import asyncio
import json
import os
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CALLS = [
    ("position_sizer", ["option-buy", "--underlying", "NIFTY", "--entry", "120", "--stop", "85", "--capital", "500000"]),
    ("economic_calendar", []),
    ("drawdown_circuit_breaker", ["--capital", "500000"]),
    ("options_strategy_advisor_strategy", ["--help"]),
    ("fno_tax_helper", ["--help"]),
    ("trade_journal", ["stats"]),
]


async def main(exe: str) -> int:
    home = tempfile.mkdtemp()
    p = StdioServerParameters(command=exe, args=[], env={**os.environ, "NSE_TRADING_HOME": home,
                                                          "NSE_JOURNAL": os.path.join(home, "journal.csv")})
    failed = 0
    async with stdio_client(p) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = {t.name for t in (await s.list_tools()).tools}
            print(len(tools), "tools")
            for need in ("morning_routine", "check_for_update", "upgrade_server", "portfolio"):
                if need not in tools:
                    print("MISSING", need); failed += 1
            for name, args in CALLS:
                res = json.loads((await s.call_tool(name, {"args": args})).content[0].text)
                print(name, "ok" if res["ok"] else "FAILED " + str(res.get("error")))
                failed += not res["ok"]
    return failed


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1])))
