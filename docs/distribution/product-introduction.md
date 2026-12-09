# Synapse Memory — product introduction

## One sentence

**Synapse Memory is self-hostable memory and agent-reliability infrastructure for AI applications, combining tenant-scoped memory retrieval with bounded tool execution and metadata-only run inspection.**

## Short introduction

AI agents need more than a prompt history. They need relevant context that fits a finite token budget, clear tenant boundaries, and predictable behavior when tools repeatedly fail.

Synapse Memory provides a self-hostable foundation for those concerns:

- **Memory and retrieval:** persistent memory APIs and a Python SDK, with hybrid lexical/vector retrieval and token-budgeted context packing.
- **Execution guardrails:** configurable run policies that bound steps and tool calls and can block equivalent calls after repeated failures.
- **Run inspection:** tenant-scoped run summaries and chronological metadata-only events, without exposing raw prompts, tool arguments, or tool results through the run-event API.
- **Deployment control:** local development options and production-shaped PostgreSQL/pgvector deployment paths.

The project is available as the `synapse-memory-engine` Python package and an optional MCP server. It is designed to be self-hosted; the MCP Registry entry is discovery metadata, not a hosted service.

## Who should evaluate it

- Developers building tool-using AI agents or retrieval-augmented applications.
- Teams that need tenant-scoped memory infrastructure they can operate themselves.
- Engineers who want explicit execution limits and inspectable run metadata.
- Framework and platform developers exploring a memory/reliability integration.

## What it is — and is not

Synapse is infrastructure to integrate and evaluate, not a drop-in guarantee that an agent will always be correct. The run-guard demo proves one bounded local behavior: after two equivalent simulated tool failures, the next equivalent call is blocked before execution.

The demo does **not** establish end-to-end task success, model quality, production reliability, or performance superiority. Workload-specific testing and independent security review remain necessary before production use.

## Links

- Repository: https://github.com/721189/Synapse-Memory
- PyPI: https://pypi.org/project/synapse-memory-engine/
- Official MCP Registry ID: `io.github.721189/synapse-memory`
- Quickstart: [../quickstart.md](../quickstart.md)
- MCP setup: [../mcp-server.md](../mcp-server.md)
- Security scope and residual risks: [../../SECURITY.md](../../SECURITY.md)
- Reproducible demo: [../../examples/agent_reliability_demo.py](../../examples/agent_reliability_demo.py)
