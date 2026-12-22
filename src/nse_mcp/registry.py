"""Find the skill scripts and describe each one as an MCP tool."""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

# Scripts that call Dhan (or other live market data) when run without offline inputs.
MARKET_DATA_SKILLS = {
    "nse-breakout-planner", "nse-canslim-screener", "nse-dividend-screener", "nse-earnings-reaction",
    "nse-edge-research", "nse-exit-manager", "nse-ftd-detector", "nse-intraday-oi-monitor",
    "nse-intraday-time-machine", "nse-market-breadth", "nse-momentum-burst", "nse-options-strategy-advisor",
    "nse-orb-scanner", "nse-order-flow", "nse-pair-trade-screener", "nse-portfolio", "nse-relative-strength",
    "nse-sector-rotation", "nse-technical-analyst", "nse-uptrend-analyzer", "nse-vcp-screener",
    "nse-vix-regime", "nse-volatility-target-sizer",
}
# Helper modules, not entry points.
NOT_TOOLS = {"tax_rules.py"}
# Scripts whose own output is JSON or text without a --json flag.
NO_JSON_FLAG = {"fetch_chain.py", "journal.py"}


def skills_dir() -> Path:
    """The skill folders shipped with claude-trading-skills-nse (or NSE_SKILLS_DIR for a local checkout)."""
    from nse_core.skills_path import skills_dir as _sd
    return _sd()


@dataclass(frozen=True)
class SkillTool:
    name: str            # MCP tool name, e.g. position_sizer or options_strategy_advisor_chain_stats
    skill: str           # nse-position-sizer
    script: Path
    description: str
    json_flag: bool
    uses_market_data: bool


def _frontmatter_description(skill_md: Path) -> str:
    text = skill_md.read_text(encoding="utf-8")
    m = re.search(r"^description:\s*(.+)$", text, re.M)
    return m.group(1).strip() if m else ""


def _docstring(script: Path) -> str:
    try:
        return ast.get_docstring(ast.parse(script.read_text(encoding="utf-8"))) or ""
    except SyntaxError:
        return ""


def discover(root: Path | None = None) -> list[SkillTool]:
    root = root or skills_dir()
    tools = []
    for md in sorted(root.glob("*/SKILL.md")):
        sk = md.parent
        scripts = sorted(p for p in (sk / "scripts").glob("*.py") if p.name not in NOT_TOOLS)
        base = sk.name.removeprefix("nse-").replace("-", "_")
        summary = _frontmatter_description(md)
        for s in scripts:
            name = base if len(scripts) == 1 else f"{base}_{s.stem}"
            usage = _docstring(s)
            desc = (f"{summary}\n\nRuns {sk.name}/scripts/{s.name} with `args` as its command-line arguments "
                    f"(relative paths resolve in ~/.nse-trading). Read-only: never places orders.\n\n"
                    f"Usage:\n{usage}")[:3500]
            tools.append(SkillTool(name=name, skill=sk.name, script=s, description=desc,
                                   json_flag=s.name not in NO_JSON_FLAG,
                                   uses_market_data=sk.name in MARKET_DATA_SKILLS))
    return tools


def by_skill(tools: list[SkillTool]) -> dict[str, SkillTool]:
    """skill name (or skill:stem) -> tool, for the workflow layer."""
    out = {}
    for t in tools:
        out.setdefault(t.skill, t)
        out[f"{t.skill}:{t.script.stem}"] = t
    return out
