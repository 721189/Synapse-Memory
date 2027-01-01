# Project-Aware Coding Assistant

> **SDK compatibility:** the example targets the Synapse Memory Python SDK 1.5.2 API. The published 1.5.2 artifact dates from 2026-12-07; later changes on repository `main` may not be in that wheel. See the [PyPI package](https://pypi.org/project/synapse-memory-engine/) for published versions.

A FastAPI example providing project-scoped context management for coding
agents. It stores projects, documents, code snippets, and cross-project links,
with Synapse memories isolated by project tenant.

**Local demonstration only:** the example API does not implement its own
caller authentication or production authorization policy. Bind it to
`127.0.0.1`; do not expose it to a LAN, public network, or untrusted users
without adding authentication, authorization, request limits, and a reviewed
storage/security configuration. The application metadata database is a plain
SQLite store, separate from Synapse's encrypted memory store.

## Architecture

```
projects/
  ├── id (UUID)
  ├── slug (unique)
  ├── name, description, language
  ├── root_path (filesystem path)
  └── status: active | archived
├── documents/
│   ├── id (UUID)
│   ├── project_id (FK → projects)
│   ├── slug, title
│   ├── content (markdown)
│   └── mime_type
├── snippets/
│   ├── id (UUID)
│   ├── project_id (FK → projects)
│   ├── document_id (FK → documents)
│   ├── file_path
│   ├── class_name
│   ├── function_name
│   └── raw_text, summary, language
└── links/ (cross-project relations)
    ├── source_project_id (FK)
    ├── target_project_id (FK)
    └── relation, note
```

## Setup

```bash
cd examples/project_aware_coding_assistant
python -m venv .venv && source .venv/bin/activate
python -m pip install -e "../../sdk/python[dev]"

# Set environment variables. PROJECTS_DB is the name read by server.py.
export PROJECTS_DB=./data/projects.db
export SYNAPSE_ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
export SYNAPSE_EMBEDDING_PROVIDER=deterministic  # local demo only; not semantic
export PORT=8000
```

The deterministic provider is convenient for a no-provider local demo but is
not semantic. For meaningful semantic retrieval, choose a supported provider
and configure its API key before starting (for example `gemini` with
`GEMINI_API_KEY`, or `openai` with `OPENAI_API_KEY`). Do not commit the key.

## Run

```bash
uvicorn server:app --reload --host 127.0.0.1 --port "${PORT:-8000}"
```

## API

| Method | Path | Description |
|--------|------|-------------|
| POST | `/projects` | Create a project |
| GET | `/projects` | List projects (filter by status) |
| GET | `/projects/{id}` | Get a project |
| PUT | `/projects/{id}` | Update a project |
| DELETE | `/projects/{id}` | Delete a project |
| POST | `/projects/{pid}/documents` | Create a document |
| GET | `/projects/{pid}/documents` | List documents |
| GET | `/projects/{pid}/documents/{id}` | Get a document |
| PUT | `/projects/{pid}/documents/{id}` | Update a document |
| DELETE | `/projects/{pid}/documents/{id}` | Delete a document |
| POST | `/projects/{pid}/snippets` | Create a snippet |
| GET | `/projects/{pid}/snippets` | List snippets |
| GET | `/projects/{pid}/snippets/class/{name}` | List snippets by class |
| GET | `/projects/{pid}/snippets/function/{name}` | List snippets by function |
| DELETE | `/projects/{pid}/snippets/{id}` | Delete a snippet |
| POST | `/links` | Create a cross-project link |
| GET | `/links` | List all links |
| DELETE | `/links/{id}` | Delete a link |
| GET | `/search/{pid}?q=...` | Semantic search within project |
