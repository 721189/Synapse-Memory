# 1.5.3 Candidate — Privacy Data-Flow and Retention Review

**Status:** Internal technical review for PR #155. This is not a legal opinion, independent privacy assessment, data-protection impact assessment, or declaration of compliance.

**Review basis:** source at the 1.5.3 integration candidate branch, including the subject-erasure service, FastAPI routes, embedding providers, run-trace store, authentication audit handling, MCP adapter, and DPDP erasure coverage matrix.

## 1. Data inventory and processing surfaces

| Data class | Processing / storage observed in the candidate | Erasure and retention position |
|---|---|---|
| External `subject_id` | Accepted at trusted API/SDK boundaries for attributed ingestion, retrieval, and erasure. It is used to derive tenant-scoped references; the subject ID itself is not included in the signed receipt schema or memory row. | The engine's receipt does not contain the raw subject ID. Controllers must still ensure request-body logging, reverse-proxy diagnostics, traces, and client telemetry do not persist it unintentionally. |
| `subject_ref` | Versioned tenant-scoped HMAC reference stored with attributed memories and represented in retrieval evidence. | Pseudonymous, not anonymous. It is scrubbed from the configured memory/trace targets, but retained in the receipt for linkage and must have an approved retention basis and duration. |
| `tombstone_ref` | Stable tenant-scoped HMAC reference used to prevent re-ingestion after a completed erasure. | Retained in the append-only tombstone ledger; not removed by subject erasure. Treat as pseudonymous data. |
| Memory content | Stored in encrypted `content` plus a plaintext search projection (`content_plain`); embeddings and search derivatives are stored for retrieval. | Configured-store deletion removes the memory row and its row-local projections. Database dumps, backups, WAL/PITR, replicas and physical storage remnants are not purged by this workflow. Volume/database encryption and backup retention remain operator controls. |
| Embedding input | The configured provider processes memory content during ingestion and query text during retrieval. Deterministic hashing and SentenceTransformer providers run locally; Gemini and OpenAI providers send text in HTTPS request bodies to their respective APIs. | External provider-side retention, abuse monitoring, model-provider access, region/transfer terms and deletion are outside the Synapse database transaction. Obtain current provider terms and contractual review before sending personal data. |
| Embedding cache | The 1.5.3 candidate removes the built-in plaintext-keyed LRU cache from `EmbeddingManager`; regression coverage verifies that repeated text is not cached by that manager. | This protection applies only after every worker has upgraded and restarted. It does not invalidate old process memory before restart or clear provider, proxy, client, operating-system, or custom caches. |
| Agent-run trace | Built-in event records are metadata-only. Retrieval evidence can contain memory IDs, pseudonymous subject references, lineage references, source identifiers, timestamps and retrieval scores. Raw prompts, memory content and tool payloads are not intended to be persisted in the trace event schema. | The erasure transaction scrubs matching evidence and lineage references and performs a same-transaction post-check. Legacy records that cannot be attributed fail closed rather than being guessed. |
| Authentication/security audit | Structured rows can include key ID, tenant, route, action, outcome, client IP and limited safe metadata. Subject-erasure audit metadata is restricted to the receipt hash. | Runtime privileges restrict direct mutation. In fail-closed mode, each emitted auth/access audit row is committed before the call is acknowledged; if persistence fails, the event remains in an in-process retry buffer and can still be lost if the process terminates before a successful retry. Non-fail-closed mode retains buffered, best-effort behavior. API-key lifecycle audit rows are committed transactionally with their key operation, and the signed erasure receipt has its own transaction path. Audit retention/pruning must be configured and approved. |
| Retrieval/MCP output | Retrieval responses include fused memory content and selected memory nodes. The MCP adapter returns tool output to its configured MCP host/client. | The controller must account for disclosure to the calling application, MCP host and any downstream model/provider. Deleting Synapse rows does not retract copies already returned to a client or model context. |
| Backups and external systems | Database backups, WAL/PITR archives, replicas, application/proxy logs, analytics, external vector stores, customer caches, processors and model weights can exist outside the configured store. | Explicitly outside DPDP Erasure v0. Each controller must inventory these systems and implement its own retention/deletion workflow and evidence. |

