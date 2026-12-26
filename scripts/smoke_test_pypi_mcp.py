"""Smoke-test the published PyPI MCP package in an isolated environment.

This script intentionally runs from the repository root without adding sdk/python
to sys.path, so imports must resolve to the installed PyPI distribution.
"""
from __future__ import annotations

import asyncio
import os
import shutil
from importlib.metadata import distribution

os.environ.setdefault("SYNAPSE_API_KEY", "mcp-package-smoke-test")

from mcp import Client, StdioServerParameters  # noqa: E402

BASE_EXPECTED_TOOLS = {
    "synapse_retrieve_memory",
    "synapse_create_memory",
    "synapse_list_memories",
    "synapse_list_agent_runs",
    "synapse_get_agent_run",
    "synapse_list_agent_run_events",
}


async def main() -> None:
    package = distribution("synapse-memory-engine")
    version = package.version
    expected_version = os.environ.get("SYNAPSE_MCP_EXPECTED_VERSION", "1.5.1")
    assert version == expected_version, (
        f"Expected package {expected_version}, got {version}"
    )
    # The published-package workflow intentionally tests the still-published
    # 1.5.2 release while the 1.5.3 candidate is under review. Keep the
    # expected tool contract version-aware so both release lines are checked.
    version_tuple = tuple(int(part) for part in version.split(".")[:3])
    expected_tools = set(BASE_EXPECTED_TOOLS)
    if version_tuple >= (1, 5, 3):
        expected_tools.add("synapse_erase_subject")

    scripts = {
        entry.name: entry.value
        for entry in package.entry_points
        if entry.group == "console_scripts"
    }
    expected_entry = "synapse_memory.integrations.mcp:main"
    assert scripts.get("synapse-memory-engine") == expected_entry
    assert scripts.get("synapse-mcp") == expected_entry

    child_env = {
        name: os.environ[name]
        for name in (
            "SYNAPSE_API_KEY",
            "SYNAPSE_BASE_URL",
            "SYNAPSE_TENANT_ID",
            "SYNAPSE_HTTP_TIMEOUT",
        )
        if name in os.environ
    }
    observed_tools: set[str] = set()
    for command_name in ("synapse-memory-engine", "synapse-mcp"):
        command = shutil.which(command_name)
        assert command, f"Installed console script not found on PATH: {command_name}"
        params = StdioServerParameters(command=command, args=[], env=child_env)
        async with Client(params) as client:
            listing = await client.list_tools()

        actual_tools = {tool.name for tool in listing.tools}
        assert actual_tools == expected_tools, (
            f"{command_name} MCP tool mismatch: missing={expected_tools - actual_tools}, "
            f"unexpected={actual_tools - expected_tools}"
        )
        for tool in listing.tools:
            assert tool.description, f"{tool.name} has no description"
            assert isinstance(tool.input_schema, dict), (
                f"{tool.name} has no structured input schema"
            )
        observed_tools.update(actual_tools)

    print(f"Installed synapse-memory-engine=={version} in isolated uv environment")
    print("Started both console-script aliases over real stdio subprocess transport")
    print(f"Verified {len(observed_tools)} MCP tools and their input schemas")


if __name__ == "__main__":
    asyncio.run(main())
