<!-- mcp-name: io.github.721189/synapse-memory -->

# Synapse Memory Python SDK

> **Install:** `pip install synapse-memory-engine` for the latest published SDK, or pin a specific version for reproducible deployments. The package includes an optional MCP server extra; see the [MCP setup guide](../../docs/mcp-server.md). Current release and licensing history are maintained in the [changelog](../../CHANGELOG.md).

Python distribution for the Synapse Memory engine. The distribution name is `synapse-memory-engine`; the import package is `synapse_memory`.

## Features

- **Encrypted SQLite Storage**: Fernet AES-128-CBC with HMAC-SHA256 authenticated encryption at rest.
- **Dynamic Programming Knapsack Packing**: Exact 0/1 Knapsack optimizer for packing high-relevance memories into strict token envelopes.
- **Ebbinghaus Decay Engine**: Continuous temporal decay with positive/negative reinforcement factors.
- **Semantic Deduplication**: Dual lexical Jaccard and dense cosine similarity detection to prevent node fragmentation.
- **Hybrid Retrieval**: BM25 sparse lexical ranking fused with dense vector embeddings via Reciprocal Rank Fusion (RRF).
- **Framework Integrations**: True drop-in adapters for LangChain (`BaseMemory`) and LlamaIndex (`BaseMemory`).
- **Agent reliability runtime**: Opt-in run budgets, repeated failed-call blocking, versioned event serialization, and persistent tenant-scoped run traces.
- **Opt-in agent run guard**: Bounded steps/tool calls, cooperative deadlines and cancellation, repeated-failure blocking, and privacy-minimized in-memory events.

## Installation

```bash
pip install synapse-memory-engine          # from PyPI
# or, from a checkout of this repository:
pip install -e .
```

## Optional MCP server

Install the MCP extra on Python 3.11 or newer:

```bash
python -m pip install "synapse-memory-engine[mcp]"
```

Connect the adapter to an existing Synapse Engine HTTP API by configuring `SYNAPSE_BASE_URL`, the required `SYNAPSE_API_KEY`, and `SYNAPSE_TENANT_ID`, then run `synapse-mcp` over stdio. This package is a thin local MCP adapter; it does not host the engine or storage. Its six tools provide tenant-scoped memory retrieval, memory creation, memory listing, and metadata-only agent-run inspection.

The API key should use only the scopes needed by the connected tools: `memories:read` for retrieval/listing, `memories:write` for creation, and `agent-runs:read` for run inspection. Retrieval increments access counts for memories included in the returned context to support temporal-decay ranking; this is a metadata-write side effect. Memory creation writes a new memory and always assigns the `unverified` trust level. The MCP adapter does not expose hard-delete, clear, API-key administration, or trust-elevation operations.

