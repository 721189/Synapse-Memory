# Synapse Memory MCP server

Synapse provides an optional Model Context Protocol (MCP) server for MCP-compatible
clients. It is a thin stdio adapter over the existing Synapse HTTP API: authentication,
authorization scopes, tenant binding, rate limits, and storage isolation remain enforced
by the engine.

## Install

Use Python 3.11 or newer for the MCP extra (the core Synapse SDK still supports Python 3.10):

```bash
python -m pip install "mcp>=2,<3"\npython -m pip install -e "./sdk/python[mcp]"
```

The MCP adapter is being introduced in the repository source after the published
1.4.0 SDK artifact. Until a later SDK release includes it, install the repository
source containing this integration or run it from a checkout:

```bash
python -m pip install "mcp>=2,<3"
python -m pip install -e ./sdk/python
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
