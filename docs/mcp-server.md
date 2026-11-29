# Synapse Memory MCP server

Synapse provides an optional Model Context Protocol (MCP) server for MCP-compatible
clients. It is a thin stdio adapter over the existing Synapse HTTP API: authentication,
authorization scopes, tenant binding, rate limits, and storage isolation remain enforced
by the engine.

## Install

Use Python 3.11 or newer for the MCP extra (the core Synapse SDK still supports Python 3.10).

The published PyPI 1.4.0 artifact predates this integration. From the repository
root, install the current source and the optional MCP dependency:

```bash
python -m pip install "mcp>=2,<3"
python -m pip install -e "./sdk/python[mcp]"
```

## Configure

Set the URL, API key, and tenant for the Synapse engine. Use a dedicated API key
with only the scopes needed by the tools you intend to use.

```bash
export SYNAPSE_BASE_URL="https://synapse.example.com"
export SYNAPSE_API_KEY="YOUR_SYNAPSE_API_KEY"
export SYNAPSE_TENANT_ID="your-tenant"
export SYNAPSE_HTTP_TIMEOUT="15"
synapse-mcp
```

For a local development engine, the default URL is
`http://127.0.0.1:8008`. Non-loopback endpoints require HTTPS. Do not expose the
development-open local engine to a network. Never put API keys in MCP tool arguments,
client configuration committed to source control, or logs.

## MCP client configuration

Example for a local MCP client that launches stdio processes (replace the path
and environment values with your own):

```json
{
  "mcpServers": {
    "synapse-memory": {
      "command": "synapse-mcp",
      "env": {
        "SYNAPSE_BASE_URL": "https://synapse.example.com",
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
| `synapse_retrieve_memory` | `memories:read` | Hybrid retrieval and token-budgeted context packing |
| `synapse_create_memory` | `memories:write` | Store a memory; trust is fixed to `unverified` |
| `synapse_list_memories` | `memories:read` | List a bounded page of tenant memories |
| `synapse_list_agent_runs` | `agent-runs:read` | List tenant-scoped run summaries |
| `synapse_get_agent_run` | `agent-runs:read` | Read one run summary |
| `synapse_list_agent_run_events` | `agent-runs:read` | Read chronological metadata-only events |

No tool accepts a tenant override. The configured tenant header is passed to the
engine, which validates it against the API key. The adapter intentionally omits
hard-delete, retract, clear, API-key administration, and trust-elevation tools.
Use the engine's normal authenticated API for those administrative workflows.

Run events are metadata-only by design. Raw prompts, memory contents, tool
arguments, and tool results are not exposed by the run-event API. Retrieved
memory content can itself be sensitive; MCP clients and model providers may
receive tool output, so connect only trusted clients and apply your data-handling
policy.

## Local smoke test

1. Start a local Synapse engine and verify `/readiness`.
2. Configure the MCP client with the same local URL and tenant.
3. Call `synapse_create_memory` with a harmless test fact.
4. Call `synapse_retrieve_memory` with a query that should match it.
5. Confirm the result is scoped to the configured tenant.
6. If run-trace tools are needed, use an API key with `agent-runs:read`
   and test against a run created in that same tenant.

This is an initial stdio integration. It is not a hosted remote MCP service and
does not imply independent security review or production workload validation.


## Publish to the official MCP Registry

Registry publication is a separate release step. The registry stores server
metadata, not the Python package itself. Do not publish a registry entry until
a new `synapse-memory-engine` release containing this MCP adapter is available
on PyPI; the existing 1.4.0 artifact does not contain it.

The SDK distribution README now carries the PyPI ownership marker:

```text
<!-- mcp-name: io.github.721189/synapse-memory -->
```

For the next SDK release:

1. Run the MCP integration tests and the complete Python CI matrix.
2. Publish the new SDK version to PyPI with the marker included in its
   distribution README.
3. Create `server.json` using `mcp-publisher init`, with the name
   `io.github.721189/synapse-memory`, package type `pypi`, identifier
   `synapse-memory-engine`, the exact published package version, and stdio
   transport.
4. Authenticate with `mcp-publisher login github`, validate the metadata,
   then publish with `mcp-publisher publish`.

The GitHub-authenticated namespace must match the GitHub owner. Registry
publication must be performed by the account owner; no registry credentials
or publishing tokens belong in this repository.
