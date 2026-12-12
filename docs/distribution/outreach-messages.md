# Outreach message templates

Personalize each message to the recipient's actual work. Do not mass-send identical pitches or imply that the recipient has a problem they have not described.

## 1. AI agent developer — concise DM

Hi {{name}} — I saw your work on {{specific project or agent use case}}.

I'm building Synapse Memory, an open-source, self-hostable memory and agent-reliability layer. It combines tenant-scoped memory retrieval and token-budgeted context packing with bounded tool execution and metadata-only run inspection.

I have a small reproducible demo showing how an equivalent tool call is blocked after repeated failures: https://github.com/721189/Synapse-Memory

I'm speaking with developers building tool-using agents to understand where memory, repeated tool failures, or run visibility become difficult. Would you be open to a brief technical exchange? I'm interested in your current approach as much as whether Synapse is relevant.

## 2. Engineering lead — professional email

**Subject:** Exploring memory and execution reliability for AI agents

Hi {{name}},

I’m the maintainer of Synapse Memory, a self-hostable infrastructure project for AI applications.

It provides persistent, tenant-scoped memory APIs, hybrid retrieval with token-budgeted context packing, configurable run-level tool-call limits, and tenant-scoped metadata-only run inspection. It is available through a Python package, with an optional MCP adapter.

I’m currently seeking engineering feedback from teams building tool-using AI agents. I would value your perspective on how your team approaches persistent context, repeated tool failures, and debugging agent runs.

Repository and technical demo: https://github.com/721189/Synapse-Memory

If this overlaps with your work, would you be open to a short technical conversation or a lightweight evaluation? I’m happy to first understand your existing architecture and constraints.

Regards,  
Shivam  
Maintainer, Synapse Memory

## 3. Open-source maintainer — integration-oriented

Hi {{name}} — I’m exploring how Synapse Memory could fit into agent and orchestration ecosystems.

Synapse is a self-hostable memory/reliability layer with a Python SDK and an optional MCP server. I noticed {{specific framework/repository detail}} and wanted to ask how your project currently handles {{specific memory, tool-execution, or run-inspection concern}}.

Would you be open to comparing approaches? I’m not assuming an integration is needed; I’d first like to understand the design constraints and whether there is a genuine fit.

Project: https://github.com/721189/Synapse-Memory

## Personalization checklist

Before sending:
- Reference one specific, recent, relevant project or technical contribution.
- Choose only the message variant that matches the recipient.
- Ask one low-friction question.
- Be clear that this is an evaluation conversation, not a claim of adoption.
- Do not promise support SLAs, enterprise readiness, performance improvements, or security guarantees.
- Track contact date and follow-up; avoid repeated messages if they do not respond.
