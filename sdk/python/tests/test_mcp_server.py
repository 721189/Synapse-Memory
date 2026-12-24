"""Tests for the optional Synapse MCP HTTP adapter."""
import asyncio
import sys
from importlib.metadata import distribution

import pytest
import requests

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
    status_code = 200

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


class UnauthorizedResponse:
    ok = False
    status_code = 401

    def json(self):
        return {"detail": "internal auth diagnostics must not escape"}


class UnauthorizedSession:
    def request(self, *args, **kwargs):
        return UnauthorizedResponse()


def test_mcp_api_auth_failure_does_not_leak_upstream_body():
    api = SynapseAPI("https://synapse.example.com", "bad-key", "tenant-a")
    api.session = UnauthorizedSession()

    with pytest.raises(RuntimeError, match="HTTP 401") as exc_info:
        api.request("GET", "/health")

    assert "internal auth diagnostics" not in str(exc_info.value)


class PlainTextErrorResponse:
    ok = False
    status_code = 500

    def __init__(self):
        self.json_called = False

    def json(self):
        self.json_called = True
        raise AssertionError("error response body must not be parsed")

    @property
    def text(self):
        return "PRIVATE_ENGINE_DIAGNOSTIC secret=do-not-return"


class PlainTextErrorSession:
    def __init__(self):
        self.response = PlainTextErrorResponse()

    def request(self, *args, **kwargs):
        return self.response


def test_mcp_api_server_failure_does_not_leak_plaintext_upstream_body():
    api = SynapseAPI("https://synapse.example.com", "test-key", "tenant-a")
    api.session = PlainTextErrorSession()

    with pytest.raises(RuntimeError, match="HTTP 500") as exc_info:
        api.request("GET", "/api/agent-runs")

    assert "PRIVATE_ENGINE_DIAGNOSTIC" not in str(exc_info.value)
    assert "do-not-return" not in str(exc_info.value)
    assert api.session.response.json_called is False


class TransportFailureSession:
    def request(self, *args, **kwargs):
        raise requests.ConnectionError(
            "connection failed for https://synapse.example.com/?token=PRIVATE_TRANSPORT_SECRET"
        )


def test_mcp_api_transport_failure_does_not_leak_request_diagnostics():
    api = SynapseAPI("https://synapse.example.com", "test-key", "tenant-a")
    api.session = TransportFailureSession()

    with pytest.raises(RuntimeError, match="Synapse API transport failed") as exc_info:
        api.request("GET", "/api/agent-runs")

    assert "PRIVATE_TRANSPORT_SECRET" not in str(exc_info.value)
    assert "synapse.example.com" not in str(exc_info.value)


def test_mcp_server_rejects_invalid_timeout_configuration(monkeypatch):
    monkeypatch.setenv("SYNAPSE_API_KEY", "test-key")
    monkeypatch.setenv("SYNAPSE_HTTP_TIMEOUT", "not-a-number")

    with pytest.raises(ValueError, match="SYNAPSE_HTTP_TIMEOUT must be a number"):
        create_server()


def test_mcp_server_rejects_out_of_range_timeout_configuration(monkeypatch):
    monkeypatch.setenv("SYNAPSE_API_KEY", "test-key")
    monkeypatch.setenv("SYNAPSE_HTTP_TIMEOUT", "0")

    with pytest.raises(ValueError, match="between 1 and 120 seconds"):
        create_server()


