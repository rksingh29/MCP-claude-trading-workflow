# MCP-claude-trading-workflow (`nse-mcp`)

An MCP server for [claude-trading-skills-nse](https://github.com/rksingh29/claude-trading-skills-nse): every NSE skill becomes a tool, and the daily trading routine becomes a handful of workflow tools and prompts. It runs in Claude Desktop, Claude Code or any MCP client.

**Read-only by construction.** The skills' Dhan client calls only an allowlist of data and portfolio endpoints. It refuses orders, exit-all and position convert before any request leaves your machine. You place every order yourself in Dhan.

The skills are installed as a dependency from their own repo, not copied here.

## Install
Needs [uv](https://docs.astral.sh/uv/).
```bash
uvx --from git+https://github.com/rksingh29/MCP-claude-trading-workflow nse-mcp --list-tools
```

**Claude Desktop** (`claude_desktop_config.json`):
```json
{
  "mcpServers": {
    "nse": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/rksingh29/MCP-claude-trading-workflow", "nse-mcp"],
      "env": {
        "DHAN_CLIENT_ID": "your-client-id",
        "DHAN_ACCESS_TOKEN": "today's-access-token"
      }
    }
  }
}
```

**Claude Code:**
```bash
claude mcp add nse -e DHAN_CLIENT_ID=... -e DHAN_ACCESS_TOKEN=... -- uvx --from git+https://github.com/rksingh29/MCP-claude-trading-workflow nse-mcp
```

Dhan access tokens expire daily, so update the token and restart the client each day.

Optional environment variables:
- `NSE_TRADING_HOME`: where the journal, plans and reports live. Default `~/.nse-trading`.
- `NSE_MCP_PORT`: the dashboard port. Default 8765. You can also start it with `nse-mcp.exe --dashboard --port 8790`. If the port is in use, the dashboard takes the next free one and prints which one it used.
- `NSE_MCP_TIMEOUT`: seconds allowed per script. Default 600.
- `NSE_SKILLS_DIR`: use a local checkout of the skills instead of the installed copy.

## Windows executable (no Python needed)
Download `nse-mcp-windows-x64.zip` from the [latest release](https://github.com/rksingh29/MCP-claude-trading-workflow/releases/latest) and unzip it, for example to `C:\Tools\nse-mcp`. Then point Claude Desktop (`%APPDATA%\Claude\claude_desktop_config.json`) at the exe:
```json
{
  "mcpServers": {
    "nse": {
      "command": "C:\\Tools\\nse-mcp\\nse-mcp.exe",
      "env": {
        "DHAN_CLIENT_ID": "your-client-id",
        "DHAN_ACCESS_TOKEN": "today's-access-token"
      }
    }
  }
}
```
**See the workflow:** double-click `nse-mcp.exe` (or run `nse-mcp.exe --dashboard`). It opens a local page in your browser that shows today's steps in order: Before the open, Scan and plan, Log the trade, In the trade, After the close, and the weekly and monthly reviews. Each step shows:
- its time window in IST and its status (Now, Done, Missed, Later)
- the key results of its last run (decision, size factor, ticket, exit actions) and a Run button

It also shows your settings, today's P&L, the latest ticket and your open journal trades. The page is served on 127.0.0.1 only, behind a one-time key in the link. Keep the black window open while you use it.

**Dhan login: pick one of two options** in the dashboard's **Dhan connection** box.
1. **Access token (paste daily).** Enter your client ID and the access token you generate on web.dhan.co. Tokens expire daily, and the dashboard reminds you when the saved token is from an earlier day.
2. **Automatic login (PIN + TOTP).** Turn on TOTP for your Dhan account first, in the DhanHQ APIs section of web.dhan.co. Then enter your client ID, 6-digit PIN and TOTP secret once.
   - nse-mcp computes the TOTP code itself and calls Dhan's `generateAccessToken` to get a token valid for 24 hours.
   - It gets a new token whenever the current one is missing, about to expire, or rejected.
   - The PIN and secret are stored in `%USERPROFILE%\.nse-trading\dhan_login.bin`, encrypted with Windows DPAPI for your Windows user. **Forget PIN and TOTP** deletes them.
   - Together they are a full login to your Dhan account, so keep the PC locked.
   - Dhan keeps one live token per client, so logging in here cancels a token you made by hand, and the other way round.
   - Logins are throttled to one every 2 minutes.

   In Claude Desktop you can instead set `DHAN_CLIENT_ID`, `DHAN_PIN` and `DHAN_TOTP_SECRET` in the `env` block.

The token is saved in `%USERPROFILE%\.nse-trading\dhan.env`, and the page only ever shows its last 4 characters. **Test connection** checks it with one read-only call. Claude Desktop reads the same file, so you can leave the `env` block out of its config. If you do set `env` there, it takes priority over the file. Steps you run from Claude Desktop also show up on the dashboard, because both read the same saved reports.

Keep the whole folder together: the exe runs the skill scripts from its `_internal` folder. Windows SmartScreen may warn on first run because the exe isn't code-signed. Choose More info, then Run anyway.

### Upgrading
- **Check from Claude:** ask "is there an nse-mcp update?" This uses the `check_for_update` tool.
- **Install from Claude:** say "upgrade nse-mcp". The `upgrade_server` tool asks for your go-ahead first.
- **Install from a terminal:**
  ```bash
  C:\Tools\nse-mcp\nse-mcp.exe --check-update
  C:\Tools\nse-mcp\nse-mcp.exe --upgrade
  ```

The upgrade downloads the latest release, unpacks it next to the current folder, and swaps it in once nse-mcp stops. Close and reopen Claude Desktop to finish. The old version is kept as `nse-mcp.previous`; to roll back, rename it back to `nse-mcp`.

For uvx installs, run `uvx --refresh --from git+https://github.com/rksingh29/MCP-claude-trading-workflow nse-mcp --version` and restart the client.

### Building it
GitHub Actions (`.github/workflows/windows-exe.yml`) runs on every pull request and every `v*` tag. Each run tests the code, builds the exe with PyInstaller (`packaging/build_exe.py`), and smoke-tests it over a real MCP session. A tag also publishes the zip as a release, which is where upgrades come from.

To release:
1. Bump `__version__` in `src/nse_mcp/__init__.py`.
2. Tag the commit, for example `git tag v0.3.0`.
3. Push the tag.

Local build: `pip install -e . pyinstaller && python packaging/build_exe.py`.

## Tools
- **One tool per skill script**, such as `position_sizer`, `orb_scanner`, `portfolio`, `exit_manager` and `options_strategy_advisor_strategy`. Each takes `args`, the script's command-line flags, and returns its JSON. Relative paths resolve in `~/.nse-trading`.
- **Every result** carries:
  - `generated_at` in IST
  - `data_delay`: `real-time` while NSE is open, `stalled` outside market hours, `n/a` for offline tools
  - `market`: open, pre_open, closed, holiday or weekend
- **Saved reports**: pass `save_report: true` to keep a copy as `~/.nse-trading/reports/YYYY-MM-DD_HHmm_<tool>.json`.

## The daily routine
These are also available as prompts: `/pre-open`, `/open`, `/in-trade`, `/close` and `/weekly`.

| When (IST) | Tool | What it chains |
|---|---|---|
| 08:45-09:10 | `morning_routine(capital)` | Economic calendar (half size on expiry, RBI and CPI days) → circuit breaker (stops on HALT) → trend, FTD, VIX and sectors → exposure coach → CPR and pivots for Nifty and Bank Nifty. Saves one size factor for the day |
| 09:30-11:30 | `scan_and_plan()` | ORB scan → plan.json for a triggered setup → time machine (skips UNFAVOURABLE) → position sizer with the morning size factor → circuit breaker on the plan. Returns a ticket you place yourself in Dhan |
| After the fill | `log_trade()` | Journal entry from the plan |
| In the trade | `check_trade()` | Dhan positions → exit manager with live LTP (HOLD / TRAIL / TIGHTEN / EXIT, 15:15 square-off), plus intraday OI build-up |
| After 15:30 | `end_of_day()` | Reconcile the journal with Dhan → today's stats → tomorrow's circuit breaker → RS and VCP screens → breakout plans |
| Weekly / monthly | `weekly_review()`, `monthly_review()` | Weekly digest and sector rotation; journal backtest and stats by setup |

## Options
Scan and plan can trade the index signal as options. Pick **Trade the signal as** in the dashboard Settings, or pass `trade_as` to `scan_and_plan`. The ORB scan and the time machine still read the index; only the instrument changes.

| `trade_as` | Long signal | Short signal | Held |
|---|---|---|---|
| `futures` (default) | buy futures | sell futures | intraday |
| `option_buy` | buy CE | buy PE | intraday, square-off 15:15 |
| `option_sell` | sell PE | sell CE | intraday only, never overnight unhedged |
| `option_spread` | sell PE + buy a lower PE | sell CE + buy a higher CE | may be held overnight; closed on expiry day after 14:30 |

- **Expiry:** the nearest one, or the next if today is expiry day.
- **Strike:** ATM to buy and one strike out of the money to sell. Change it with **Strike**.
- **Stop and target:** the index levels are moved onto the premium with the chain's delta and gamma. A bought option's stop is never more than 40% of the premium. A spread stops at twice the credit and takes 60% of it.
- **Margin for short options:** this is estimated unless you enter Dhan's figure under **Short margin per lot**.
- **Check interval:** while an option is open, Autopilot checks it every minute (**Check an open option every**).

## Order flow before a ticket
After the time machine approves a setup, Scan and plan runs an order-flow check on the future (or stock) behind the signal. It reads Dhan data only.

- **Volume delta:** estimated from 1-minute bars, by where each bar closed in its range.
- **VWAP:** whether price is on the signal's side of VWAP.
- **OI build-up:** whether fresh positions are opening in the direction of the move.
- **Order book:** total buy vs sell quantity and the spread.

The verdict is CONFIRMS, NEUTRAL or AGAINST. With **Order-flow check** set to *On* (the default), an AGAINST verdict turns the signal into SKIP. Set it to *Show only* or *Off* to change that. The verdict and its reasons appear on the ticket and in the Activity log. Dhan's REST API has no tick data, so the delta is a bar-based estimate.

## Paper trading
Run the whole routine without real money. Nothing is ever sent to Dhan: only prices are read.

- **Dashboard**: tick **Paper mode**, and also **Autopilot** if you want the day to run by itself. Each PASS or REDUCE ticket from Scan and plan is filled on paper at the live price. A REDUCE ticket is cut to fit the day's risk budget, and a ticket whose price is already past the stop is not taken. Each In the trade check follows open paper trades with live prices and closes them on the stop, target or trailing stop, or at the 15:15 square-off. You can also take the current ticket or close a trade by hand.
- **MCP**: `scan_and_plan(paper=true)`, and `paper_trade(action)` with `take`, `check`, `close` (with `id`, and `price` if you want) or `status`.
- **Files**: paper trades live in `~/.nse-trading/paper/`. Open trades are in `positions.json` and closed trades in `journal.json`, which records gross P&L, estimated charges, net P&L and the R multiple. They are kept apart from your real journal, so the circuit breaker and your real stats are not affected.

## Develop
```bash
uv venv && uv pip install -e ".[test]"
pytest -q
uv run nse-mcp --list-tools
```

Layout:
- `src/nse_mcp/registry.py`: finds the skill scripts in the installed `claude-trading-skills-nse` package.
- `src/nse_mcp/runner.py`: runs one script in a subprocess and adds `generated_at`, `data_delay` and report saving.
- `src/nse_mcp/workflows.py`: the daily routine.
- `src/nse_mcp/server.py`: the MCP server, its tools and prompts.

The skills dependency is pinned in `pyproject.toml`.

Not investment advice.
