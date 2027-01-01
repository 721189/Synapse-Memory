"""Live process-level smoke test for the CrewAI <-> Synapse MCP bridge.

This starts an isolated SQLite-backed Synapse engine, seeds one synthetic fact,
and uses CrewAI's native Agent.mcps integration to invoke the published
read-only MCP tool over stdio. No model-provider call or customer data is
involved.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from crewai import Agent

from crew import build_synapse_mcp_config


TENANT_ID = "crewai-live-smoke"
SDK_VERSION = "1.5.2"
SYNTHETIC_FACT = (
    "Synthetic fixture only: the demo staging API is hosted in eu-west-1."
)
QUESTION = "What region is the demo staging API hosted in?"


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    request_headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = Request(
        url,
        data=data,
        headers=request_headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=10) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError) as exc:
        raise RuntimeError(f"Synapse API request failed: {method} {url}: {exc}") from exc
    if not isinstance(body, dict) or body.get("success") is not True:
        raise RuntimeError("Synapse returned an unsuccessful API response")
    data = body.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Synapse returned an unexpected response envelope")
    return data


def _create_key(
    base_url: str,
    *,
    name: str,
    scopes: list[str],
    role: str,
    caller_key: str | None = None,
) -> str:
    headers = {"X-Tenant-ID": TENANT_ID}
    if caller_key:
        headers["X-Synapse-API-Key"] = caller_key
    data = _request_json(
        "POST",
        f"{base_url}/api/auth/keys/create",
        headers=headers,
        payload={
            "name": name,
            "organization_id": "org_dev",
            "project_id": "proj_dev",
            "tenant_id": TENANT_ID,
            "scopes": scopes,
            "role": role,
            "ttl_days": 1,
        },
    )
    token = data.get("api_key")
    if not isinstance(token, str) or not token:
        raise RuntimeError("Synapse did not return a newly created API key")
    return token


_ENGINE_PROCESS_ENV_KEYS = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
)


def _build_engine_environment(
    source: Mapping[str, str],
    repo_root: Path,
    db_path: Path,
) -> dict[str, str]:
    """Build a disposable engine environment without inheriting host secrets.

    The engine uses a temporary home/cache and a local SQLite database. Only
    operating-system process requirements are copied from the parent process.
    Database URLs, API keys, cloud credentials, and other application settings
    are deliberately excluded rather than maintained in a denylist.
    """
    runtime_home = db_path.parent / "engine-home"
    runtime_tmp = db_path.parent / "engine-tmp"
    runtime_dirs = (
        runtime_home,
        runtime_tmp,
        runtime_home / "AppData" / "Roaming",
        runtime_home / "AppData" / "Local",
        runtime_home / ".config",
        runtime_home / ".cache",
        runtime_home / ".local" / "share",
    )
    for directory in runtime_dirs:
        directory.mkdir(parents=True, exist_ok=True)

    env = {
        key: source[key]
        for key in _ENGINE_PROCESS_ENV_KEYS
        if source.get(key)
    }
    env.update(
        {
            "HOME": str(runtime_home),
            "USERPROFILE": str(runtime_home),
            "APPDATA": str(runtime_home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(runtime_home / "AppData" / "Local"),
            "TMP": str(runtime_tmp),
            "TEMP": str(runtime_tmp),
            "TMPDIR": str(runtime_tmp),
            "XDG_CONFIG_HOME": str(runtime_home / ".config"),
            "XDG_CACHE_HOME": str(runtime_home / ".cache"),
            "XDG_DATA_HOME": str(runtime_home / ".local" / "share"),
            "PYTHONPATH": str(repo_root / "sdk" / "python"),
            "PYTHONNOUSERSITE": "1",
            "SYNAPSE_STORAGE_BACKEND": "sqlite",
            "SYNAPSE_EMBEDDING_PROVIDER": "deterministic",
            "SYNAPSE_SQLITE_DB_PATH": str(db_path),
            "SYNAPSE_APPLY_DB_SCHEMA": "true",
            "ENABLE_DEMO_ROUTES": "false",
            "NODE_ENV": "development",
        }
    )
    return env


def _start_engine(repo_root: Path, db_path: Path, port: int) -> subprocess.Popen[str]:
    env = _build_engine_environment(os.environ, repo_root, db_path)
    engine_python = os.environ.get("SYNAPSE_ENGINE_PYTHON", sys.executable)
    if not Path(engine_python).is_file():
        raise RuntimeError(
            "SYNAPSE_ENGINE_PYTHON must point to an installed Python executable"
        )
    return subprocess.Popen(
        [
            engine_python,
            "-m",
            "uvicorn",
            "synapse_memory.api.fastapi_server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=repo_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _wait_until_ready(process: subprocess.Popen[str], base_url: str) -> None:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            raise RuntimeError(
                "Disposable Synapse engine exited before readiness. "
                f"Process output: {output[-4000:]}"
            )
        try:
            request = Request(f"{base_url}/readiness", method="GET")
            with urlopen(request, timeout=2) as response:
                if 200 <= response.status < 300:
                    return
        except (HTTPError, URLError, TimeoutError):
            pass
        time.sleep(0.5)
    raise TimeoutError("Disposable Synapse engine did not become ready in 45 seconds")


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    uvx = shutil.which("uvx")
    if not uvx:
        raise RuntimeError("uvx is required; install uv before running this smoke test")

    port = _free_local_port()
    base_url = f"http://127.0.0.1:{port}"
    engine: subprocess.Popen[str] | None = None

    with tempfile.TemporaryDirectory(prefix="synapse-crewai-smoke-") as temp_dir:
        db_path = Path(temp_dir) / "synapse-smoke.sqlite3"
        engine = _start_engine(repo_root, db_path, port)
        try:
            _wait_until_ready(engine, base_url)

            # The first key is bootstrapped through the engine's explicitly
            # local-only development-open path. This database is temporary and
            # disappears when the test exits.
            bootstrap_key = _create_key(
                base_url,
                name="crewai-live-smoke-bootstrap",
                scopes=["auth:keys:create", "memories:read", "memories:write"],
                role="workspace_admin",
            )
            read_key = _create_key(
                base_url,
                name="crewai-live-smoke-read-only",
                scopes=["memories:read"],
                role="service",
                caller_key=bootstrap_key,
            )

            _request_json(
                "POST",
                f"{base_url}/ingest",
                headers={
                    "X-Synapse-API-Key": bootstrap_key,
                    "X-Tenant-ID": TENANT_ID,
                },
                payload={
                    "content": SYNTHETIC_FACT,
                    "category": "fact",
                    "confidence": 1.0,
                    "trust_level": "unverified",
                },
            )

            # Reuse the exact client launcher built by the example. Model
            # credentials are intentionally not forwarded to the MCP process.
            child_environment = {
                **os.environ,
                "SYNAPSE_BASE_URL": base_url,
                "SYNAPSE_API_KEY": read_key,
                "SYNAPSE_TENANT_ID": TENANT_ID,
                "SYNAPSE_SDK_VERSION": SDK_VERSION,
                "UVX_COMMAND": uvx,
                "OPENAI_API_KEY": "not-a-real-provider-secret",
            }
            mcp_config = build_synapse_mcp_config(child_environment)
            if "OPENAI_API_KEY" in (mcp_config.env or {}):
                raise AssertionError("Model-provider credentials leaked to MCP child")

            agent = Agent(
                role="Live Synapse MCP smoke tester",
                goal=(
                    "Retrieve the seeded synthetic fact from the configured "
                    "Synapse MCP server."
                ),
                backstory=(
                    "A deterministic integration-test agent with access only "
                    "to Synapse retrieval."
                ),
                mcps=[mcp_config],
                allow_delegation=False,
                verbose=False,
            )
            try:
                tools = agent.get_mcp_tools(agent.mcps)
                tool_names = [tool.original_tool_name for tool in tools]
                if tool_names != ["synapse_retrieve_memory"]:
                    raise AssertionError(
                        f"Expected only the retrieval tool, received {tool_names}"
                    )

                retrieval_tool = tools[0]
                result = retrieval_tool.run(query=QUESTION, max_tokens=300)
                rendered = result if isinstance(result, str) else json.dumps(result)
                if "eu-west-1" not in rendered:
                    raise AssertionError(
                        "Live CrewAI MCP retrieval did not return the seeded "
                        f"synthetic fact. Output: {rendered[:2000]}"
                    )
            finally:
                agent._cleanup_mcp_clients()

            print(
                "PASS: CrewAI native Agent.mcps launched the published Synapse MCP server."
            )
            print("PASS: the MCP child used a tenant-bound memories:read API key.")
            print(
                "PASS: only synapse_retrieve_memory was exposed through the "
                "native tool filter."
            )
            print("PASS: the live Synapse API returned the synthetic eu-west-1 fact.")
            print("PASS: model-provider credentials were not forwarded to the MCP child.")
            print("NOTE: this smoke test exercises the live tool bridge, not an LLM kickoff.")
        finally:
            if engine is not None and engine.poll() is None:
                engine.terminate()
                try:
                    engine.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    engine.kill()
                    engine.wait(timeout=5)


if __name__ == "__main__":
    main()
