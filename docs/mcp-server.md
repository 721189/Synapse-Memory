# Synapse Memory MCP server

Synapse provides an optional Model Context Protocol (MCP) server for MCP-compatible
clients. It is a thin stdio adapter over the authenticated Synapse HTTP API:
authentication, authorization scopes, tenant binding, rate limits, and storage
isolation remain enforced by the engine.

## Requirements and install

The MCP adapter requires Python 3.11 or newer. Install the published SDK with
its optional MCP extra:

```bash
uvx --python 3.11 --from "synapse-memory-engine[mcp]==1.5.2" synapse-memory-engine
```

The `synapse-memory-engine` console command is an MCP launcher alias. The
existing `synapse-mcp` command remains available after installing the extra
with pip:

```bash
python -m pip install "synapse-memory-engine[mcp]==1.5.2"
synapse-mcp
```

## Configure

Set the URL, API key, and tenant for the Synapse engine. Use a dedicated API
key with only the scopes needed by the tools you intend to use.

- `SYNAPSE_BASE_URL`: engine base URL; defaults to
  `http://127.0.0.1:8008`. Non-loopback endpoints require HTTPS.
- `SYNAPSE_API_KEY`: required for authenticated API access. Treat it as a secret.
- `SYNAPSE_TENANT_ID`: tenant bound to the API key; defaults to `default`.
- `SYNAPSE_HTTP_TIMEOUT`: request timeout in seconds; defaults to `15` and
  must be between 1 and 120.

Do not expose the development-open local engine to a network. Never put API
keys in MCP tool arguments, client configuration committed to source control,
or logs.

## MCP client configuration

Example for a local MCP client that supports the Registry package metadata
and `uvx` runtime:

```json
{
  "mcpServers": {
    "synapse-memory": {
      "command": "uvx",
      "args": [
        "--python", "3.11",
        "--from", "synapse-memory-engine[mcp]==1.5.2",
        "synapse-memory-engine"
      ],
      "env": {
        "SYNAPSE_BASE_URL": "http://127.0.0.1:8008",
        "SYNAPSE_API_KEY": "YOUR_SYNAPSE_API_KEY",
        "SYNAPSE_TENANT_ID": "your-tenant"
      }
    }
  }
}
```

## Available tools

| Tool | Required API scope | Behavior |
|---|---|---|
| `synapse_retrieve_memory` | `memories:read` | Hybrid retrieval and token-budgeted context packing; increments access counts for memories included in the returned context |
| `synapse_create_memory` | `memories:write` | Store a memory; trust is fixed to `unverified` |
| `synapse_list_memories` | `memories:read` | List a bounded page of tenant memories |
| `synapse_list_agent_runs` | `agent-runs:read` | List tenant-scoped run summaries |
| `synapse_get_agent_run` | `agent-runs:read` | Read one run summary |
| `synapse_list_agent_run_events` | `agent-runs:read` | Read chronological metadata-only events |

No tool accepts a tenant override. The configured tenant header is passed to
the engine, which validates it against the API key. Retrieval is read-oriented,
but the engine increments access counts for memories included in the returned
context to support temporal-decay ranking. Memory creation writes a new memory
and always assigns the `unverified` trust level. The adapter intentionally omits
hard-delete, retract, clear, API-key administration, and trust-elevation tools.
Use the engine's normal authenticated API for those administrative workflows.

Run events are metadata-only by design. Raw prompts, memory contents, tool
arguments, and tool results are not exposed by the run-event API. Retrieved
memory content can itself be sensitive; MCP clients and model providers may
receive tool output, so connect only trusted clients and apply your
data-handling policy.

## CrewAI example

CrewAI's native `Agent.mcps` API with `MCPServerStdio` can launch the
published Synapse stdio server without a custom CrewAI integration package.
The example does not use the legacy `MCPServerAdapter`. See
[`examples/crewai_mcp/`](../examples/crewai_mcp/README.md) for a pinned,
runnable agent example.

The example filters the MCP tool set to `synapse_retrieve_memory` and uses
a tenant-bound API key with `memories:read`. Synapse retrieval still updates
access metadata, and returned memory content can be sent to the model provider.
The example therefore forwards only the Synapse connection settings and
process variables to the MCP child process; model-provider credentials remain
in the CrewAI process. Use only trusted model providers and non-sensitive test
data while evaluating the integration.

## Support

For MCP server and SDK support, contact the maintainer at `singhshivam20009@gmail.com` or open an issue in the [GitHub issue tracker](https://github.com/721189/Synapse-Memory/issues). Please do not include API keys, memory contents, prompts, or other sensitive customer data in public issues.

Support is best-effort and has no service-level agreement. The current response targets are an initial acknowledgment within 24–48 hours and triage within 5 business days. Complex reports, weekends, and holidays may take longer. Security vulnerabilities should be reported privately using the process in [SECURITY.md](../SECURITY.md).

## Local smoke test

1. Start a local Synapse engine and verify `/readiness`.
2. Configure the MCP client with the same local URL and tenant.
3. Call `synapse_create_memory` with a harmless test fact.
4. Call `synapse_retrieve_memory` with a query that should match it.
5. Confirm the result is scoped to the configured tenant.
6. If run-trace tools are needed, use an API key with `agent-runs:read`
   and test against a run created in that same tenant.

This is a stdio integration, not a hosted remote MCP service. Registry
publication makes the server discoverable; it does not host the Python package
or imply independent security review or production workload validation.

## Publish to the official MCP Registry

The SDK package is published to PyPI first. The repository's
`.github/workflows/publish-mcp-registry.yml` workflow waits for the exact
version to become available on PyPI, validates `server.json`, and publishes
the metadata to the official MCP Registry using GitHub Actions OIDC. No
registry token or publishing secret is stored in the repository.

The PyPI distribution README contains the ownership marker:

```text
<!-- mcp-name: io.github.721189/synapse-memory -->
```

The registry entry uses the PyPI distribution name
`synapse-memory-engine`, the optional `mcp` extra, Python 3.11+, and the
`synapse-memory-engine` MCP launcher alias. The registry stores discovery
metadata only; clients still install the package from PyPI.
