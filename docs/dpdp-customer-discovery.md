# DPDP Subject-Erasure Infrastructure — Customer Discovery

**Status:** discovery protocol draft  
**Date:** 2026-12-23  
**Purpose:** validate whether AI application teams have a costly, recurring operational problem around subject-level data erasure and whether they would adopt or pay for a narrowly scoped technical solution.

This document is a product-discovery protocol, not legal guidance. Do not describe Synapse Memory as DPDP-certified, legally compliant, or capable of universal/physical erasure.

## 1. Problem hypothesis

Teams building AI applications store user-linked data across memories, embeddings, retrieval traces, application databases, caches, logs, backups, and external processors. When a user requests deletion, teams may struggle to:

- locate every application-controlled record attributable to that subject;
- prevent later ingestion or retrieval from recreating erased state;
- coordinate deletion across tenant boundaries and concurrent writes;
- produce trustworthy evidence of what was deleted, what was checked, and what remains outside scope.

**Initial product wedge:** a developer-facing, tenant-scoped subject-erasure layer for AI memory systems, with durable re-ingestion tombstones and cryptographically verifiable receipts for the supported application storage surfaces.

The product must state its coverage boundary precisely. Current v0 scope is configured application-level memory records and supported trace evidence. Backups, WAL/PITR archives, replicas, infrastructure snapshots, external processors, application logs, model weights, and physical media remnants are not automatically covered.

## 2. Who to interview

Prioritize people who have personally operated deletion workflows in an AI product:

1. Founder / CTO of an AI application or AI agency.
2. Backend or platform engineer responsible for user data lifecycle.
3. ML infrastructure / retrieval engineer operating vector or memory stores.
4. Privacy engineering or security lead who evaluates deletion evidence.

A qualified interviewee should meet at least two criteria:
- their product stores user-linked prompts, memories, embeddings, traces, or retrieval data;
- they have implemented or owned account deletion, DSAR, tenant offboarding, or data-retention workflows;
- they operate a multi-tenant service or process deletion requests for customers;
- they can explain the actual systems, workflow, and decision authority.

Do not count generic interest in AI or privacy as product validation.

## 3. Interview protocol (25–35 minutes)

### A. Recent real event — start here

1. "Walk me through the most recent time a user or customer asked you to delete their data."
2. "What triggered the request, and who owned it?"
3. "Which systems did you have to inspect or update?"
4. "How did you decide the request was complete?"
5. "What evidence did you retain, and who needed to see it?"

Ask for a concrete example. Do not introduce Synapse Memory or explain the proposed solution before this section.

### B. Technical surface and failure modes

6. "Where can user-linked data exist in your AI stack: primary DB, vector store, memory service, traces, caches, logs, backups, replicas, or external providers?"
7. "How do you map a user or tenant identifier to every stored record?"
8. "What happens if ingestion or retrieval races with a deletion request?"
9. "How do you prevent an erased subject's data from being reintroduced by a later write, replay, or restore?"
10. "What happens when a record cannot be attributed confidently to a subject?"
11. "Which parts of the workflow are manual, slow, fragile, or impossible to verify?"

Probe for actual implementation details without requesting confidential customer data or personal information.

### C. Impact and buying process

12. "How often has this workflow occurred in the last 90 days?"
13. "How much engineering or operational time did the last request consume?"
14. "What is the consequence of an incomplete or unverifiable deletion?"
15. "What do you use today, and what have you tried and rejected?"
16. "Who owns the budget and who would approve a technical pilot?"
17. "Was budget allocated to this problem before? What was purchased or built?"

Do not ask only "Would you use this?" or "Would you pay for this?" Record past actions, current workarounds, actual costs, and decision process.

## 4. Concept test — only after the problem interview

Describe the narrow wedge in one sentence:

> A developer-facing subject-erasure layer that attributes supported AI memory records to a tenant and subject, deletes those records transactionally, blocks later re-ingestion, and produces a signed receipt showing the operation and its verification boundary.

Then ask:

- "Which part would materially improve your current workflow, if any?"
- "Which storage surface would have to be supported before you could evaluate it?"
- "What would prevent you from deploying a library or service like this?"
- "What proof would your security or platform team require before a pilot?"
- "Would you run a bounded evaluation against a sanitized test environment? What would need to be true first?"

