"""Budget the compact UTF-8 MCP tool catalog without starting a transport."""
import json
import os
import subprocess
import sys

import pytest

ASYNC_NAMES = {"local_backend_status", "wait_jobs"} | {
    f"{action}_{backend}"
    for action in ("submit", "poll", "cancel")
    for backend in ("codex", "gemini", "dsh", "claude")
}
FULL_NAMES = ASYNC_NAMES | {
    "delegate_to_local_agent", "delegate_batch", "list_local_agents",
    "delegate_to_codex", "delegate_to_gemini", "delegate_to_provider",
}
CATALOG_SCRIPT = """
import asyncio
import json
import server

async def main():
    tools = await server.mcp.list_tools()
    print(json.dumps({"tools": [tool.to_mcp_tool().model_dump(by_alias=True, exclude_none=True)
                      for tool in tools]}, ensure_ascii=False, separators=(',', ':')))

asyncio.run(main())
"""


@pytest.mark.parametrize(("profile", "names", "budget"), [
    (None, FULL_NAMES, 14000),
    ("async", ASYNC_NAMES, 8000),
])
def test_tool_catalog(profile, names, budget):
    env = os.environ.copy()
    env.pop("DELEGATE_TOOL_PROFILE", None)
    if profile:
        env["DELEGATE_TOOL_PROFILE"] = profile
    raw = subprocess.check_output([sys.executable, "-c", CATALOG_SCRIPT], env=env).rstrip(b"\n")
    assert {tool["name"] for tool in json.loads(raw)["tools"]} == names
    assert len(raw) <= budget, f"{profile or 'full'} catalog: {len(raw)} bytes"
