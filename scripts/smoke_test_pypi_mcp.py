"""Smoke-test the published PyPI MCP package in an isolated environment.

This script intentionally runs from the repository root without adding sdk/python
to sys.path, so imports must resolve to the installed PyPI distribution.
"""
from __future__ import annotations

import asyncio
import os
from importlib.metadata import distribution

os.environ.setdefault("SYNAPSE_API_KEY", "mcp-package-smoke-test")

from mcp import Client  # noqa: E402
from synapse_memory.integrations.mcp import create_server  # noqa: E402

EXPECTED_TOOLS = {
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
    assert version == "1.5.1", f"Expected published package 1.5.1, got {version}"

    scripts = {
        entry.name: entry.value
        for entry in package.entry_points
        if entry.group == "console_scripts"
    }
    expected_entry = "synapse_memory.integrations.mcp:main"
    assert scripts.get("synapse-memory-engine") == expected_entry
    assert scripts.get("synapse-mcp") == expected_entry

    async with Client(create_server()) as client:
        listing = await client.list_tools()

    actual_tools = {tool.name for tool in listing.tools}
    assert actual_tools == EXPECTED_TOOLS, (
        f"MCP tool mismatch: missing={EXPECTED_TOOLS - actual_tools}, "
        f"unexpected={actual_tools - EXPECTED_TOOLS}"
    )
    for tool in listing.tools:
        assert tool.description, f"{tool.name} has no description"
        assert isinstance(tool.input_schema, dict), (
            f"{tool.name} has no structured input schema"
        )

    print(f"Installed synapse-memory-engine=={version} in isolated uv environment")
    print(f"Verified console-script aliases: synapse-memory-engine, synapse-mcp")
    print(f"Verified {len(actual_tools)} MCP tools and their input schemas")


if __name__ == "__main__":
    asyncio.run(main())
