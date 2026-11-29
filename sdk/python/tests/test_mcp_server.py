"""Tests for the optional Synapse MCP HTTP adapter."""
import pytest

pytest.importorskip("mcp")

from synapse_memory.integrations.mcp import SynapseAPI, _validated_base_url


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


def test_non_loopback_http_is_rejected():
    with pytest.raises(ValueError, match="HTTPS"):
        _validated_base_url("http://synapse.example.com")


def test_loopback_http_is_allowed():
    assert _validated_base_url("http://127.0.0.1:8008/") == "http://127.0.0.1:8008"


def test_url_credentials_are_rejected():
    with pytest.raises(ValueError, match="credentials"):
        _validated_base_url("https://user:password@synapse.example.com")