Be explicit that a signed receipt proves integrity/authenticity of recorded application operations, not legal sufficiency or deletion from systems outside the declared coverage.

## 5. Pilot offer and qualification

A pilot is qualified only when there is:
- a named technical owner;
- a real AI application and a concrete deletion workflow;
- a sanitized test environment or synthetic dataset;
- an agreed storage surface and measurable acceptance criteria;
- a path to a budget owner and a decision date.

**Proposed pilot scope**
- one application and one tenant model;
- supported SQLite or PostgreSQL memory storage;
- subject attribution at supported write boundaries;
- subject-scoped deletion and durable tombstone;
- re-ingestion rejection test;
- signed receipt verification with expected tenant binding;
- concurrent-write and failure-path checks;
- explicit list of excluded surfaces and retained artifacts.

**Acceptance evidence**
- synthetic subject records are attributable and discoverable;
- deletion removes all matching rows in the supported scope;
- concurrent or later writes cannot reintroduce the erased subject;
- receipt signature and tenant binding verify offline;
- receipt and tombstone linkage survives the agreed restore drill;
- partial/unverifiable operations are not represented as completed.

No pilot should use production personal data until security, retention, operational controls, and the customer's legal/privacy review are complete.

## 6. Evidence scoring

Score each qualified conversation from 0–2 per dimension:

| Dimension | 0 | 1 | 2 |
|---|---|---|---|
| Recency | No real request | Older / indirect | Recent, personally owned |
| Pain | No meaningful difficulty | Some manual effort | Material risk, delay, or engineering burden |
| Frequency | Rare / unknown | Occasional | Recurring or multiple tenants |
| Technical fit | Outside supported scope | Partial fit | Strong fit with supported memory surfaces |
| Buyer access | No owner identified | Influencer only | Technical owner and budget path |
| Pilot intent | General interest | Willing to review | Commits to scoped evaluation and date |

Maximum score: 12. Treat a score of 8+ as a candidate for follow-up, not proof of demand. Record quotes and evidence, not just scores.

## 7. Initial validation targets

Run a small, falsifiable discovery cycle:

- 10 completed interviews with qualified AI application builders or operators.
- At least 5 interviews with a recent, concrete deletion workflow.
- At least 3 documented workflows with material attribution, race, re-ingestion, or evidence gaps.
- At least 2 teams willing to define a bounded technical evaluation with a named owner and date.
- At least 1 explicit budget conversation with the actual buyer.

If these thresholds are not met, revisit the customer segment or problem before adding product features. Do not substitute synthetic tests, survey enthusiasm, or repository engagement for buyer evidence.

## 8. Interview evidence log

For each conversation, record only non-sensitive business/technical information:

- Date and interviewee role (avoid unnecessary personal details).
- Segment and product type.
- Recent deletion event and systems involved.
- Existing workflow and tools.
- Failure modes and measurable impact.
- Supported-scope fit and out-of-scope dependencies.
- Buying role, budget path, and next step.
- Score by dimension and evidence supporting each score.

Do not store subject identifiers, personal data, confidential customer records, or secrets in the discovery log.

## 9. Decision rule

Continue with this wedge only if multiple qualified teams independently describe the same painful operational problem and at least two agree to a concrete technical evaluation. Prioritize the most repeated supported-scope failure. Do not broaden into consent management, legal advisory, generic compliance dashboards, or universal backup/replica deletion without validated demand and a technically credible coverage plan.


## 10. Initial outreach message

Use a short, research-led invitation. Personalize the first sentence to the recipient's actual AI product or engineering role; do not imply that they have a compliance problem.

> Hi — I'm researching how teams operating AI applications handle user-level deletion across memory, embeddings, retrieval traces, and related storage.
>
> I'm speaking with engineers and technical founders who have owned a real deletion workflow. The goal is to understand the operational process and failure points, not to pitch a compliance service.
>
> Would you be open to a 20-minute conversation about how your team currently handles this? No customer data or confidential details are needed.

If they agree, qualify that they personally know the workflow and ask for a recent example. Do not send repeated follow-ups to people who decline.
