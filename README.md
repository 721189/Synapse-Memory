# Synapse Memory

<div align="center">

**Self-hostable, tenant-aware memory infrastructure for AI applications.**

Field-level encryption on `content` at rest (the `content_plain` search projection is plaintext â€” see [SECURITY.md](SECURITY.md)) Â· Hybrid retrieval (BM25 + pgvector HNSW + RRF) Â· Token-budgeted context packing (0/1 Knapsack DP)
Database-level tenant isolation (PostgreSQL RLS) Â· Fail-closed paths are covered by tests Â· PyPI SDK 1.5.2 published under Apache 2.0; 1.4.0 retains its original proprietary terms. Current `main` includes changes made after the 1.5.2 wheel was published.

[![XERJ Corpus Hub contributor](https://hub.xerj.org/contributors/721189/badge.svg)](https://hub.xerj.org/contributors/721189)
[![CI/CD Pipeline](https://github.com/721189/Synapse-Memory/actions/workflows/ci.yml/badge.svg)](https://github.com/721189/Synapse-Memory/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/synapse-memory-engine?color=brightgreen)](https://pypi.org/project/synapse-memory-engine/)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue.svg)](https://www.python.org/)
[![Node.js](https://img.shields.io/badge/node-20.19%2B-green.svg)](https://nodejs.org/)
[![PostgreSQL](https://img.shields.io/badge/postgres-16%20%2B%20pgvector%20HNSW-336791.svg)](https://github.com/pgvector/pgvector)
[![Tests](https://img.shields.io/badge/tests-unit%20%2B%20integration-blue.svg)](sdk/python/tests)
[![Security checks](https://img.shields.io/badge/security-checks%20in%20CI-blue.svg)](SECURITY.md)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

</div>

---

## Table of Contents

- [1. Executive Summary](#1-executive-summary)
- [2. The Problem](#2-the-problem)
- [3. Architecture](#3-architecture)
  - [3.1 System Topology](#31-system-topology)
  - [3.2 Ingestion Pipeline](#32-ingestion-pipeline)
  - [3.3 Retrieval Pipeline](#33-retrieval-pipeline)
  - [3.4 Deployment Topologies](#34-deployment-topologies)
  - [3.5 Fail-Closed Request Lifecycle](#35-fail-closed-request-lifecycle)
- [4. Core Engines](#4-core-engines)
- [5. Feature Matrix](#5-feature-matrix)
- [6. Quick Start](#6-quick-start)
- [7. Deployment](#7-deployment)
- [8. Configuration Reference](#8-configuration-reference)
- [9. HTTP API Overview](#9-http-api-overview)
- [10. SDK & Framework Integrations](#10-sdk--framework-integrations)
- [11. Security Model](#11-security-model)
- [12. Observability](#12-observability)
- [13. Testing & Quality Gates](#13-testing--quality-gates)
- [14. Performance Baseline](#14-performance-baseline)
- [15. Operations](#15-operations)
- [16. Documentation Index](#16-documentation-index)
- [17. Repository Structure](#17-repository-structure)
- [18. Release History](#18-release-history)
- [19. Contributing](#19-contributing)
- [20. License](#20-license)

---

## 1. Executive Summary

**Synapse Memory** is a persistent, encrypted, multi-tenant memory layer that addresses the
statelessness of LLM APIs. It ingests text, embeds it, deduplicates it, stores it encrypted, and later
returns **only the most relevant context that fits a finite token budget** â€” fused across lexical and
dense retrieval, decayed by recency and usage, and packed by dynamic programming instead of naive
truncation.

**Version boundary:** the latest published Python SDK is v1.5.2; the HTTP API compatibility
track is v1; the default container image track remains v1.3.1. The current source tree may contain
changes made after the published SDK artifact.

| | |
|---|---|
| **Status** | SDK 1.5.2 was published to PyPI on 2026-12-07, and the official MCP Registry publisher workflow completed successfully for `io.github.721189/synapse-memory` version 1.5.2. The older 1.4.0 artifact retains its original proprietary terms. Publication and green CI are not independent production sign-off: workload-specific validation, an independent security review, and customer usage remain outstanding. |
| **Surfaces** | HTTP engine (FastAPI, `:8008`) · Node gateway + React dashboard (`:3000`) · Python SDK (`synapse-memory-engine` 1.5.2 on PyPI) · MCP server (`synapse-mcp` / `synapse-memory-engine`) |
| **Storage** | PostgreSQL 16 + pgvector HNSW (production) Â· SQLite (single-node dev) â€” both with Fernet field encryption |
| **Integrations** | LangChain Â· LlamaIndex Â· raw HTTP (any language) |
| **Deployment** | Docker Compose (5 services: gateway, engine, one-shot DB provisioner, PostgreSQL, Redis) Â· Kubernetes Helm chart (split engine/gateway + HPA) Â· bare `uvicorn` |
| **Guarantees** | Database-level tenant isolation (RLS) Â· fail-closed (no silent fallbacks) Â· least-privilege DB roles Â· SHA-pinned CI |
| **Quality gates** | flake8 Â· mypy type checks Â· bandit Â· Trivy (CRITICAL,HIGH) Â· TruffleHog Â· pytest unit, contract, security and integration suites Â· live pgvector integration suite |

---

## 2. The Problem

Every `POST /v1/chat/completions` call is independent. The model has no memory of prior interactions,
and applications that bolt on naive "chat history" hit five hard failure modes:

| # | Requirement | Naive approach fails becauseâ€¦ | Synapse Memory solution |
|---|---|---|---|
| 1 | **Retrieve relevant context at scale** | Brute-force similarity scan degrades linearly; keyword-only search misses semantic matches | Hybrid search: BM25 (PostgreSQL FTS) + HNSW vector index in parallel, fused with Reciprocal Rank Fusion (k=60) |
| 2 | **Fit context into a finite window** | Naive truncation drops the most valuable facts for the current prompt | 0/1 Knapsack DP packs memories by `value = relevance Ã— 1000`, `weight = token_cost` â€” O(nÂ·budget) |
| 3 | **Manage memory lifecycle** | Stale facts never die; duplicates accumulate; confidence never evolves | Ebbinghaus decay `S = R Ã— D` composition, RLAIF feedback multipliers, dual-stage dedup (Jaccard + cosine â‰¥ 0.85) |
| 4 | **Isolate tenants** | API-level `WHERE tenant_id = ?` is one bug away from a cross-tenant data leak | PostgreSQL `FORCE ROW LEVEL SECURITY` keyed on `app.current_tenant` **plus** explicit SQL predicates â€” proven by live least-privilege role tests |
| 5 | **Protect data at rest** | TLS protects transit only; a DB dump or leaked backup exposes everything | Fernet (AES-128-CBC + HMAC-SHA256) field-level encryption on `content`, fail-safe on key loss, keys from env/file/KMS. **Scope:** the `content_plain` search projection (and the tsvector/embedding derivatives built from it) is stored in plaintext so lexical/FTS search works â€” a DB dump or backup therefore still exposes memory text. Rely on DB access controls + volume/backup encryption for that surface, or disable the projection (`SYNAPSE_STORE_SEARCHABLE_PLAINTEXT=false`, lexical search unavailable). Details and residual-risk treatment: [SECURITY.md](SECURITY.md). |

---

## 3. Architecture

### 3.1 System Topology

```mermaid
flowchart TB
    subgraph Clients["Clients"]
        AGENT["Agent / RAG pipeline<br/>(Python SDK, HTTP, LangChain, LlamaIndex)"]
        DASH["React dashboard / playground"]
    end

    subgraph Gateway["Gateway â€” Node 20+ / Express :3000"]
        PROXY["API proxy /api/*"]
        RBACGW["Auth header passthrough<br/>CORS allowlist Â· fail-closed readiness"]
    end

    subgraph Engine["Cognitive Engine â€” Python 3.10+ / FastAPI :8008"]
        AUTH["SecurityManager<br/>SHA-256 keys Â· RBAC scopes Â· audit log"]
        RL["RateLimiter<br/>Redis sliding window / in-process"]
        MM["MemoryManager<br/>validation Â· lifecycle Â· feedback"]
        RET["HybridSearch<br/>BM25 + HNSW + RRF k=60"]
        PACK["KnapsackPacker<br/>0/1 DP O(nÂ·budget)"]
        DECAY["DecayEngine<br/>S = R x D Â· RLAIF"]
        DEDUP["Deduplicator<br/>Jaccard + cosine >= 0.85"]
        ENC["Fernet field encryption<br/>AES-128-CBC + HMAC-SHA256"]
        METRICS["/metrics /liveness /readiness /health"]
    end

    subgraph Data["State"]
        PG[("PostgreSQL 16 + pgvector<br/>HNSW index Â· RLS Â· content_plain")]
        SQLITE[("SQLite â€” dev only")]
        REDIS[("Redis 7 â€” rate limit<br/>+ query cache (optional)")]
    end

    subgraph LLM["Embedding providers"]
        LOCAL["all-MiniLM-L6-v2 (384-d)"]
        OPENAI["OpenAI"]
        GEMINI["Gemini"]
    end

    DASH --> PROXY
    AGENT -->|"HTTP + X-Synapse-API-Key"| PROXY
    PROXY --> RBACGW
    RBACGW --> AUTH
    AUTH --> RL --> MM
    MM --> RET
    RET --> PACK --> DECAY
    MM --> DEDUP --> ENC
    ENC --> PG
    MM --> SQLITE
    RL -.-> REDIS
    RET --> LOCAL
    RET --> OPENAI
    RET --> GEMINI

    style Engine fill:#1e1b4b,stroke:#6366f1,color:#fff
    style Data fill:#312e81,stroke:#818cf8,color:#fff
    style Gateway fill:#064e3b,stroke:#34d399,color:#fff
```

### 3.2 Ingestion Pipeline

```mermaid
sequenceDiagram
    participant App as Application
    participant GW as Gateway :3000
    participant API as Engine :8008
    participant DB as Encrypted Store (pgvector)

    App->>GW: POST /api/memories/create {content, category}
    GW->>API: proxied POST /ingest (+ X-Synapse-API-Key)
    API->>API: Auth: SHA-256 key hash, scope memories:write, tenant bind
    API->>API: Rate limit (Redis sorted-set sliding window, 120 req/min)
    API->>API: Validate (Pydantic strict limits, content <= 32000 chars)
    API->>API: Embed (384-d MiniLM or provider-specific)
    API->>API: Encrypt content with Fernet (content_plain search projection)
    API->>API: Dedup: Jaccard token screen then cosine verify (>= 0.85)
    alt Duplicate found
        API->>API: MERGE (confidence update, supersede chain)
    else New memory
        API->>DB: INSERT (ciphertext + embedding + tsvector)
        DB-->>DB: RLS check via app.current_tenant
    end
    API-->>GW: {success: true, data: {id, status, token_cost}, request_id}
    GW-->>App: 201 Created
```

### 3.3 Retrieval Pipeline

```mermaid
sequenceDiagram
    participant App as Application
    participant API as Engine :8008
    participant DB as pgvector (HNSW + FTS)

    App->>API: POST /query {prompt, max_token_budget: 1500}
    API->>API: Auth + tenant bind + rate limit
    par Dense channel
        API->>DB: embedding <=> query (HNSW, top-100)
        DB-->>API: ranked vector hits
    and Lexical channel
        API->>DB: search_vector @@ plainto_tsquery (BM25, top-100)
        DB-->>API: ranked keyword hits
    end
    API->>API: Dedup by id across pools
    API->>API: RRF fusion k=60: COALESCE score = sum 1/(k+rank)
    API->>API: Temporal decay: relevance x e^(-t/S), S = R x D
    API->>API: Feedback multiplier (RLAIF confidence)
    API->>API: Knapsack DP: max sum(value) s.t. sum(weight) <= budget
    API-->>App: {fused_context, injected_nodes, retrieval_score, decay_multiplier}
    Note over API,DB: Every row pre-filtered by RLS + explicit tenant_id predicate
```

### 3.4 Deployment Topologies

```mermaid
flowchart LR
    subgraph DEV["Development â€” single node"]
        E1["Engine (SQLite)"]
        G1["Gateway"]
        G1 --> E1
    end

    subgraph PROD["Production â€” split images, external state"]
        direction TB
        LB["Load balancer / Ingress"]
        G2["Gateway Deployment xN (HPA 3-15)"]
        E2["Engine Deployment xN (HPA 3-15)"]
        PGR[("External pgvector PostgreSQL<br/>volume encryption at rest")]
        R2[("Redis â€” distributed rate limit")]
        LB --> G2 --> E2
        E2 --> PGR
        E2 -.-> R2
    end

    DEV -.->|"docker compose up -d"| PROD
```

| Aspect | Dev topology | Production topology |
|---|---|---|
| Images | combined `Dockerfile` (demo only) | split `Dockerfile.engine` + `Dockerfile.gateway` |
| Storage | SQLite file | External pgvector, RLS enforced |
| DB roles | single owner role, `SYNAPSE_APPLY_DB_SCHEMA=true` | migrate-then-run: migration role (DDL) + `synapse_app` runtime role (DML only, `NOBYPASSRLS`) |
| Rate limiting | in-process window | Redis sorted-set window across all replicas |
| Secrets | `.env` file | Kubernetes Secret / KMS / Vault â€” never ConfigMap |
| Demo routes | `ENABLE_DEMO_ROUTES=true` | always `false` |

### 3.5 Fail-Closed Request Lifecycle

```mermaid
flowchart TD
    REQ["Incoming request"] --> AUTH{"API key valid<br/>+ scope + tenant?"}
    AUTH -->|no| GEN403["HTTP 403 generic<br/>'Authentication failed.'<br/>detail to audit log"]
    AUTH -->|yes| RLIM{"Rate limit<br/>120 req/min per IP + X-Synapse-API-Key hash + route<br/>Bearer-only/anonymous: IP bucket"}
    RLIM -->|exceeded| GEN429["HTTP 429 +<br/>synapse_rate_limit_rejections_total"]
    RLIM -->|ok| DB{"Database reachable?"}
    DB -->|no| GEN503["HTTP 503 â€” never fake success<br/>/liveness OK, /readiness 503"]
    DB -->|yes| SCHEMA{"SYNAPSE_APPLY_DB_SCHEMA=false<br/>and schema missing?"}
    SCHEMA -->|yes| REFUSE["Refuse to start<br/>no silent in-memory fallback"]
    SCHEMA -->|no| OK["Process request<br/>{success: true, data, request_id}"]

    style GEN403 fill:#7f1d1d,color:#fff
    style GEN429 fill:#78350f,color:#fff
    style GEN503 fill:#7f1d1d,color:#fff
    style REFUSE fill:#7f1d1d,color:#fff
    style OK fill:#14532d,color:#fff
```

---

## 4. Core Engines

| Engine | Algorithm | Complexity | Key parameters & behavior |
|---|---|---|---|
| `HybridSearch` | BM25 (PostgreSQL FTS) + cosine (HNSW approximate nearest-neighbor) fused by Reciprocal Rank Fusion | Index-assisted; workload/selectivity dependent | k=60; `COALESCE`-safe per-channel scores; top-100 per pool, dedup by id before fusion |
| `KnapsackPacker` | 0/1 dynamic programming with greedy fallback | O(n Â· budget) | `value = relevance Ã— 1000`, `weight = token_cost`; greedy kicks in when `n Ã— budget > 2M`; hard cap `max_token_budget â‰¤ 8000` |
| `DecayEngine` | Ebbinghaus forgetting curve Ã— usage strength | O(1) per node | `relevance Ã— e^(âˆ’t/S)` with **`S = R Ã— D` composition** (retention Ã— access); `S = 86400 Ã— (1 + access_count Ã— 0.45)`; floor at 0.10; RLAIF feedback adjusts confidence |
| `Deduplicator` | Two-stage: lexical screen â†’ dense verify | O(n) per insert | Jaccard token overlap prefilter, cosine â‰¥ 0.85 confirms; merges confidence + supersede chain instead of discarding |
| `SecurityManager` | SHA-256 key hashing + Fernet + scope RBAC | O(1) per request | Keys hashed at rest; scopes include `memories:read/write/delete/trust`, `agent-runs:read/write/delete`, and `admin`; tenant is resolved from the authenticated principal; a tenant-bound key may only assert its own tenant via `X-Tenant-ID`, while only `platform_admin` may explicitly select another tenant; security audit events are buffered (see `SECURITY.md` for durability limits) |
| `RateLimiter` | Redis sorted-set sliding window (Lua) / in-process fallback | O(log n) | 120 req/min per client IP + truncated `X-Synapse-API-Key` hash + route bucket (tunable); bearer-only/anonymous callers use IP alone; all agent-run paths share one bucket; Redis outage degrades to per-replica windows |
| `ThreadedConnectionPool` | Thread-safe pool with acquire timeout | O(1) | Rollback-on-return (no transaction leakage); `pool_stats()` exported to `/metrics`; ThreadedConnectionPool for multi-worker safety |
| `PGVectorMemoryStore` | pgvector + HNSW + `FORCE ROW LEVEL SECURITY` | index-assisted | Explicit `tenant_id` predicate **in addition to** RLS; fail-closed on errors; migrate-then-run aware (`apply_schema=False`) |
| `SQLiteMemoryStore` | File-backed SQLite | O(n) | Single-node development only; app-level tenant scoping; same encryption and dedup contracts |

**Formulas at a glance**

```
RRF score       = Î£  1 / (60 + rank_channel)          over available channels (COALESCE-safe)
Decay           = relevance Ã— e^(âˆ’t / S),  S = R Ã— D
Confidence'     = confidence Ã— feedback_multiplier      (RLAIF, clamped)
Pack objective  = max Î£ value(m)  s.t.  Î£ token_cost(m) â‰¤ budget,  m âˆˆ candidates
Dedup merge     = Jaccard â‰¥ threshold  AND  cosine â‰¥ 0.85  â†’  merge (confidence â†‘, supersede)
```

---

## 5. Feature Matrix

| Category | Capability | Status |
|---|---|---|
| **Retrieval** | Hybrid BM25 + HNSW dense search with RRF fusion (k=60) | âœ… |
| | Token-budgeted context packing via 0/1 Knapsack DP (greedy fallback) | âœ… |
| | Temporal decay `S = R Ã— D` composition preserved through `/query` | âœ… |
| | RLAIF feedback loop (`POST /feedback` adjusts confidence) | âœ… |
| | Dual-stage semantic deduplication with merge/supersede | âœ… |
| **Security** | Fernet field-level encryption (AES-128-CBC + HMAC-SHA256) on `content` | âœ… |
| | SHA-256 hashed API keys, scope RBAC, generic auth errors (no reason leakage) | âœ… |
| | PostgreSQL `FORCE ROW LEVEL SECURITY` + explicit tenant predicates | âœ… |
| | Least-privilege DB roles (DML-only runtime role, `NOBYPASSRLS`, verified in CI) | âœ… |
| | Best-effort regex-v2 PII pattern masking (emails, phones, SSNs, cards, `sk-*` keys, Aadhaar, PAN); not full DLP | âœ… |
| | GDPR right-to-erasure (`/api/security/gdpr-delete` returns `deleted_count`; audit event buffered by default) | âœ… |
| | Distributed rate limiting (Redis) + audit log export (SIEM-ready) | âœ… |
| **Reliability** | Fail-closed: 503 on DB outage, refuse-to-start on missing schema | âœ… |
| | Liveness vs readiness probes (DB-independent vs DB-backed) | âœ… |
| | Thread-safe connection pool, rollback-on-return, pool metrics | âœ… |
| | Idempotent forward-only migrations (current schema v7), backup/restore drill | âœ… |
| | Load/resilience suite (concurrency, outages, restarts, bursts) | âœ… |
| **Operations** | Live Prometheus `/metrics` (requests, p50/p95, auth, pool, packing) | âœ… |
| | Split Docker images + Trivy scanning; Helm chart with HPA + Ingress | âœ… |
| | Compose health gating; ops runbook; branch-protection spec | âœ… |
| **Ecosystem** | Python SDK `SynapseClient` (typed, retries, envelope-aware) | âœ… |
| | LangChain & LlamaIndex integrations | âœ… |
| | React dashboard (retrieval, decay, knapsack, security, graph tabs) | âœ… |
| | Docker Compose (5 services: gateway, engine, one-shot DB provisioner, PostgreSQL, Redis) + Kubernetes Helm chart | âœ… |

---

## 6. Quick Start

### 6.1 Fastest local start (SQLite, no external services)

This path is for evaluating the API on your own machine. It uses SQLite and the
built-in deterministic hash embedder so you do not need PostgreSQL, an API key,
or an embedding-provider account. **The hash embedder is not semantic**; use a
real embedding provider for meaningful semantic retrieval and do not use this
configuration as a production deployment.

Create a virtual environment and install the published SDK (which also includes
the FastAPI engine):

```bash
python -m venv .venv
# macOS/Linux:
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install synapse-memory-engine
```

Start the engine in terminal 1:

```bash
export SYNAPSE_STORAGE_BACKEND=sqlite
export SYNAPSE_SQLITE_DB_PATH=./synapse_memory.db
python -m uvicorn synapse_memory.api.fastapi_server:app --host 127.0.0.1 --port 8008
```

On Windows PowerShell, set the two variables with `$env:SYNAPSE_STORAGE_BACKEND="sqlite"`
and `$env:SYNAPSE_SQLITE_DB_PATH="./synapse_memory.db"` before running Uvicorn.

In terminal 2, with the same virtual environment active, save this as
`quickstart.py` and run `python quickstart.py`:

```python
from synapse_memory import SynapseClient

with SynapseClient("http://127.0.0.1:8008", tenant_id="local-dev") as client:
    saved = client.create_memory(
        "The project uses PostgreSQL in production and SQLite for local demos.",
        category="fact",
    )
    print(f"Saved memory: {saved.id} ({saved.status})")

    result = client.retrieve("Which database is used for local demos?")
    print("Retrieved context:")
    print(result.fused_context or "(No context returned; check engine logs.)")
```

The first run may create a local `.synapse_key` file for encryption. Keep that
file safe and stable while the database exists: losing or changing the key can
make existing encrypted content unreadable. Do not commit the key or local
database to source control.

To stop the engine, press `Ctrl+C` in terminal 1. See [the dedicated quickstart](docs/quickstart.md)
for production prerequisites, curl commands, and troubleshooting.

### 6.2 Docker Compose (recommended â€” full production-shaped stack)

```bash
git clone https://github.com/721189/Synapse-Memory.git
cd Synapse-Memory
cp deploy/.env.example deploy/.env

# Generate five distinct secrets for deploy/.env:
python -c "import secrets; print('syn_live_' + secrets.token_hex(24))"           # SYNAPSE_API_KEY
python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"  # SYNAPSE_ENCRYPTION_KEY
python -c "import secrets; print(secrets.token_urlsafe(32))"                     # POSTGRES_PASSWORD (bootstrap superuser)
python -c "import secrets; print(secrets.token_urlsafe(32))"                     # SYNAPSE_ADMIN_DB_PASSWORD (migration role)
python -c "import secrets; print(secrets.token_urlsafe(32))"                     # SYNAPSE_APP_DB_PASSWORD (runtime role)

# In deploy/.env, also set GEMINI_API_KEY if SYNAPSE_EMBEDDING_PROVIDER=gemini
# (the default), or OPENAI_API_KEY if selecting the OpenAI provider.
# Keep all five generated secrets different. Compose fails closed if any
# required value is missing; the API key and encryption key are not passwords
# for the PostgreSQL bootstrap, migration, or runtime database roles.

docker compose --env-file deploy/.env -f deploy/docker-compose.yml up -d
```

**Clean-install path (empty volume).** The engine connects as `synapse_app`, a
least-privilege DML-only runtime role that deliberately **cannot** create the
schema. `docker compose up` therefore runs a one-shot `db-provision` service
first: it creates/repairs the runtime role, applies the schema migrations as the
admin role, and verifies the NON-owner / `NOBYPASSRLS` invariant â€” then exits 0,
at which point the engine starts. No manual SQL step is needed for Compose.

The equivalent manual step for a managed database (or before a Helm install):

```bash
# Bootstrap credentials remain separate from the migration and runtime roles.
export SYNAPSE_BOOTSTRAP_DATABASE_URL="postgresql://postgres:<bootstrap-password>@host:5432/synapse_cognitive"
export SYNAPSE_MIGRATION_DATABASE_URL="postgresql://synapse_admin:<migration-password>@host:5432/synapse_cognitive"
export SYNAPSE_API_KEY="syn_live_your_generated_key"
export SYNAPSE_ENCRYPTION_KEY="your_generated_fernet_key"
export SYNAPSE_ADMIN_DB_PASSWORD="<migration-password>"
export SYNAPSE_APP_DB_PASSWORD="<runtime-password>"
python scripts/provision_db_roles.py \
  --runtime-role synapse_app --admin-role synapse_admin \
  --runtime-password "$SYNAPSE_APP_DB_PASSWORD" \
  --admin-password "$SYNAPSE_ADMIN_DB_PASSWORD" --apply-migrations
```

| Service | Port | Health probe |
|---|---|---|
| `db-provision` (one-shot roles + migrations) | â€” | exits 0 |
| `synapse-memory-engine` (FastAPI) | internal `:8008` | `GET /readiness` |
| `synapse-memory-gateway` (dashboard + proxy) | `:3000` | `GET /api/ready` |
| `postgres-pgvector` (pg16) | internal `:5432` | `pg_isready` |
| `redis-state` (Redis 7) | internal `:6379` | `redis-cli ping` |

All health checks are **gated**: the gateway waits for the engine, the engine
waits for `db-provision` to complete successfully, PostgreSQL and Redis. No
service starts against an unhealthy or unmigrated dependency.

### 6.3 Python SDK (5-minute path)

```bash
pip install "synapse-memory-engine[pgvector]"   # production backend
# or: pip install synapse-memory-engine         # SQLite dev backend only
```

```python
from synapse_memory import SynapseClient, SynapseError

with SynapseClient("http://127.0.0.1:8008",
                   api_key="syn_live_your_key",
                   tenant_id="acme") as client:
    created = client.create_memory(
        "The deploy password rotates every 90 days.", category="fact"
    )
    print(created.id, created.status)

    result = client.retrieve("how often does the deploy password rotate?")
    print(result.fused_context)          # packed context within token budget

    try:
        client.retrieve("")
    except SynapseError as e:
        print("handled:", e, "retryable:", e.retryable)
```

### 6.4 curl

```bash
# Ingest
curl -X POST http://localhost:8008/ingest \
  -H "X-Synapse-API-Key: $SYNAPSE_API_KEY" \
  -H "X-Tenant-ID: acme" \
  -H "Content-Type: application/json" \
  -d '{"content": "User prefers TypeScript for backend", "category": "preference"}'

# Query (token-budgeted packed context)
curl -X POST http://localhost:8008/query \
  -H "X-Synapse-API-Key: $SYNAPSE_API_KEY" \
  -H "X-Tenant-ID: acme" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "What language does the user prefer?", "max_token_budget": 1500}'
```

### 6.5 Local development (SQLite, no dependencies)

```bash
pip install -e "sdk/python[all,dev]"
PYTHONPATH=sdk/python uvicorn synapse_memory.api.fastapi_server:app --port 8008
# Omit DATABASE_URL entirely â†’ SQLite backend, app-level tenant scoping.
```

---

### 6.6 Reproducible agent reliability demo

The SDK also includes a deterministic, local-only example of the opt-in run guard.
It simulates a read-only tool timing out twice, then verifies that an equivalent
third call is blocked before the tool executes. No database, API key, model
provider, or network connection is required.

```bash
python -m pip install "synapse-memory-engine==1.5.2"
python examples/agent_reliability_demo.py
```

Source: [examples/agent_reliability_demo.py](examples/agent_reliability_demo.py).
This demonstrates guard behavior with a synthetic tool; it is not evidence of
real-world agent reliability or a production workload evaluation.

## 7. Deployment

### 7.1 Docker Compose

```bash
docker compose -f deploy/docker-compose.yml up -d          # start
docker compose -f deploy/docker-compose.yml ps             # all services healthy?
curl -s localhost:3000/api/ready; curl -s localhost:8008/readiness
```

Key env vars live in `deploy/.env` (copy from `deploy/.env.example`). Compose requires
five distinct values: `SYNAPSE_API_KEY`, `SYNAPSE_ENCRYPTION_KEY`,
bootstrap-superuser `POSTGRES_PASSWORD`, migration-role `SYNAPSE_ADMIN_DB_PASSWORD`,
and runtime-role `SYNAPSE_APP_DB_PASSWORD`. Also set the API key for the selected
embedding provider (the default is Gemini). These DB credentials must not be reused.

### 7.2 Kubernetes (Helm)

The chart deploys **only** engine + gateway workloads â€” PostgreSQL is a documented *external*
dependency (never installed by the chart).

```bash
# 1. Provision pgvector PostgreSQL (managed service or pgvector/pgvector:pg16)
# 2. Create the credentials Secret (see values.yaml â†’ secrets.existingSecret):
kubectl create secret generic synapse-credentials \
  --from-literal=SYNAPSE_API_KEY=... \
  --from-literal=SYNAPSE_ENCRYPTION_KEY=... \
  --from-literal=SYNAPSE_APP_DB_PASSWORD=... \
  --from-literal=GEMINI_API_KEY=... \
  --from-literal=REDIS_PASSWORD=...
# If using OpenAI embeddings, supply OPENAI_API_KEY instead of GEMINI_API_KEY.
# Do not place bootstrap or migration-role credentials in this application Secret.

# 3. Migrate-then-run (see 7.3), then install:
helm install synapse deploy/helm-chart \
  --set config.nodeEnv=production \
  --set config.dbHost=<pgvector-host> \
  --set config.applyDbSchema=false \
  --set config.dbUser=synapse_app
```

| Helm resource | Detail |
|---|---|
| Deployments | `engine` + `gateway`, split scaling, non-root containers |
| Services | cluster-IP per workload; gateway derives `PYTHON_ENGINE_URL` from the release fullname |
| HPA | `minReplicas 3` / `maxReplicas 15`, CPU+memory 80% |
| Ingress | optional; TLS termination at ingress recommended |
| Secrets | via existing Secret â€” **never** ConfigMap; kubelet `$(VAR)` expansion ordering guarded |
| Chart version | `0.3.0` (app 1.3.1) â€” chart version â‰  app version, see `Chart.yaml` |

### 7.3 Migrate-then-run: least-privilege database roles

```mermaid
sequenceDiagram
    participant Op as Operator
    participant Script as provision_db_roles.py
    participant PG as PostgreSQL
    participant Eng as Engine (synapse_app)

    Op->>Script: DATABASE_URL=<bootstrap admin DSN> run script
    Script->>PG: CREATE synapse_admin (DDL) + synapse_app (DML only)
    Script->>PG: ALTER ROLE synapse_app NOBYPASSRLS NOSUPERUSER NOCREATEDB
    Script->>PG: Verify invariant - exit non-zero if violated
    Op->>PG: Apply schema migration AS synapse_admin (DDL)
    Op->>Script: Re-run script (grants DML on new tables - idempotent)
    Op->>Script: --verify-only (must exit 0)
    Op->>Eng: Start with synapse_app DSN, SYNAPSE_APPLY_DB_SCHEMA=false
    Eng->>PG: SELECT/INSERT/UPDATE/DELETE only - cannot execute DDL
    Eng->>Eng: Refuses to start if schema is missing (fail-closed)
```

```bash
DATABASE_URL=postgresql://<bootstrap-admin>@<host>/<db> python scripts/provision_db_roles.py \
  --runtime-role synapse_app --admin-role synapse_admin \
  --runtime-password "$SYNAPSE_APP_DB_PASSWORD" \
  --admin-password   "$SYNAPSE_ADMIN_DB_PASSWORD"
python scripts/provision_db_roles.py --verify-only   # must exit 0
```

### 7.4 Version compatibility

| Component | Version | Notes |
|---|---|---|
| Python SDK (`synapse-memory-engine`) | **1.5.2 published** | Published 2026-12-07 under Apache 2.0; includes MCP stdio hardening and six tenant-scoped tools. Official MCP Registry publication workflow completed for version 1.5.2. Version 1.4.0 retains its original proprietary terms. |
| HTTP API compat | **v1** | canonical `{success, data, request_id}` envelope; `/api/*` aliases stable |
| Engine / gateway images | **v1.3.1 default image tags** | PyPI publication does not publish container images; Helm defaults remain pinned to the last image tag |
| Helm chart | **0.3.0** (app 1.3.1) | chart version â‰  app version; see `Chart.yaml` |
| Schema | **v7 ledger** | forward-only; v7 adds memory provenance, temporal validity, and retraction metadata |
| Python | 3.10 / 3.11 / 3.12 | CI-tested matrix |
| Node.js | â‰¥ 20.19 (20.x, 22.x in CI) | gateway build matrix |
| PostgreSQL | 16 + pgvector â‰¥ 0.7.0 | Required for halfvec HNSW with 3,072-dimensional Gemini embeddings; also uses `tsvector` and RLS |

---

## 8. Configuration Reference

Single source of truth: [`deploy/.env.example`](deploy/.env.example) (compose) and
[`deploy/helm-chart/values.yaml`](deploy/helm-chart/values.yaml) (Kubernetes).

### Secrets (never commit, never in ConfigMap)

| Variable | Required | Description / generation |
|---|---|---|
| `SYNAPSE_API_KEY` | âœ… | Root API key bootstrapped on first start (hashed at rest). `python -c "import secrets; print('syn_live_'+secrets.token_hex(24))"` |
| `SYNAPSE_ENCRYPTION_KEY` | âœ… | Fernet 32-byte urlsafe-base64 data-at-rest key. `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. In prod source from KMS/Vault |
| `POSTGRES_PASSWORD` | âœ… (Compose) | Bootstrap PostgreSQL superuser password used only to install extensions and provision roles; **not** the API runtime password |
| `SYNAPSE_ADMIN_DB_PASSWORD` | âœ… (Compose/provisioning) | Password for the distinct non-superuser migration role (`SYNAPSE_DB_ADMIN_ROLE`); do not expose to API pods |
| `SYNAPSE_APP_DB_PASSWORD` | âœ… (Compose/Helm runtime) | Password for the DML-only, non-owner runtime role (usually `synapse_app`) used by `DATABASE_URL` |
| `REDIS_PASSWORD` | optional | Redis auth (may be empty) |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` | required for selected provider | Embedding-provider key; default provider is Gemini |

### Storage & schema

| Variable | Default | Description |
|---|---|---|
| `SYNAPSE_STORAGE_BACKEND` | `pgvector` | `pgvector` (team/production) or `sqlite` (single-node dev) |
| `DATABASE_URL` | â€” | pgvector DSN. When set with `SYNAPSE_ALLOW_DB_FALLBACK=false`, outages fail closed |
| `SYNAPSE_SQLITE_DB_PATH` | `/data/synapse_memory.db` | SQLite path (dev only) |
| `SYNAPSE_APPLY_DB_SCHEMA` | `true` | `true` = engine owns DDL (dev); `false` = migrate-then-run least-privilege production mode â€” engine **refuses to start** if schema missing |
| `SYNAPSE_ALLOW_DB_FALLBACK` | `false` | `true` ONLY for local dev â€” silently degrades to in-memory (data loss on restart) |
| `SYNAPSE_APP_DATABASE_URL` | â€” | Runtime-role DSN for provisioned `synapse_app` |

### Networking & gateway

| Variable | Default | Description |
|---|---|---|
| `GATEWAY_PORT` / `ENGINE_PORT` | `3000` / `8008` | Published ports |
| `PYTHON_ENGINE_URL` | `http://127.0.0.1:8008` | Gateway â†’ engine target (Helm derives it from the release fullname) |
| `ALLOWED_ORIGINS` | `http://localhost:3000,...` | Comma-separated CORS allowlist; `ALLOW_ALL_CORS=true` is dev-only |
| `ENABLE_DEMO_ROUTES` | `false` | **Must be false in production** â€” gates simulated demo endpoints |
| `NODE_ENV` | `production` | Runtime mode |

### Limits, rate limiting & tuning

| Variable | Default | Description |
|---|---|---|
| `RATE_LIMIT_PER_MIN` | `120` | Per client IP + truncated `X-Synapse-API-Key` hash + route bucket on memory mutation/heavy-retrieval and all agent-run routes; bearer-only/anonymous callers use IP alone |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Sliding-window length |
| `REDIS_URL` | â€” | When set: distributed Redis sorted-set window across ALL replicas; unset: in-process per replica. Redis outage never fails requests |
| `TOKEN_BUDGET_MAX` | `1500` | Default knapsack budget cap (hard limit 8000) |

### Embeddings (optional)

| Variable | Default | Description |
|---|---|---|
| `SYNAPSE_EMBEDDING_PROVIDER` | unset: dev deterministic; Compose/Helm: `gemini` | `gemini` \| `openai` \| `sentence-transformers`; deterministic/local/hash is development/test only |
| `SYNAPSE_EMBEDDING_MODEL` | `all-MiniLM-L6-v2` | Sentence-transformers model name |
| `SYNAPSE_EMBEDDING_DIMENSION` | provider-dependent | Gemini: 3072; OpenAI text-embedding-3-small: 1536; MiniLM: 384; deterministic: 128. Gemini/OpenAI can request supported output widths; schema and query vectors must match. |

### Database roles (migrate-then-run)

| Variable | Default | Description |
|---|---|---|
| `SYNAPSE_DB_ADMIN_ROLE` | `synapse_admin` | Non-superuser schema-migration role; not used for API traffic |
| `SYNAPSE_DB_RUNTIME_ROLE` | `synapse_app` | DML-only, non-owner API role; must not be superuser or have `BYPASSRLS` |
| `SYNAPSE_BOOTSTRAP_DATABASE_URL` | â€” | Bootstrap/superuser DSN for extension installation and role provisioning only |
| `SYNAPSE_MIGRATION_DATABASE_URL` | â€” | Separate DSN used for schema migrations; must not be the bootstrap role |
| `SYNAPSE_APP_DB_PASSWORD` / `SYNAPSE_ADMIN_DB_PASSWORD` | â€” | Distinct passwords for runtime and migration roles |

---

## 9. HTTP API Overview

Full contract (every route, schema bound, and error code): **[`docs/api-reference.md`](docs/api-reference.md)**.

**Envelope** â€” every response carries a request id for end-to-end tracing (pass `X-Request-ID`):

```json
{"success": true,  "data": {...},           "request_id": "â€¦"}
{"success": false, "error": "â€¦",            "request_id": "â€¦"}
```

**Auth:** `X-Synapse-API-Key: <key>` (or `Authorization: Bearer <key>`) on all endpoints except
unauthenticated probes (`/liveness`, `/readiness`, `/health`, `/metrics`). Optional `X-Tenant-ID`
participates in tenant resolution.

### Canonical vs alias paths

| Canonical path | Aliases | Method |
|---|---|---|
| `/api/memories` | `/api/memories/list` | GET |
| `/api/memories/create` | `/ingest`, `/api/memories/add` | POST |
| `/api/memories/query` | `/query`, `/api/retrieval/knapsack-pack` | POST |
| `/api/security/scrub` | `/api/security/scrub-pii` | POST |

### Permission matrix (summary)

| Scope | Endpoints |
|---|---|
| *(none â€” probes)* | `GET /liveness`, `/readiness`, `/health`, `/metrics` |
| `memories:read` | list, query, scrub |
| `memories:write` | ingest, bulk (â‰¤100 items, 500KB), feedback |
| `memories:delete` | delete, clear, `gdpr-delete` |
| `memories:trust` | assign `medium`, `high`, or `authoritative` provenance; platform-admin-only delegation |
| `admin` | key create/list/revoke/rotate, audit read/export/prune; does not imply `memories:trust` |

### Error taxonomy

| Code | Meaning | Retry? |
|---|---|---|
| 400 | Semantic error (empty content, admin tenant missing) | no |
| 401/403 | Auth failure â€” always generic `"Authentication failed."`; detail in audit log; tenant mismatch = `"Tenant mismatch."` | no |
| 404 | Unknown resource id | no |
| 413 | Bulk payload oversize | no |
| 422 | Pydantic schema violation (field-level detail) | no |
| 429 | Rate limit â€” `"Rate limit exceeded. Retry after 60s."` | yes, after 60s |
| 503 | DB/provider unavailable â€” fail-closed, never fake success | yes, with backoff |

---

## 10. SDK & Framework Integrations

### 10.1 Python client (`SynapseClient`)

Typed, envelope-aware, with retries and `retryable` classification on `SynapseError`.

| Method | Signature | Returns |
|---|---|---|
| `create_memory` | `(content, category="interaction", confidence=0.95)` | `CreateResult(id, status, â€¦)` |
| `retrieve` | `(query, max_tokens=1500)` | `QueryResult(fused_context, injected_nodes, â€¦)` |
| `list_memories` | `(limit=50, offset=0)` | paginated dict |
| `delete_memory` | `(memory_id)` | dict |
| `feedback` | `(memory_id, feedback_type)` | dict (adjusts confidence â†’ decay) |
| `health` / `readiness` | `()` | probe dicts |
| `close()` | context manager (`with` supported) | â€” |

Errors: `SynapseError(message, status=?, retryable=?)` â€” `retryable=True` on 429/5xx so callers can
back off safely; `400`/`403`/`404` are terminal.

```bash
pip install "synapse-memory-engine[all]"   # everything: pgvector, langchain, llamaindex, redis, local models
```

Optional extras: `[pgvector]`, `[local-models]`, `[redis]`, `[mcp]`, `[langchain]`, `[llamaindex]`, `[all]`, `[dev]`.

### 10.2 LangChain

```python
from synapse_memory.integrations.langchain import SynapseLangChainMemory

memory = SynapseLangChainMemory(
    tenant_id="acme", memory_manager=manager, searcher=searcher,
    decay=decay, packer=packer, embedder=embedder,
)
memory.save_context(
    inputs={"input": "Capital of France?"},
    outputs={"output": "Paris"},
)
```

### 10.3 LlamaIndex

```python
from synapse_memory.integrations.llamaindex import SynapseLlamaIndexMemory
# Role is normalized ("memory"/"llm") internally â€” construct with the same
# manager/searcher/decay/packer/embedder wiring as LangChain.
```

### 10.4 Model Context Protocol (MCP)

An optional stdio MCP server exposes tenant-scoped memory retrieval/creation and
metadata-only agent-run inspection through the authenticated HTTP API. It does
not access storage directly or accept tenant overrides. Install the optional
extra from the published SDK (Python 3.11 or newer):

```bash
python -m pip install "synapse-memory-engine[mcp]==1.5.2"
export SYNAPSE_BASE_URL="http://127.0.0.1:8008"
export SYNAPSE_API_KEY="YOUR_SCOPED_API_KEY"
export SYNAPSE_TENANT_ID="your-tenant"
synapse-mcp
```

See [MCP server setup and security](docs/mcp-server.md) for the tool list,
required API scopes, client configuration, and limitations. The integration is
included in the published `1.5.2` package and registered as
`io.github.721189/synapse-memory` in the official MCP Registry.

### 10.5 Other languages

Any HTTP client works — the contract is just the envelope + API key header
(see [`docs/api-reference.md`](docs/api-reference.md)). The Node gateway (`server.ts`) also exposes
`/api/*` aliases consumed by the React dashboard.
---

## 11. Security Model

Full OWASP API Top 10 (2023) assessment: [`docs/security-review.md`](docs/security-review.md) Â·
Policy & disclosure: [`SECURITY.md`](SECURITY.md).

```mermaid
flowchart TD
    subgraph L1["Layer 1 â€” Edge"]
        TLS["TLS termination (ingress)"]
        CORS["CORS allowlist"]
        RL["Rate limit 120 req/min<br/>IP + key hash + route bucket<br/>Redis → in-process fallback"]
    end
    subgraph L2["Layer 2 â€” Authentication & authorization"]
        KEY["API key: SHA-256 at rest<br/>never stored or echoed plaintext"]
        SCOPE["RBAC scopes: memories:read/write/delete/trust<br/>agent-runs:read/write/delete; admin"]
        TEN["Tenant resolution<br/>resolve_tenant rejects mismatch (403)"]
        AUD["Buffered security audit events<br/>not synchronous commit receipts"]
    end
    subgraph L3["Layer 3 â€” Data"]
        ENC["Fernet field encryption (content)<br/>AES-128-CBC + HMAC-SHA256"]
        PII["PII scrubber (pre-ingest)"]
        RLS["PostgreSQL FORCE ROW SECURITY<br/>+ explicit tenant_id predicate"]
        ROLE["DML-only runtime role<br/>NOBYPASSRLS, CI-verified"]
    end
    subgraph L4["Layer 4 â€” Supply chain & CI"]
        SHA["Actions pinned to full commit SHAs"]
        BANDIT["bandit + Trivy (CRITICAL,HIGH)"]
        SECRET["TruffleHog secret scan (base/head)"]
        BP["Branch protection: required checks + configured review policy"]
    end
    L1 --> L2 --> L3 --> L4
```

### Controls matrix

| Control | Mechanism | Verified by |
|---|---|---|
| Transport | TLS at ingress; `ALLOWED_ORIGINS` allowlist (no wildcard in prod) | deploy checklist |
| AuthN | SHA-256 hashed API keys; generic 401/403 messages (no reason leakage) | `test_auth_multitenancy.py` |
| AuthZ | Scope RBAC + tenant binding; explicit `tenant_id` in every SQL predicate | `test_required_auth_gateway.py` |
| Tenancy | `FORCE ROW LEVEL SECURITY` on pgvector **+** app-level `resolve_tenant` | live CI job with least-privilege role (`test_pgvector_integration.py`) |
| Least privilege | `provision_db_roles.py`: DML-only runtime role, invariant fails the build | `test_db_role_provisioning.py` |
| Encryption at rest | Fernet field-level on `content` (+ `content_plain` search projection) | `test_encryption.py` |
| PII | Best-effort regex-v2 pattern masking: emails, phones, SSNs, cards, `sk-*`, Aadhaar, PAN; not full DLP | `test_p0_safety_regressions.py` |
| GDPR | `POST /api/security/gdpr-delete` â€” per-tenant hard delete; audit event is buffered by default | contract tests |
| Abuse control | Redis distributed sliding-window limiter; 429s metricized | `test_rate_limit.py` |
| Secrets hygiene | TruffleHog on push/PR (base..head), SHA-pinned actions | CI `secret-scan` job |
| Vulnerabilities | bandit (Python), Trivy CRITICAL+HIGH (images), mypy strict typing | CI matrix |

### Known limitations (tracked in SECURITY.md)

1. **RLS admin path (fixed in v1.3.0)** â€” the admin connection now bypasses RLS via `current_user = '<admin_role>'` inside the policy, not a settable GUC sentinel. The app layer remains authoritative for tenant binding (`resolve_tenant` requires an explicit tenant for admin principals). Raising `app.current_tenant` or any other `app.*` GUC can no longer bypass RLS.
2. **Readable derivatives** â€” embeddings and `tsvector` are derived from plaintext at query time;
   field encryption covers `content`. Treat backup/volume encryption as mandatory.
3. **Retention windows are operator policy** â€” no background hard-delete job ships; GDPR delete is
   per-tenant explicit.

---

## 12. Observability

### Health & probes

| Probe | Target | Meaning |
|---|---|---|
| `GET /liveness` | engine | Process alive â€” **DB-independent**, stays OK during an outage (K8s `livenessProbe`) |
| `GET /readiness` | engine | DB + auth usable â†’ 503 when pgvector is down (K8s `readinessProbe`, compose healthcheck) |
| `GET /health` | engine | Telemetry: backend, HNSW, RLS mode, memory count, provider |
| `GET /metrics` | engine | Prometheus text exposition (below) |
| `GET /api/health` | gateway | Gateway liveness |
| `GET /api/ready` | gateway | 503 until engine + auth healthy |

### Prometheus metrics

| Metric | Type | Labels |
|---|---|---|
| `synapse_requests_total` | counter | `path`, `status` |
| `synapse_request_latency_seconds` (+ `_sum`, `_count`) | summary | `path`, `quantile` (0.5 / 0.95, last-500 samples) |
| `synapse_auth_failures_total` / `synapse_rate_limit_rejections_total` | counter | â€” |
| `synapse_ingest_total` / `synapse_retrieval_total` | counter | `outcome` |
| `synapse_retrieval_candidates` / `synapse_context_tokens_packed` | gauge | â€” |
| `synapse_memories_total` | gauge | `backend` |
| `synapse_db_pool_in_use` / `synapse_db_pool_size` | gauge | â€” |
| `synapse_rate_limit_backend` | gauge | `backend="redis"\|"in-process"` |
| `synapse_up` | gauge | â€” (constant `1`) |

**No hardcoded latency figures exist in the codebase** â€” read p50/p95 off your own deployment's
`/metrics` before setting SLOs (see [`docs/performance-baseline.md`](docs/performance-baseline.md)).

### Tracing

Pass `X-Request-ID` on any request; it is echoed in the response envelope and threaded through
engine logs, audit entries, and the gateway â€” one id correlates the whole path.

---

## 13. Testing & Quality Gates

### CI pipeline (all actions SHA-pinned)

The pipeline uses explicit display names; the exact current contexts include
Python 3.10/3.11/3.12 tests and lint/type checks, Node.js Frontend & Gateway
Build (20.x and 22.x), Python PGVector Integration Tests, Docker Container
Image Validation, Split Docker Images + Compose Smoke, Helm Template
Validation, Secret Scan, Version Consistency, Production Startup Guard,
Deployment Smoke (Compose), Deterministic Agent Reliability Fault Injection,
Reproducible Retrieval Benchmark, and Semantic Retrieval + Packing Evaluation.
Matrix expansion and optional workflows can change the total job count; use
the Actions run for the exact commit as the source of truth.

### Local gates (core subset; CI remains authoritative)

```bash
pip install -r requirements-dev.txt && pip install -e "sdk/python[all,dev]"

PYTHONPATH=sdk/python pytest sdk/python/tests -v      # unit + integration tests; gated tests are reported as skipped
flake8 sdk/python/synapse_memory scripts --config=setup.cfg
mypy sdk/python/synapse_memory --config-file=setup.cfg
bandit -r sdk/python/synapse_memory scripts -s B101,B104,B105,B110,B310,B311,B608
python scripts/check_version_consistency.py
python scripts/validate_docs.py
npm ci && npm run lint && npm run build

# PostgreSQL, Docker, Helm, secret scans and benchmark gates run in GitHub Actions.
```

### Test suite map

The suite includes unit, contract, security, resilience, backup/restore and PostgreSQL integration tests. Test files and counts change as coverage evolves; read the test tree and the exact CI run rather than relying on a copied test count. Database- and provider-gated cases must be explicitly enabled in a disposable test environment; passing the default offline suite does not prove every production configuration.

| Suite | Proves |
|---|---|
| `test_load_resilience.py` | concurrent readers/writers, database outage and recovery, slow-provider behavior and restart durability |
| `test_rate_limit.py` | limiter behavior, window boundaries, backend fallback and rejection semantics |
| `test_db_role_provisioning.py` | role invariants, idempotency and `--verify-only` behavior |
| `test_helm_chart.py` | offline Helm rendering contracts, environment ordering and split services |
| `test_p1_contract_regressions.py` | API envelopes, metrics emission and error taxonomy |
| `test_p0_safety_regressions.py` | safety regressions including PII masking and fail-closed paths |
| `test_pgvector.py` / `test_pgvector_integration.py` | RLS isolation with the **real runtime role** (not just the table owner) |
| Encryption, auth, migrations, audit and run-trace suites | engine, storage and SDK contracts; inspect the current test tree for full coverage |

---

## 14. Performance Baseline

Measured methodology and the 5-step SLO process: [`docs/performance-baseline.md`](docs/performance-baseline.md).

| Layer | Baseline | How it's measured |
|---|---|---|
| Retrieval latency | read live p50/p95 per endpoint from `synapse_request_latency_seconds{path,quantile}` (last-500 window) | your own `/metrics` |
| Packing | DP bounded by `O(n Â· budget)`; greedy above `nÂ·budget > 2M` | `test_knapsack.py` |
| Dense index | HNSW (pgvector) â€” sub-linear scan, index-assisted | pgvector CI job |
| Corpus quality | retrieval-eval corpus, **measured-only** (no projections) | `test_retrieval_eval.py` |
| Throughput headroom | bench suite runs offline with projections labeled; treat as upper bounds | `benchmark/bench_suite.py` |
| SLO setting | 5 steps: collect `/metrics` â†’ set p95 target per route â†’ record in baseline doc â†’ alert on `synapse_request_latency_seconds` regressions â†’ re-baseline each release | process, not a number |

> **Policy: no fabricated numbers.** The repo deliberately ships zero hardcoded latency claims â€”
> every figure must come from a real deployment's telemetry.

---

## 15. Operations

On-call guide: [`docs/ops-runbook.md`](docs/ops-runbook.md) Â· Backups: [`docs/backup-recovery.md`](docs/backup-recovery.md)

### Incident triage flow

```mermaid
flowchart TD
    START["Alert / report"] --> Q1{"gateway /api/ready = 503?"}
    Q1 -->|yes| Q2{"engine /readiness = 503?<br/>/liveness OK?"}
    Q2 -->|yes| DBACT["pgvector down / DSN / pool exhausted<br/>check /health + synapse_db_pool_in_use<br/>failover DB, restart engine"]
    Q2 -->|no| ENG["engine down entirely<br/>check crash-loop logs<br/>(missing schema? env ordering?)"]
    Q1 -->|no| Q3{"429 spike?"}
    Q3 -->|yes| RATE["IP / API-key-hash / route bucket<br/>check synapse_rate_limit_rejections_total<br/>verify Redis backend active, raise limit or re-key"]
    Q3 -->|no| Q4{"403 / cross-tenant concern?"}
    Q4 -->|yes| SEC["rotate keys, audit GET /api/auth/audit<br/>verify resolve_tenant rejects (403)<br/>treat runtime DSN as sensitive"]
    Q4 -->|no| APP["app-level error<br/>trace with X-Request-ID"]
```

### Quick reference

| Symptom | Likely cause | Action |
|---|---|---|
| Engine crash-loop with `SYNAPSE_APPLY_DB_SCHEMA=false` | schema never migrated | run provision + migration as `synapse_admin`, `--verify-only`, restart â€” **never** flip `SYNAPSE_ALLOW_DB_FALLBACK=true` in prod |
| `/readiness` 503, `/liveness` OK | DB issue | triage order: `/health` â†’ `/metrics` pool gauges â†’ failover |
| 404 `{simulated: true}` on demo routes | demo routes gated off | expected in prod (`ENABLE_DEMO_ROUTES=false`) |
| Literal `$(DB_PASSWORD)` in DSN after Helm | env ordering edited | `DB_PASSWORD` must precede `DATABASE_URL` in `deployment.yaml` |
| 429 on one tenant | IP / API-key-hash / route bucket | confirm `synapse_rate_limit_backend{backend="redis"}` for multi-replica |

### Scaling

- Engine and gateway scale **independently** (separate Deployments; HPA 3â€“15).
- Multi-replica rate limiting **requires** `REDIS_URL`; without it the effective limit is
  `RATE_LIMIT_PER_MIN Ã— replicas`.
- Bulk ingest â‰¤ 100 items / 500KB per call; list endpoints paginate (`limit` â‰¤ 200);
  `TOKEN_BUDGET_MAX` hard cap 8000.
- Backup/restore: `scripts/backup_restore_drill.py` (drill-tested, CI-covered).

---

## 16. Documentation Index

| Document | Contents |
|---|---|
| [`docs/quickstart.md`](docs/quickstart.md) | 5-minute install â†’ create â†’ retrieve â†’ error handling |
| [`docs/api-reference.md`](docs/api-reference.md) | every route, request/response schema, auth requirement, error codes |
| [`docs/security-review.md`](docs/security-review.md) | OWASP API Top 10 (2023) assessment, API1â€“API10, controls evidence |
| [`docs/ops-runbook.md`](docs/ops-runbook.md) | on-call: health model, deploy checklist, incident playbooks, scaling |
| [`docs/backup-recovery.md`](docs/backup-recovery.md) | backup strategy + `scripts/backup_restore_drill.py` drill |
| [`docs/performance-baseline.md`](docs/performance-baseline.md) | measured baseline + 5-step SLO process |
| [`docs/production-hardening-baseline.md`](docs/production-hardening-baseline.md) | Historical hardening checklist, known gaps and current verification status |
| [`docs/branch-protection.md`](docs/branch-protection.md) | GitHub rule settings: required checks and configured review policy |
| [`docs/publishing.md`](docs/publishing.md) | PyPI release pipeline (`synapse-memory-engine`), trusted publishing and fresh-install verification |
| [`SECURITY.md`](SECURITY.md) | threat model, known limitations, vulnerability disclosure |
| [`CHANGELOG.md`](CHANGELOG.md) | release history + compatibility matrix |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) Â· [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) | PR workflow, code of conduct |
| [`CODEOWNERS`](CODEOWNERS) | review ownership for all paths (`@721189`) |

---

## 17. Repository Structure

```
Synapse-Memory/
â”œâ”€â”€ sdk/python/                     # Python package (published as synapse-memory-engine)
â”‚   â”œâ”€â”€ synapse_memory/
â”‚   â”‚   â”œâ”€â”€ core/                   # engines: memory_manager, hybrid_search, knapsack_packer,
â”‚   â”‚   â”‚                           # decay_engine, deduplicator, auth, encryption, embedder,
â”‚   â”‚   â”‚                           # sqlite_db, pgvector_db, rate_limiter, observability,
â”‚   â”‚   â”‚                           # pruner, migrations
â”‚   â”‚   â”œâ”€â”€ api/fastapi_server.py   # HTTP engine :8008 (versioned API, envelopes, metrics)
â”‚   â”‚   â”œâ”€â”€ client.py               # SynapseClient (typed, retries, envelope-aware)
â”‚   â”‚   â”œâ”€â”€ integrations/           # langchain.py, llamaindex.py
â”‚   â”‚   â””â”€â”€ cli/synapse_cli.py      # synapse / synapse-memory entrypoints
â”‚   â”œâ”€â”€ benchmark/                  # bench_suite.py (offline, projections labeled)
â”‚   â””â”€â”€ tests/                      # unit, contract, security, integration, load and migration tests â€¦
â”œâ”€â”€ src/                            # React dashboard (retrieval, decay, knapsack,
â”‚                                   # security, poisoning lab, RLAIFF, graphs, â€¦)
â”œâ”€â”€ server.ts                       # Node gateway :3000 (proxy, CORS, readiness)
â”œâ”€â”€ deploy/
â”‚   â”œâ”€â”€ docker-compose.yml          # engine, gateway, db-provision, PostgreSQL and Redis; health-gated
â”‚   â”œâ”€â”€ .env.example                # single source of truth for configuration
â”‚   â””â”€â”€ helm-chart/                 # engine+gateway Deployments, HPA, Ingress, NOTES.txt
â”œâ”€â”€ scripts/
â”‚   â”œâ”€â”€ provision_db_roles.py       # least-privilege roles, invariant verification
â”‚   â””â”€â”€ backup_restore_drill.py     # backup/restore drill
â”œâ”€â”€ docs/                           # see Â§16 Documentation Index
â”œâ”€â”€ examples/knowledge_assistant_api/  # end-to-end example server
â”œâ”€â”€ .github/workflows/ci.yml        # Python/Node/DB/container/security/benchmark CI; SHA-pinned actions
â”œâ”€â”€ Dockerfile.engine / Dockerfile.gateway   # split production images
â”œâ”€â”€ SECURITY.md Â· CODEOWNERS Â· CHANGELOG.md
```

---

## 18. Release History

| Version | Date | Highlights |
|---|---|---|
| **1.5.2** | 2026-12-07 | Published to PyPI under Apache 2.0; hardens MCP startup/authentication, adds explicit tool annotations, validates all six tool schemas, and completes official MCP Registry publication. |
| **1.5.1** | 2026-12-01 | Published to PyPI under Apache 2.0; adds the MCP distribution launcher alias and publishes `io.github.721189/synapse-memory` to the official MCP Registry through GitHub Actions OIDC. |
| **1.5.0** | — | MCP stdio server backed by the authenticated Synapse API; tenant-bound memory tools and metadata-only agent-run inspection. |
| **1.4.0** | 2026-10-30 | Agent run guard and persistent tenant-scoped run traces; PyPI artifact published with provenance and retains its original proprietary terms. |
| **1.3.1** | 2026-10-27 | Correctness and release hardening: pgvector halfvec HNSW compatibility for shipped 3,072-dimensional embeddings; guard against implicit embedding-width changes; safer SDK retry semantics; Compose failure diagnostics; aligned version metadata; least-privilege migration-role validation; tenant aliases; production gateway data hygiene. Python SDK published to PyPI. |
| **1.2.0** | 2026-10-15 | Production-hardening release: NULL-safe RRF, combined-protection encryption (`content` + `content_plain`), `S = R Ã— D` decay composition, fail-closed gateway, thread-safe pooling, Helm split workloads (18 contract tests), load/resilience suite (17 tests), `/metrics`, distributed rate limiting, least-privilege roles, `SynapseClient`, retrieval-eval corpus |
| 1.2.0 (hardening) | 2026-10-16/17 | P0â€“P2 roadmap closed: RLS live proof with runtime role, SHA-pinned CI, TruffleHog base/head fix, `query_candidates` tenant-scoped PG path, final docs batch (api-reference, security-review, branch-protection, performance-baseline, CODEOWNERS) |
| 0.1.0 | â€” | Pre-hardening prototype â€” **do not use in production** |

Open production-readiness work: validate a fresh PostgreSQL/pgvector Compose deployment; measure p95/p99 SLOs on intended hardware and workloads; complete independent security review; and validate real customer usage. See [the current hardening status](docs/production-hardening-baseline.md) and [SECURITY.md](SECURITY.md).

---

## 19. Contributing

1. Read [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md).
2. Branch from `main`; all local gates must pass before pushing (Â§13 commands).
3. CI must be green on your PR â€” lint/type, tests (3 Python versions), frontend build,
   container scans, Helm validation, secret scan.
4. Request the applicable maintainer/Code Owner review; whether it is a hard merge requirement depends on the live branch-protection rule. See
   [`docs/branch-protection.md`](docs/branch-protection.md).
5. Keep docs in sync: user-visible changes update `CHANGELOG.md` + relevant `docs/*` page.

```mermaid
flowchart LR
    F["Fork / branch"] --> L["Local gates<br/>flake8 Â· mypy Â· bandit Â· pytest Â· npm build"]
    L --> P["Open PR"]
    P --> CI["CI pipeline (matrix-expanded, SHA-pinned checks)"]
    CI -->|red| F
    CI -->|green| R["Maintainer / Code Owner review<br/>+ required checks"]
    R --> M["Merge to main<br/>â†’ release gate green"]
```

---

## 20. License

The Synapse Memory source code in this repository is licensed under the
[Apache License, Version 2.0](LICENSE).

This grant covers the original project code and documentation in this
repository unless a file or directory carries a separate license notice.
Third-party dependencies, model weights, and other externally supplied assets
remain under their own licenses; they are not relicensed by this project
license. See [the licensing policy](docs/licensing.md) for the open-core
boundary and dependency-audit procedure.

The Apache License does not grant rights to use the Synapse name, logos, or
other project trademarks. See [TRADEMARKS.md](TRADEMARKS.md).

---

<div align="center">

**Synapse Memory** â€” *memory infrastructure for persistent, tenant-aware AI applications.*

[Documentation](docs/README.md) Â· [API Reference](docs/api-reference.md) Â· [Security](SECURITY.md) Â·
[Runbook](docs/ops-runbook.md) Â· [Changelog](CHANGELOG.md) Â·
[Issues](https://github.com/721189/Synapse-Memory/issues)

</div>
