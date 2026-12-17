"""Run only Hermes' chat API: no gateway, so no task dispatcher, cron or messaging.

Run with the Hermes virtualenv's Python and HERMES_HOME set to the demo's own folder.
"""
import asyncio
import logging
import os
import sys
from pathlib import Path

# Only the app's own Hermes folder (<data folder>/hermes, next to the app's key), never the user's ~/.hermes.
HOME = Path(os.environ.get("HERMES_HOME") or "/nonexistent").resolve()
_USER = (Path.home() / ".hermes").resolve()
if HOME.name != "hermes" or HOME == _USER or _USER in HOME.parents or not (HOME.parent / "key").is_file():
    sys.exit("HERMES_HOME must be the demo's own folder")

from gateway.config import PlatformConfig  # noqa: E402
from gateway.platforms.api_server import APIServerAdapter  # noqa: E402
from gateway.run import _load_gateway_config  # noqa: E402
from hermes_cli.tools_config import _get_platform_tools  # noqa: E402
from model_tools import get_tool_definitions  # noqa: E402
from tools.mcp_tool import discover_mcp_tools  # noqa: E402

ALLOWED = {"get_today", "list_decisions", "weekly_review", "list_followups", "portfolio_check", "lab_preview",
           "get_market_snapshot", "get_market_news", "get_market_notes",
           "get_market_environment", "get_economic_calendar", "search_news", "get_price_history", "get_company",
           "get_quote", "schedule_task", "list_tasks", "cancel_task", "make_chart", "make_explainer", "draft_record", "read_link",
           "find_skills", "read_skill", "run_skill", "skill_result", "save_report", "read_reviews", "read_library", "search_library"}


def check_tools():
    """Fail closed: the web-facing agent must hold exactly the read-only desk tools."""
    sets = sorted(_get_platform_tools(_load_gateway_config(), "api_server"))
    names = {d["function"]["name"] for d in get_tool_definitions(enabled_toolsets=sets, quiet_mode=True)}
    expected = {f"mcp_desk_{n}" for n in ALLOWED}
    normal = {n.replace("__", "_") for n in names}
    if normal != expected:
        sys.exit(f"unexpected tools: extra={sorted(normal - expected)} missing={sorted(expected - normal)}")
    logging.info("tools: %s", sorted(names))


async def main():
    await asyncio.get_running_loop().run_in_executor(None, discover_mcp_tools)
    check_tools()
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    if not await adapter.connect():
        sys.exit("API server did not start")
    try:
        await asyncio.Event().wait()
    finally:
        await adapter.disconnect()


logging.basicConfig(level=logging.INFO)
asyncio.run(main())