def test_mcp_server_rejects_invalid_tenant_configuration(monkeypatch):
    monkeypatch.setenv("SYNAPSE_API_KEY", "test-key")
    monkeypatch.setenv("SYNAPSE_TENANT_ID", "x" * 129)

    with pytest.raises(ValueError, match="SYNAPSE_TENANT_ID must contain 1–128 characters"):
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
                "synapse_erase_subject",
                "synapse_list_memories",
                "synapse_list_agent_runs",
                "synapse_get_agent_run",
                "synapse_list_agent_run_events",
            }
            for tool in listing.tools:
                assert "tenant_id" not in tool.input_schema.get("properties", {})
                # Every MCP tool performs an HTTP(S) request to the configured API.
                assert tool.annotations.open_world_hint is True
            retrieval_tool = next(
                tool for tool in listing.tools if tool.name == "synapse_retrieve_memory"
            )
            assert "access metadata" in retrieval_tool.description
            assert retrieval_tool.annotations.read_only_hint is False
            assert retrieval_tool.annotations.destructive_hint is False
            assert retrieval_tool.annotations.idempotent_hint is False

            create_tool = next(
                tool for tool in listing.tools if tool.name == "synapse_create_memory"
            )
            assert create_tool.annotations.read_only_hint is False
            assert create_tool.annotations.destructive_hint is False
            erase_tool = next(
                tool for tool in listing.tools if tool.name == "synapse_erase_subject"
            )
            assert erase_tool.annotations.read_only_hint is False
            assert erase_tool.annotations.destructive_hint is True
            assert erase_tool.annotations.idempotent_hint is False
            for read_tool_name in {
                "synapse_list_memories",
                "synapse_list_agent_runs",
                "synapse_get_agent_run",
                "synapse_list_agent_run_events",
            }:
                read_tool = next(tool for tool in listing.tools if tool.name == read_tool_name)
                assert read_tool.annotations.read_only_hint is True
                assert read_tool.annotations.idempotent_hint is True
            calls = [
                ("synapse_retrieve_memory", {
                    "query": "project preference", "max_tokens": 100,
                    "subject_id": "customer-opaque-001",
                }),
                ("synapse_create_memory", {
                    "content": "harmless test memory",
                    "subject_id": "customer-opaque-001",
                }),
                ("synapse_erase_subject", {"subject_id": "customer-opaque-001"}),
                ("synapse_list_memories", {"limit": 10, "offset": 0}),
                ("synapse_list_agent_runs", {"limit": 10, "offset": 0}),
                ("synapse_get_agent_run", {"run_id": "run-1"}),
                ("synapse_list_agent_run_events", {"run_id": "run-1", "limit": 10, "offset": 0}),
            ]
            for tool_name, arguments in calls:
                result = await client.call_tool(tool_name, arguments)
                assert not result.is_error

    asyncio.run(exercise())
    assert len(api.session.calls) == 7
    for _, kwargs in api.session.calls:
        assert kwargs["headers"]["X-Synapse-API-Key"] == "test-key"
        assert kwargs["headers"]["X-Tenant-ID"] == "tenant-a"
        assert "tenant_id" not in (kwargs.get("params") or {})
        assert "tenantId" not in (kwargs.get("json") or {})
    assert api.session.calls[0][0][0] == "POST"
    assert api.session.calls[0][0][1] == "https://synapse.example.com/query"
    assert api.session.calls[0][1]["json"] == {
        "prompt": "project preference",
        "maxTokens": 100,
        "subject_id": "customer-opaque-001",
    }
    assert api.session.calls[1][0][1] == "https://synapse.example.com/ingest"
    assert api.session.calls[1][1]["json"]["subject_id"] == "customer-opaque-001"
    assert api.session.calls[2][0][1] == "https://synapse.example.com/api/memories/erase-subject"
    assert api.session.calls[2][1]["json"] == {"subject_id": "customer-opaque-001"}


def test_mcp_subject_id_validation_rejects_invalid_identifiers():
    from synapse_memory.integrations.mcp import _validated_subject_id

    for value in ("", "x" * 1025, "contains\x00nul"):
        with pytest.raises(ValueError, match="subject_id"):
            _validated_subject_id(value)



def test_mcp_api_refuses_redirects_without_following_them():
    class RedirectResponse:
        status_code = 307
        ok = True

        def json(self):
            return {"success": True, "data": {"unexpected": "redirected"}}

    class RedirectSession:
        def __init__(self):
            self.kwargs = None

        def request(self, *args, **kwargs):
            self.kwargs = kwargs
            return RedirectResponse()

    api = SynapseAPI("https://synapse.example.com", "secret-test-key", "tenant-a")
    session = RedirectSession()
    api.session = session
    with pytest.raises(RuntimeError, match="redirect refused"):
        api.request("POST", "/api/memories/erase-subject", json={"subject_id": "opaque"})
    assert session.kwargs["allow_redirects"] is False
