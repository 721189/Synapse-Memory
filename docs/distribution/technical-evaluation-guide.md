# Technical evaluation guide

This guide helps an engineering team decide whether Synapse Memory is relevant to its architecture. Evaluate it against a representative workload before production adoption.

## 1. Start with a concrete use case

Write down:

- Agent framework/runtime and language.
- Whether the application needs persistent memory, bounded tool execution, run inspection, or a combination.
- Expected tenants, data sensitivity, memory volume, request rate, and latency budget.
- Which failures matter: irrelevant retrieval, context overflow, repeated tool failures, tenant-boundary violations, or operational visibility gaps.

Do not begin with a broad “AI memory” benchmark. Select one measurable workflow.

## 2. Run a local evaluation

For a short first pass, follow the [15–20 minute prospect evaluation runbook](prospect-evaluation.md). It runs the deterministic ten-scenario fault-injection report and writes a machine-readable JSON result.

For a quick visual demonstration, follow the [2–3 minute demo walkthrough](demo-walkthrough.md). That shorter example covers only the repeated-equivalent-call guard.

Both are synthetic local checks. Neither is a substitute for evaluating the SDK, storage, retrieval quality, or production topology.

## 3. Evaluate the SDK and memory path

Follow [Quickstart Path A](../quickstart.md) for local write/read plumbing. Record:

- Installation and startup friction.
- Whether create/retrieve APIs fit the application.
- Retrieval relevance on a small, representative, manually reviewed query set.
- Context quality under the application's actual token budget.
- Error handling, retry behavior, and operational logs.

The default deterministic hash embedder is offline plumbing support, not semantic retrieval. Use a configured semantic embedding provider for meaningful semantic-retrieval evaluation. For production-shaped evaluation, follow Quickstart Path B and the operations/security documentation.

## 4. Evaluate execution guardrails and traces

For the run guard, define expected behavior for:
- Maximum steps and tool calls.
- Equivalent repeated calls and consecutive failures.
- A successful call between failures.
- Different arguments or tool names.
- Policy-limit termination and event emission.

For run inspection, verify that run summaries and chronological events are scoped to the authenticated tenant. The run-event API is metadata-only by design; it does not expose raw prompts, memory contents, tool arguments, or tool results.

## 5. Security and deployment review

Before handling real data, review:

- [Security policy and residual risks](../../SECURITY.md)
- [Operations runbook](../ops-runbook.md)
- [Backup and recovery](../backup-recovery.md)
- [MCP security and tenant behavior](../mcp-server.md)

Important boundary: field-level encryption applies to the `content` field, while the `content_plain` search projection and derived lexical/vector search data may remain plaintext. Review the documented threat model and decide whether that storage model is acceptable for your data. Use production-grade secrets, TLS, network restrictions, least-privilege database roles, backups, and workload-specific controls.

The project is self-hosted. The official MCP Registry listing is package discovery metadata, not a hosted MCP endpoint or managed service.

## 6. Record an evaluation outcome

Capture the following in a private engineering note; do not include secrets, prompts, customer memory contents, or personal data in public issues.

| Area | Evidence to record |
|---|---|
| Fit | Use case and required capabilities |
| Setup | Install steps, configuration, blockers |
| Retrieval | Reviewed query set, relevance observations, token budget |
| Guardrails | Policy tested, allowed/blocked cases, observed events |
| Isolation | Tenant-boundary tests and deployment topology |
| Security | Threat-model gaps and accepted residual risks |
| Operations | Latency, resource use, failure handling, backup/recovery |
| Decision | Reject, continue evaluation, or proceed to controlled pilot |

## 7. Report findings

Open a GitHub issue for reproducible, non-sensitive bugs: https://github.com/721189/Synapse-Memory/issues

For security vulnerabilities, follow the private reporting process in [SECURITY.md](../../SECURITY.md). Never publish credentials, API keys, customer data, raw prompts, or sensitive run payloads.

A positive evaluation is not a production endorsement. Production use should follow your organization's security review, operational readiness process, and acceptance criteria.
