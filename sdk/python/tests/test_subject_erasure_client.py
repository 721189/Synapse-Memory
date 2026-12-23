from unittest.mock import patch

import pytest

from synapse_memory.client import SynapseClient


def test_create_memory_forwards_subject_id_without_modifying_it():
    client = SynapseClient()
    try:
        with patch.object(client, "_request", return_value={
            "id": "mem_1", "status": "CREATED", "token_cost": 5, "tenant_id": "tenant-a"
        }) as request:
            client.create_memory(
                "synthetic memory",
                subject_id="opaque-subject-001",
            )
        assert request.call_args.args[2]["subject_id"] == "opaque-subject-001"
    finally:
        client.close()


def test_erase_subject_posts_to_compliance_endpoint_without_automatic_retry():
    client = SynapseClient()
    try:
        with patch.object(client, "_request", return_value={"status": "COMPLETED"}) as request:
            result = client.erase_subject("opaque-subject-001")
        assert result["status"] == "COMPLETED"
        assert request.call_args.args[:3] == (
            "POST", "/api/memories/erase-subject",
            {"subject_id": "opaque-subject-001"},
        )
        assert "retry_safe" not in request.call_args.kwargs
    finally:
        client.close()


def test_client_rejects_invalid_subject_identifier():
    client = SynapseClient()
    try:
        with pytest.raises(ValueError):
            client.erase_subject("")
        with pytest.raises(ValueError):
            client.create_memory("synthetic memory", subject_id="x" * 1025)
    finally:
        client.close()



def test_client_requires_https_for_non_loopback_endpoints():
    with pytest.raises(ValueError, match="HTTPS"):
        SynapseClient(base_url="http://synapse.example.com")
    client = SynapseClient(base_url="http://127.0.0.1:8008")
    client.close()


def test_client_refuses_redirects_without_forwarding_api_credentials():
    from synapse_memory.client import SynapseError

    class RedirectResponse:
        status_code = 302
        ok = True
        text = ""
        headers = {"Location": "https://attacker.example/collect"}

    class RedirectSession:
        def __init__(self):
            self.kwargs = None

        def request(self, *args, **kwargs):
            self.kwargs = kwargs
            return RedirectResponse()

        def close(self):
            pass

    client = SynapseClient(
        base_url="https://synapse.example.com",
        api_key="secret-test-key",
    )
    session = RedirectSession()
    client._session = session
    try:
        with pytest.raises(SynapseError, match="Redirect refused"):
            client._request("GET", "/health")
        assert session.kwargs["allow_redirects"] is False
        assert session.kwargs["headers"]["X-Synapse-API-Key"] == "secret-test-key"
    finally:
        client.close()