## 2. Implemented technical safeguards

- PostgreSQL tenant tables use forced row-level security with a database verifier for transaction-bound signed tenant context. Runtime roles cannot read the private HMAC key.
- Memory content encryption is not equivalent to encryption of every searchable derivative: the plaintext projection, vectors and database dumps require database and volume access controls.
- Subject erasure validates stable tenant and subject-key bindings, coordinates with subject-attributed writers and trace writers, deletes in-scope memories, scrubs trace evidence and lineage, and verifies zero matching rows/evidence before creating a `COMPLETED` receipt.
- The signed receipt is committed in the same transaction as the deletion and tombstone. A valid Ed25519 signature authenticates the receipt payload; it does not independently prove deletion from backups, external processors, client systems, model weights or physical media.
- A `COMPLETED` result is limited to the configured memory store and built-in trace evidence. Unsupported or unverifiable targets must not be represented as completed.
- The built-in embedding cache removal is a 1.5.3 candidate change; all running workers must be upgraded and restarted before relying on it.

## 3. Conditions for a controller's deployment review

Before using this feature for a production data-subject workflow, the controller should document and verify:

1. **Attribution coverage:** set `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION=true` where all newly ingested data must be attributable. Identify and remediate legacy unclassified rows and custom ingestion writers. Without complete attribution, a subject request cannot discover every record.
2. **Processor inventory:** identify which embedding provider is active. For Gemini/OpenAI, review the provider's current data-processing terms, processing region, retention, training/abuse-monitoring settings, subprocessors, transfer mechanism and deletion process. Do not assume that an API request is covered by Synapse's erasure receipt.
3. **Data-location inventory:** map database, plaintext projections, vector indexes, caches, replicas, backups, WAL/PITR, logs, monitoring, analytics, MCP hosts, client applications and any custom storage.
4. **Retention policy:** approve time limits and deletion procedures for receipts, `subject_ref`, tombstones, authentication audit rows, backups, replicas and operational logs. The receipt/tombstone ledgers are append-only in this candidate and have no general automated expiry workflow.
5. **Key lifecycle:** maintain recoverable, separately protected encryption, subject-reference, stable tombstone, tenant-context HMAC and Ed25519 signing/verification keys. Document owners, access, rotation, backup and recovery tests.
6. **Log minimisation:** ensure API gateways, reverse proxies, WAFs and application diagnostics do not capture subject request bodies, memory content, prompts, API credentials or provider payloads. Review client-IP retention and access.
7. **Downstream disclosure:** define who receives memory content in retrieval responses and MCP tool results, and how the controller handles copies in downstream context windows, logs, caches and model-provider systems.
8. **Operational tests:** run subject-erasure, key-rotation, backup/restore and fail-closed tests with synthetic data against the deployed topology, not only unit tests. Verify all replicas and worker processes have the same code and key configuration.

## 4. External privacy/legal acceptance required

A qualified privacy professional or counsel, acting with the relevant data controller, must determine at least:

- controller/processor roles and contractual allocation of responsibilities;
- the applicable lawful basis, notice/consent requirements, purpose limitation and data minimisation;
- treatment of pseudonymous identifiers, memory content, telemetry and security logs;
- processor contracts, subprocessors, cross-border transfers and provider-specific retention;
- retention basis and duration for receipts and tombstones that intentionally survive erasure;
- treatment of backups, replicas, logs, model-provider records and any data that cannot be erased immediately;
- applicable data-subject request handling, response timelines, exception handling and evidence requirements;
- whether additional assessments, policies, notices, security measures or organisational controls are required.

**Acceptance status: NOT PROVIDED.** This repository review supplies technical facts and outstanding questions only. It does not establish legal compliance with the DPDP Act or any other privacy regime.

## 5. Release disposition

The built-in plaintext-keyed embedding cache issue found during this review was removed and a regression test was added. The release must still preserve the exclusions above, ensure all workers restart onto the fixed candidate, and obtain independent privacy/legal acceptance before any compliance or production-readiness claim is made.
