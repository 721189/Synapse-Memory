# Synapse Memory documentation

**Current published SDK:** synapse-memory-engine==1.5.2 on PyPI (published
2026-12-07 under Apache 2.0). The MCP server is published to the official
registry as io.github.721189/synapse-memory, version 1.5.2.

> The older 1.4.0 package artifact retains the distribution terms it had
> when published. The Apache 2.0 license for later source and releases does not
> retroactively change that artifact. See the [licensing policy](licensing.md).

## Start here

- [Local quickstart](quickstart.md) — install the published SDK and verify a
  local write/retrieve cycle using SQLite.
- [Reproducible agent reliability demo](../examples/agent_reliability_demo.py)
  — run a deterministic tool-failure example without a database or API key.
- [MCP server setup](mcp-server.md) — install and configure the stdio adapter.
- [API reference](api-reference.md) — routes, request/response contracts, and
  authorization scopes.

## Operations and trust boundaries

- [Security policy](../SECURITY.md)
- [Operations runbook](ops-runbook.md)
- [Backup and recovery](backup-recovery.md)
- [DPDP Erasure v0 operator guide](DPDP_ERASURE_RECEIPT.md)
- [DPDP Erasure v0 deletion coverage matrix](DPDP_ERASURE_COVERAGE.md)
- [Erasure evidence and tombstone retention framework](ERASURE_EVIDENCE_RETENTION_FRAMEWORK.md)
- [Production hardening baseline](production-hardening-baseline.md)
- [Licensing policy](licensing.md)

## Product validation

- [Agent reliability product roadmap](agent-reliability-product-roadmap.md)
- [Customer discovery interview kit](customer-discovery/phase-0-interview-kit.md)
- [Design-partner pilot runbook](design-partner-pilot-runbook.md)
- [Fault-injection evidence and limitations](agent-reliability-fault-injection.md)

Publication, passing CI, and synthetic tests are not independent production
sign-off, customer-workload validation, or a security certification. Evaluate
the documented deployment and data-handling requirements against your own
workload before using real data.

- [Erasure evidence retention decision memo](ERASURE_RETENTION_DECISION_MEMO.md) — controller/privacy/legal decision record for receipts, tombstones, keys, backups and audit logs.
