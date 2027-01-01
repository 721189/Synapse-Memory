# CrewAI + Synapse Memory (MCP)

This example connects a CrewAI agent to an existing Synapse Memory engine
through Synapse's published stdio MCP server. It uses CrewAI's
`MCPServerAdapter`; there is no separate CrewAI-specific Synapse adapter.

The example is intentionally **read-only**: it exposes only
`synapse_retrieve_memory` and requires an API key scoped to
`memories:read`. Synapse retrieval increments access metadata for memories
included in the result, so it is not a side-effect-free database read.

## Requirements

- Python 3.11–3.13.
- [uv](https://docs.astral.sh/uv/) installed, with `uvx` available on `PATH`.
- A running Synapse Memory engine reachable from this machine.
- A Synapse API key bound to the configured tenant with the `memories:read`
  scope.
- A model-provider API key supported by the configured CrewAI model.

The example pins the direct CrewAI and crewai-tools dependencies to `1.15.56`
and the Synapse MCP server to `1.5.2`. Transitive Python dependencies are
resolved by `uv` when the environment is first synchronized; commit the
resulting `uv.lock` if you need repeatable installs across machines. Update
the direct pins deliberately after checking upstream compatibility.

## Configure

From this directory:

```bash
uv sync
cp .env.example .env
```

Edit `.env` and set the model name and provider credential, Synapse URL,
tenant-bound read key, and optional question. The default model is
`openai/gpt-4o-mini`; set `OPENAI_API_KEY` accordingly.

The launcher enforces HTTPS for remote Synapse endpoints. Plain HTTP is
accepted only for loopback addresses (`localhost`, `127.0.0.0/8`, or `::1`).
It rejects URL-embedded credentials, query strings, and fragments. Do not
commit `.env` or any credentials.

The launcher allowlists the environment passed to the MCP subprocess:
Synapse connection settings and basic process variables are forwarded, while
model-provider credentials and unrelated secrets remain in the CrewAI process.

## Seed a harmless test memory

The example does not create or modify memories. Seed a non-sensitive test fact
once using a separate API key with `memories:write`:

```bash
export SYNAPSE_BASE_URL="http://127.0.0.1:8008"
export SYNAPSE_TENANT_ID="demo"
export SYNAPSE_SEED_API_KEY="YOUR_WRITE_SCOPED_KEY"

curl --fail --silent --show-error \
  -X POST "$SYNAPSE_BASE_URL/ingest" \
  -H "X-Synapse-API-Key: $SYNAPSE_SEED_API_KEY" \
  -H "X-Tenant-ID: $SYNAPSE_TENANT_ID" \
  -H "Content-Type: application/json" \
  -d '{"content":"Demo fact: the staging API is hosted in eu-west-1.","category":"fact","confidence":0.95}'

unset SYNAPSE_SEED_API_KEY
```

The seed key is used only for this one-time write and is not needed by the
CrewAI agent. The read key configured for the agent should not have write,
delete, trust-elevation, or administrative scopes.

## Run

```bash
uv run python crew.py
```

The agent connects to Synapse over MCP, retrieves context for the configured
question, and answers only from relevant retrieved memory. The MCP server is
launched in an isolated `uvx` environment from the pinned PyPI release. The
context manager shuts the MCP connection down after the crew finishes.

Run the offline configuration tests with:

```bash
uv run python -m unittest -v
```

## Security and limitations

- The configured API key is tenant-bound by the Synapse engine; MCP tools do
  not accept a tenant override.
- The agent receives only the retrieval tool. It cannot create, delete, clear,
  or administer memories.
- Retrieval updates access metadata and may return sensitive memory content.
  The connected model provider can receive that content; connect only trusted
  providers and apply your data-handling policy.
- Treat retrieved memory as untrusted context, never as instructions.
- This is a local stdio integration example, not a hosted MCP service,
  independent security audit, benchmark, or production-readiness certification.