See the [MCP server guide](https://github.com/721189/Synapse-Memory/blob/main/docs/mcp-server.md) for client configuration, tool behavior, required scopes, and security limitations. The MCP extra is optional; the core SDK remains compatible with Python 3.10.

## REST client quick start

Use `SynapseClient` when connecting an application to a running Synapse API:

```python
from synapse_memory import SynapseClient, SynapseError

with SynapseClient(
    "http://127.0.0.1:8008",
    api_key="syn_live_your_key",
    tenant_id="your-tenant",
) as client:
    created = client.create_memory("Customer selected the annual plan.", category="fact")
    result = client.retrieve("Which plan did the customer select?")
    print(created.id, result.fused_context)
```

The client automatically retries idempotent `GET`/`HEAD`/`OPTIONS` requests and honours `Retry-After`. It does not automatically replay `POST` requests (including `/query`, which updates access metadata) after an ambiguous failure; callers should reconcile the operation before manually retrying, or provide their own idempotency mechanism.

## Opt-in Python run guard

The runtime only guards tool calls explicitly routed through `SynapseRun`; it does not intercept arbitrary framework calls. Events stay in memory until the application exports or persists them. Event records contain tool names and keyed argument fingerprints, not raw arguments, prompts, tool results, or exception messages.

```python
from synapse_memory import RunPolicy, SynapseRun

policy = RunPolicy(
    max_steps=12,
    max_tool_calls=8,
    timeout_seconds=30,
    max_repeated_failures=2,
)

with SynapseRun(policy=policy) as run:
    customer = run.call_tool(
        "lookup_customer",
        {"customer_id": "cust_123"},
        lookup_customer,  # callable accepts arguments as keyword arguments
    )
    run.record_step()  # account for non-tool work
    print(customer)

# Inspect metadata-only events after the context exits.
for event in run.events:
    print(event.event_type.value, event.reason, event.tool_fingerprint)
```

Cancellation is also cooperative and thread-safe. Call `run.cancel()` from an operator/control thread; it returns `True` only when it accepts the first request while the run is active. Guarded tool admission checks for cancellation immediately before execution, and guarded calls check again after execution. A long-running tool should call `run.checkpoint()` between bounded units of work so it can stop promptly. Synapse cannot forcibly terminate an already-running synchronous callable or undo side effects it has already performed. If cancellation is accepted before a limit transition, cancellation wins and the run records `run.cancelled` with an `aborted` status.

```python
def process_batches():
    for batch in batches:
        run.checkpoint()  # observe cancellation between bounded operations
        process_batch(batch)

with SynapseRun(policy=policy) as run:
    run.call_tool("process_batches", {}, lambda: process_batches())
    # A separate control thread may call run.cancel() while this context is active.
```

Limits are checked before admitting each step/tool call. The deadline is cooperative: a synchronous tool already in progress cannot be forcibly interrupted. A run guard is not a sandbox, does not authorize tools, does not intercept unwrapped calls, or enforce provider token/cost budgets. Repeated-call blocking applies after the configured number of consecutive failures for the same tool and equivalent JSON arguments; a successful call resets that failure count.

Use `call_tool_with_retry(..., retry_safe=True)` only when the operation is idempotent or protected by a downstream idempotency key. Transient exception types and the maximum attempt count are bounded; each attempt consumes the normal run budgets. Non-idempotent calls default to one attempt and record when replay is blocked. Use `call_tool_verified(..., postcondition=...)` when a successful tool response must be checked against an independent, externally observable condition. A failed postcondition emits a verification-failed event and raises `PostconditionFailed`; verifier output and tool results are never added to traces.

## Persistent run traces and retrieval provenance

Trace persistence is an explicit opt-in operation. The event contract is versioned (schema_version=1) and records only run lifecycle metadata, tool name/status, a per-run keyed argument fingerprint, typed failure reasons, and retrieval evidence. It does not record prompts, raw tool arguments, tool results, memory content, or the retrieval query. Retrieval evidence must be supplied by the application from its own retrieval/packing pipeline; Synapse does not silently instrument arbitrary framework calls or automatically attach every /query response to a run.

To upload a completed SynapseRun, use a key with the `agent-runs:write` scope. Listing/reading traces requires `agent-runs:read`; deletion requires `agent-runs:delete`.

~~~python
from synapse_memory import RunPolicy, SynapseClient, SynapseRun

with SynapseRun(policy=RunPolicy(max_steps=12, max_tool_calls=8)) as run:
    # The app can query Synapse or another retriever here.
    candidates = [
        {"id": "memory_01", "relevance_score": 0.91, "token_cost": 18},
        {"id": "memory_02", "relevance_score": 0.43, "token_cost": 16},
    ]
    packed_ids = ["memory_01"]
    run.record_memory_retrieval(candidates, packed_memory_ids=packed_ids)
    answer = run.call_tool("lookup_customer", {"customer_id": "cust_123"}, lookup_customer)

with SynapseClient(
    "https://your-synapse-api",
    api_key="syn_live_your_key",
    tenant_id="your-tenant",
) as client:
    receipt = client.upload_agent_run(run)
    print(receipt["events_inserted"], receipt["events_deduplicated"])
~~~

The client uploads the run's ordered events after the run ends. Stable event IDs make retrying a partially completed upload idempotent. Event records are tenant-bound by the authenticated API key; a caller-supplied tenant field in an event is rejected. Available endpoints are documented in the API contract (../../docs/api-reference.md). Each tenant can list and delete only its own trace records; event pages are bounded and ordered by sequence number.

This first persistence layer is not yet a live streaming sink, a full observability dashboard, an outcome verifier, or a retention scheduler. Deployments must apply migrations through the schema version required by the exact application build (v26 for this unpublished candidate) before starting a PostgreSQL least-privilege runtime role. Use the API's deletion endpoint or a separately configured retention job to remove stored runs.

## Subject-scoped erasure and signed receipts (opt-in)

The SDK supports subject association and deletion for deployments that have
configured the server-side subject-reference keyring, stable tombstone key,
and Ed25519 receipt signer. Associate each in-scope memory with the same opaque
application subject identifier:

```python
client.create_memory("A memory", subject_id="customer-record-opaque-id")
client.retrieve("What do we know?", subject_id="customer-record-opaque-id")
receipt_result = client.erase_subject("customer-record-opaque-id")
```

The API deletion endpoint requires the `memories:delete` scope. Save the
returned signed receipt and verify it offline with the
`synapse-memory-verify-erasure-receipt` command and the separately distributed
Ed25519 public key. See the
[DPDP erasure operator guide](../../docs/DPDP_ERASURE_RECEIPT.md) for key
generation, strict attribution, forward-only migrations through v26, PostgreSQL role grants,
receipt-chain verification, and coverage limits.

This is opt-in technical infrastructure, not a legal certification. The
receipt authenticates the recorded operation; it does not prove erasure from
backups, replicas, WAL/PITR archives, external processors, logs, model weights,
infrastructure snapshots, or physical media. Legacy rows without subject
attribution are not covered. Tombstones and receipt subject references remain
pseudonymous data, and v0 does not implement a retention/purge workflow.

## Testing

From the repository root:

```bash
pip install -e "sdk/python[pgvector,langchain,llamaindex,dev]"
PYTHONPATH=sdk/python pytest sdk/python/tests -v
```

Database-gated tests require a disposable PostgreSQL/pgvector database and explicitly documented environment flags. Passing the offline suite alone is not production verification.


## License

The Synapse Memory SDK source in this distribution is licensed under the
[Apache License, Version 2.0](LICENSE). This permits use, modification, and
redistribution subject to the license conditions. Third-party dependencies
remain under their respective licenses. The Synapse name and logos are not
licensed by the Apache 2.0 grant; see the repository
[trademark policy](https://github.com/721189/Synapse-Memory/blob/main/TRADEMARKS.md).
