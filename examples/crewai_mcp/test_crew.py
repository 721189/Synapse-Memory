"""Offline configuration tests for the CrewAI + Synapse MCP example."""

import tempfile
import unittest
from pathlib import Path

from crewai.mcp import MCPServerStdio

from crew import build_synapse_mcp_config
from live_smoke import _build_engine_environment


class TestBuildSynapseMcpConfig(unittest.TestCase):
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
        params = build_synapse_mcp_config(self.environ)
        self.assertIsInstance(params, MCPServerStdio)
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

    def test_only_allows_the_synapse_retrieval_tool(self) -> None:
        params = build_synapse_mcp_config(self.environ)
        self.assertTrue(params.tool_filter({"name": "synapse_retrieve_memory"}))
        self.assertFalse(params.tool_filter({"name": "synapse_delete_memory"}))
        self.assertFalse(params.tool_filter({"name": "synapse_clear_memories"}))

    def test_does_not_forward_model_or_unrelated_secrets(self) -> None:
        params = build_synapse_mcp_config(self.environ)
        self.assertNotIn("OPENAI_API_KEY", params.env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", params.env)
        self.assertEqual(params.env["SYNAPSE_API_KEY"], "syn_live_test_only")

    def test_engine_process_uses_an_explicit_environment_allowlist(self) -> None:
        inherited = {
            "PATH": "/usr/bin",
            "HOME": "/host/home",
            "LANG": "C.UTF-8",
            "DATABASE_URL": "postgresql://must-not-be-inherited",
            "POSTGRES_URL": "postgresql://must-not-be-inherited",
            "SYNAPSE_API_KEY": "must-not-be-inherited",
            "SYNAPSE_ENCRYPTION_KEY": "must-not-be-inherited",
            "AWS_SECRET_ACCESS_KEY": "must-not-be-inherited",
            "OPENAI_API_KEY": "must-not-be-inherited",
            "PYTHONPATH": "/untrusted/parent/path",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            db_path = root / "synapse.sqlite3"
            env = _build_engine_environment(inherited, root, db_path)

        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["LANG"], "C.UTF-8")
        self.assertEqual(env["PYTHONPATH"], str(root / "sdk" / "python"))
        self.assertEqual(env["SYNAPSE_STORAGE_BACKEND"], "sqlite")
        self.assertEqual(env["SYNAPSE_SQLITE_DB_PATH"], str(db_path))
        self.assertEqual(env["NODE_ENV"], "development")
        self.assertNotEqual(env["HOME"], "/host/home")
        for key in (
            "DATABASE_URL",
            "POSTGRES_URL",
            "SYNAPSE_API_KEY",
            "SYNAPSE_ENCRYPTION_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "OPENAI_API_KEY",
        ):
            self.assertNotIn(key, env)

    def test_allows_plain_http_for_loopback_only(self) -> None:
        for url in (
            "http://localhost:8008",
            "http://127.0.0.1:8008",
            "http://[::1]:8008",
        ):
            with self.subTest(url=url):
                params = build_synapse_mcp_config(
                    dict(self.environ, SYNAPSE_BASE_URL=url)
                )
                self.assertEqual(params.env["SYNAPSE_BASE_URL"], url)

    def test_rejects_plain_http_for_remote_hosts(self) -> None:
        for url in (
            "http://memory.example.test",
            "http://192.0.2.10:8008",
            "http://localhost.example.test",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "must use HTTPS"):
                    build_synapse_mcp_config(
                        dict(self.environ, SYNAPSE_BASE_URL=url)
                    )

    def test_rejects_non_http_schemes(self) -> None:
        for url in ("ftp://memory.example.test", "file:///tmp/synapse"):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "absolute HTTP"):
                    build_synapse_mcp_config(
                        dict(self.environ, SYNAPSE_BASE_URL=url)
                    )

    def test_rejects_embedded_credentials_and_query_strings(self) -> None:
        for url in (
            "https://user:password@memory.example.test",
            "https://memory.example.test?api_key=secret",
            "https://memory.example.test/#fragment",
            "https://memory.example.test?",
            "https://memory.example.test#",
            "https://memory.example.test/path with space",
            " https://memory.example.test",
            "https://memory.example.test ",
            "https://memory." + chr(10) + "example.test",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    build_synapse_mcp_config(
                        dict(self.environ, SYNAPSE_BASE_URL=url)
                    )

    def test_requires_all_synapse_connection_values(self) -> None:
        incomplete = dict(self.environ)
        incomplete.pop("SYNAPSE_API_KEY")
        with self.assertRaisesRegex(ValueError, "SYNAPSE_API_KEY"):
            build_synapse_mcp_config(incomplete)

    def test_rejects_non_release_version_strings(self) -> None:
        invalid = dict(self.environ, SYNAPSE_SDK_VERSION="1.5.2 --malicious-argument")
        with self.assertRaisesRegex(ValueError, "stable x.y.z"):
            build_synapse_mcp_config(invalid)


if __name__ == "__main__":
    unittest.main()
