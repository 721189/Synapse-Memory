# Phase 0 — Customer discovery experiment (December 2026)

**Status:** Preparation template; no customer interviews or pilots are claimed by this document.  
**Linked launch gate:** [Issue #27](https://github.com/721189/Synapse-Memory/issues/27)  
**Pilot gate:** [Issue #34](https://github.com/721189/Synapse-Memory/issues/34)  
**Product hypothesis:** Synapse helps Python teams operating tool-using agents contain repeated failures, preserve relevant task context, and diagnose why a run failed.

## Decision to make

Before building another major runtime feature, determine whether the first product wedge should be **memory-aware execution controls** for existing Python agents, or whether customer evidence points to a narrower problem.

Do not treat interest in AI, positive feedback, repository stars, package downloads, or benchmark scores as proof of willingness to adopt or pay.

## Target profile

Prioritize 10–15 interviews with technical founders, staff engineers, or engineering leads at small AI SaaS teams and automation agencies that:

- operate a Python agent that calls business APIs or other tools;
- can describe a recent real incident involving repeated tool calls, failed actions, lost context, or an unverified completion;
- own the agent workflow or can introduce its technical owner;
- can evaluate a staging or low-risk workflow; and
- can explain their current tracing, guardrail, memory, and recovery stack.

Exclude safety-critical or high-impact workflows from early pilots. Do not request credentials, customer datasets, raw prompts, tool payloads, or confidential traces during discovery.

## Interview protocol (25–30 minutes)

1. **Context:** What agent workflow do you operate? Which tools or business APIs can it call?
2. **Recent incident:** Walk through the most recent agent failure, loop, lost-context event, or false completion. What actually happened?
3. **Detection:** How did you discover it? Which logs, traces, or alerts were available?
4. **Impact:** What did the incident cost in engineering time, task failure, manual cleanup, latency, or provider usage? Separate measured values from estimates.
5. **Current workaround:** What do you use today (framework controls, tracing, retries, guardrails, memory, custom code)? What remains unsolved?
6. **Frequency:** How often has this happened recently? Ask for an example, not an unsupported percentage.
7. **Priority:** What other engineering problems compete for attention? What would make this problem urgent enough to address now?
8. **Evaluation:** Which low-risk workflow could be used for a technical evaluation? Who would own it?
9. **Success:** What measurable outcome would justify continued use?
10. **Commitment:** Would they schedule a technical evaluation with a defined workflow, owner, and date? A general expression of interest is not a pilot commitment.

Do not pitch Synapse until the recent incident and existing workaround are understood. Avoid leading questions such as “Would preventing agent loops be useful?”

## Evidence capture

Create one record per interview. Use anonymized identifiers unless the interviewee explicitly permits naming their organization.

| Field | Notes |
|---|---|
| Interview ID / date | |
| Team type and approximate size | |
| Role of interviewee | |
| Agent framework / language | |
| Workflow and tools | |
| Recent observed incident | |
| Detection and diagnosis path | |
| Impact (measured vs estimated) | |
| Current tools / workaround | |
| Unmet need, in interviewee's words | |
| Data / security constraints | |
| Candidate low-risk evaluation | |
| Success metric proposed by team | |
| Technical owner identified? | Yes / No |
| Specific evaluation commitment and date | |
| Follow-up permission | Yes / No |
| Evidence confidence | Direct observation / estimate / opinion |

Store only information the interviewee has authorized you to retain. Do not put personal contact details, credentials, customer data, or confidential incident payloads in this repository.

## Hypotheses to test

| Hypothesis | Evidence that supports it | Evidence that weakens it |
|---|---|---|
| Repeated equivalent tool calls and ambiguous failures are costly enough to justify a dedicated control layer. | Recent concrete incidents, meaningful recovery effort, active workaround. | Rare incidents, negligible impact, or existing controls solve the issue. |
| Teams want memory provenance and retrieval evidence connected to agent runs. | Engineers cannot explain which context influenced an action and actively need that link. | Existing traces and memory tooling already answer the question. |
| Teams will evaluate an add-on rather than replace their orchestration/observability stack. | Clear integration point and willingness to run a bounded staging test. | Requires replacing established tools or major workflow rewrites. |
| A safe initial pilot can use metadata-only telemetry and non-critical staging workflows. | Team can define a data boundary and provide a staging owner. | Evaluation requires sensitive production data or irreversible actions. |

## Alternatives to compare

Record what the team already uses and why it is or is not sufficient. Compare against existing framework-native limits and retries, custom wrappers, Langfuse, LangSmith, Phoenix, Helicone, and memory/RAG products where relevant. Do not assume Synapse should replace these tools; test whether it adds a specific missing control or evidence layer.

## Go / no-go gate

The discovery issue's initial acceptance threshold is:

- 10–15 relevant teams interviewed;
- at least 3 interviewees describe a recent, concrete version of the problem;
- at least 2 agree to a specific technical evaluation or pilot with an identified workflow and owner; and
- a one-page ICP/problem statement and dated synthesis are written.

If the threshold is not met, revise the ICP or product wedge before substantial feature coding. Do not reinterpret polite interest as validation.

A pilot still requires the separate controls and written authorization in the [design-partner pilot runbook](../design-partner-pilot-runbook.md). Passing discovery does not mean the product is production-ready.

## Weekly execution log

| Date | Interviews completed | Concrete incidents | Evaluation commitments | Decision / next action |
|---|---:|---:|---:|---|
| 2026-12-07 | 0 | 0 | 0 | Preparation only; no interviews conducted yet. |

## Output

At the end of discovery, publish a dated synthesis containing:

1. ICP and problem statement (or the revised wedge);
2. anonymized interview evidence, clearly separating observations from estimates;
3. current alternatives and reasons they fail or succeed;
4. the top 3–5 validated failure scenarios, labeled observed or synthetic;
5. pilot candidates, workflow owners, data boundaries, and proposed success metrics; and
6. a go / revise / stop decision with unresolved risks.

No customer names, quotes, logos, traces, or results may be published without explicit written permission.
