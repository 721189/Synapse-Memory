"""Regression tests for SDK retry safety.

The client may retry reads and explicitly read-only retrieval POSTs, but must
not replay mutations when a timeout or 5xx leaves the operation outcome
ambiguous.
"""
import unittest
from unittest.mock import patch

import requests

from synapse_memory.client import SynapseClient, SynapseError


class FakeResponse:
    def __init__(self, status_code, body=None, headers=None, text=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body if body is not None else {}
        self.text = text if text is not None else str(self._body)
        self.ok = 200 <= status_code < 400

    def json(self):
        return self._body


class TestClientRetryPolicy(unittest.TestCase):
    def setUp(self):
        self.client = SynapseClient(
            base_url="http://127.0.0.1:8008",
            api_key="syn_live_test",
            tenant_id="tenant-test",
            timeout=1,
            max_retries=2,
        )

    def tearDown(self):
        self.client.close()

    def test_get_retries_after_connection_timeout(self):
        expected = {"status": "ok"}
        with patch.object(
            self.client._session,
            "request",
            side_effect=[
                requests.Timeout("temporary timeout"),
                FakeResponse(200, {"success": True, "data": expected}),
            ],
        ) as request, patch("synapse_memory.client.time.sleep"):
            result = self.client._request("GET", "/health")

        self.assertEqual(result, expected)
        self.assertEqual(request.call_count, 2)

    def test_mutating_post_is_not_retried_after_timeout(self):
        with patch.object(
            self.client._session, "request", side_effect=requests.Timeout("timeout")
        ) as request:
            with self.assertRaisesRegex(SynapseError, "outcome is unknown") as caught:
                self.client.create_memory("test mutation")

        self.assertEqual(request.call_count, 1)
        self.assertFalse(caught.exception.retryable)

    def test_mutating_post_is_not_retried_after_retryable_status(self):
        with patch.object(
            self.client._session,
            "request",
            return_value=FakeResponse(503, text="temporarily unavailable"),
        ) as request:
            with self.assertRaisesRegex(SynapseError, "automatic retry suppressed") as caught:
                self.client.create_memory("test mutation")

        self.assertEqual(request.call_count, 1)
        self.assertEqual(caught.exception.status, 503)

    def test_query_post_is_not_retried_without_idempotency_contract(self):
        # Retrieval updates access_count and last_accessed_at in the engine, so
        # a blind replay after a 503 is not strictly side-effect-free.
        with patch.object(
            self.client._session,
            "request",
            return_value=FakeResponse(503, text="temporarily unavailable"),
        ) as request:
            with self.assertRaisesRegex(SynapseError, "automatic retry suppressed") as caught:
                self.client.retrieve("which plan?")

        self.assertEqual(request.call_count, 1)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(request.call_args.args[0], "POST")
        self.assertTrue(request.call_args.args[1].endswith("/query"))

    def test_retry_after_header_is_respected_for_safe_request(self):
        with patch.object(
            self.client._session,
            "request",
            side_effect=[
                FakeResponse(429, text="rate limited", headers={"Retry-After": "0.25"}),
                FakeResponse(200, {"success": True, "data": {"ready": True}}),
            ],
        ) as request, patch("synapse_memory.client.time.sleep") as sleep:
            result = self.client._request("GET", "/readiness")

        self.assertEqual(result, {"ready": True})
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(0.25)

    def test_http_error_bodies_are_not_exposed_in_sdk_exceptions(self):
        sensitive = "SUBJECT-PII-DO-NOT-LEAK-7f3c9a"
        for status in (500, 503):
            with self.subTest(status=status):
                with patch.object(
                    self.client._session,
                    "request",
                    return_value=FakeResponse(status, text=sensitive),
                ) as request, patch("synapse_memory.client.time.sleep"):
                    with self.assertRaises(SynapseError) as caught:
                        self.client._request("GET", "/health")

                self.assertEqual(caught.exception.status, status)
                self.assertNotIn(sensitive, str(caught.exception))
                self.assertEqual(request.call_count, 3 if status == 503 else 1)

    def test_api_error_payload_is_not_exposed_in_sdk_exception(self):
        sensitive = "SUBJECT-PII-DO-NOT-LEAK-API-ERROR"
        with patch.object(
            self.client._session,
            "request",
            return_value=FakeResponse(
                200,
                {"success": False, "error": sensitive},
                text=sensitive,
            ),
        ):
            with self.assertRaises(SynapseError) as caught:
                self.client._request("GET", "/health")

        self.assertNotIn(sensitive, str(caught.exception))
        self.assertEqual(caught.exception.status, 200)

    def test_request_paths_and_transport_exception_details_are_not_exposed(self):
        sensitive = "SUBJECT-ID-DO-NOT-LEAK-8a21"
        for method, path, expected_calls in (
            ("GET", f"/api/agent-runs/{sensitive}", 3),
            ("DELETE", f"/api/memories/{sensitive}", 1),
        ):
            with self.subTest(method=method):
                with patch.object(
                    self.client._session,
                    "request",
                    side_effect=requests.Timeout(f"failed request to {path}"),
                ) as request, patch("synapse_memory.client.time.sleep"):
                    with self.assertRaises(SynapseError) as caught:
                        self.client._request(method, path)

                self.assertNotIn(sensitive, str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)
                if method == "DELETE":
                    self.assertTrue(caught.exception.__suppress_context__)
                self.assertEqual(request.call_count, expected_calls)

    def test_invalid_json_response_does_not_expose_raw_body(self):
        sensitive = "RAW-ERROR-BODY-DO-NOT-LEAK-2c9e"
        response = FakeResponse(200, text=sensitive)
        with patch.object(response, "json", side_effect=ValueError(sensitive)), patch.object(
            self.client._session, "request", return_value=response
        ):
            with self.assertRaises(SynapseError) as caught:
                self.client._request("GET", "/health")

        self.assertNotIn(sensitive, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_delete_memory_rejects_invalid_path_ids_before_request(self):
        invalid_ids = ("memory-1?tenant_id=other", "memory/1", "", None, 123)
        with patch.object(self.client._session, "request") as request:
            for memory_id in invalid_ids:
                with self.subTest(memory_id=memory_id):
                    with self.assertRaises(ValueError):
                        self.client.delete_memory(memory_id)
        request.assert_not_called()

    def test_list_memories_rejects_query_injection_and_invalid_pagination(self):
        invalid_arguments = (
            ("50&tenant_id=other", 0),
            (True, 0),
            (0, 0),
            (201, 0),
            (50, "0&tenant_id=other"),
            (50, True),
            (50, -1),
        )
        with patch.object(self.client._session, "request") as request:
            for limit, offset in invalid_arguments:
                with self.subTest(limit=limit, offset=offset):
                    with self.assertRaises(ValueError):
                        self.client.list_memories(limit=limit, offset=offset)
        request.assert_not_called()

    def test_invalid_retry_settings_are_rejected(self):
        with self.assertRaises(ValueError):
            SynapseClient(timeout=0)
        with self.assertRaises(ValueError):
            SynapseClient(max_retries=-1)


if __name__ == "__main__":
    unittest.main()
