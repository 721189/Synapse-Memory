"""Tests for the optional Synapse MCP HTTP adapter."""
import asyncio
import sys
from importlib.metadata import distribution

import pytest

if sys.version_info < (3, 11):
    pytest.skip("MCP SDK v2 requires Python 3.11+", allow_module_level=True)

from mcp import Client

from synapse_memory.integrations.mcp import (
    SynapseAPI,
    _validated_base_url,
    create_server,
)


def test_distribution_name_exposes_mcp_launcher_alias():
    scripts = {
        entry.name: entry.value
        for entry in distribution("synapse-memory-engine").entry_points
        if entry.group == "console_scripts"
    }
    assert scripts["synapse-memory-engine"] == "synapse_memory.integrations.mcp:main"
    assert scripts["synapse-mcp"] == "synapse_memory.integrations.mcp:main"


class FakeResponse:
    ok = True

    def json(self):
        return {"success": True, "data": {"status": "ok"}}


class FakeSession:
    def __init__(self):
        self.calls = []

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return FakeResponse()


def test_mcp_api_forwards_api_key_and_fixed_tenant():
    api = SynapseAPI("https://synapse.example.com", "secret-test-key", "tenant-a")
    api.session = FakeSession()

    result = api.request("GET", "/health")

    assert result == {"status": "ok"}
    _, kwargs = api.session.calls[0]
    assert kwargs["headers"]["X-Synapse-API-Key"] == "secret-test-key"
    assert kwargs["headers"]["X-Tenant-ID"] == "tenant-a"
    assert kwargs["timeout"] == 15.0


@pytest.mark.parametrize("api_key", [None, "", "   "])
def test_mcp_server_requires_nonblank_api_key(monkeypatch, api_key):
    if api_key is None:
        monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    else:
        monkeypatch.setenv("SYNAPSE_API_KEY", api_key)

    with pytest.raises(ValueError, match="SYNAPSE_API_KEY is required"):
        create_server()


def test_non_loopback_http_is_rejected():
    with pytest.raises(ValueError, match="HTTPS"):
        _validated_base_url("http://synapse.example.com")


def test_loopback_http_is_allowed():
    assert _validated_base_url("http://127.0.0.1:8008/") == "http://127.0.0.1:8008"


def test_url_credentials_are_rejected():
    with pytest.raises(ValueError, match="credentials"):
        _validated_base_url("https://user:password@synapse.example.com")



def test_mcp_server_registers_tools_and_routes_retrieval():
    api = SynapseAPI("https://synapse.example.com", "test-key", "tenant-a")
    api.session = FakeSession()
    server = create_server(api)

    async def exercise():
        async with Client(server) as client:
            listing = await client.list_tools()
            names = {tool.name for tool in listing.tools}
            assert names == {
                "synapse_retrieve_memory",
                "synapse_create_memory",
                "synapse_list_memories",
                "synapse_list_agent_runs",
                "synapse_get_agent_run",
                "synapse_list_agent_run_events",
            }
            for tool in listing.tools:
                assert "tenant_id" not in tool.inputSchema.get("properties", {})
            result = await client.call_tool(
                "synapse_retrieve_memory",
                {"query": "project preference", "max_tokens": 100},
            )
            assert not result.is_error

    asyncio.run(exercise())
    assert api.session.calls[0][0][0] == "POST"
    assert api.session.calls[0][0][1] == "https://synapse.example.com/query"
    assert api.session.calls[0][1]["json"] == {
        "prompt": "project preference",
        "maxTokens": 100,
    }
