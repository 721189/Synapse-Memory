"""Offline configuration tests for the CrewAI + Synapse MCP example."""

import unittest

from crew import build_synapse_server_params


class TestBuildSynapseServerParams(unittest.TestCase):
    def setUp(self) -> None:
        self.environ = {
            "PATH": "/usr/bin",
            "HOME": "/home/demo",
            "SYNAPSE_BASE_URL": "https://memory.example.test",
            "SYNAPSE_API_KEY": "syn_live_test_only",
            "SYNAPSE_TENANT_ID": "demo-tenant",
            "OPENAI_API_KEY": "model-secret-must-not-be-forwarded",
            "AWS_SECRET_ACCESS_KEY": "unrelated-secret-must-not-be-forwarded",
        }

    def test_pins_the_mcp_server_release(self) -> None:
        params = build_synapse_server_params(self.environ)
        self.assertEqual(params.command, "uvx")
        self.assertEqual(
            params.args,
            [
                "--quiet", "--python", "3.11", "--from",
                "synapse-memory-engine[mcp]==1.5.2",
                "synapse-memory-engine",
            ],
        )
        self.assertEqual(params.env["SYNAPSE_TENANT_ID"], "demo-tenant")

    def test_does_not_forward_model_or_unrelated_secrets(self) -> None:
        params = build_synapse_server_params(self.environ)
        self.assertNotIn("OPENAI_API_KEY", params.env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", params.env)
        self.assertEqual(params.env["SYNAPSE_API_KEY"], "syn_live_test_only")

    def test_requires_all_synapse_connection_values(self) -> None:
        incomplete = dict(self.environ)
        incomplete.pop("SYNAPSE_API_KEY")
        with self.assertRaisesRegex(ValueError, "SYNAPSE_API_KEY"):
            build_synapse_server_params(incomplete)

    def test_rejects_non_release_version_strings(self) -> None:
        invalid = dict(self.environ, SYNAPSE_SDK_VERSION="1.5.2 --malicious-argument")
        with self.assertRaisesRegex(ValueError, "stable x.y.z"):
            build_synapse_server_params(invalid)


if __name__ == "__main__":
    unittest.main()
