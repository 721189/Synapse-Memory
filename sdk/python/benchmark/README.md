# Reproducible Retrieval and Packing Benchmarks

> **Latest published SDK baseline:** 1.5.2 (PyPI, 2026-12-07). The repository's current `main` can contain later unreleased changes; record the exact source SHA for every benchmark. Benchmark outputs must record the exact source revision, dataset hash, embedding model/revision, and runtime configuration; the release version alone is not a performance guarantee.

## What CI measures

The dedicated CI job runs both fixtures five times after one warm-up and uploads
the full raw JSON output as a workflow artifact. The fixture is synthetic and
the deterministic hash embedder is non-semantic; these runs are useful for
ranking and selection regression checks, not a semantic-retrieval claim.

| Fixture | Corpus | Queries | Evaluation design |
|---|---:|---:|---|
| retrieval_dataset.json | 25 memories | 14 queries | Small controlled baseline, mostly single-fact labels |
| packing_stress_dataset.json | 96 memories | 24 queries | Paraphrase-heavy queries; two relevant facts per query; three isolated tenants |

Run from the repository root after installing the SDK:

    python -m pip install -e sdk/python
    python sdk/python/benchmark/retrieval_baselines.py --dataset sdk/python/benchmark/retrieval_dataset.json --output retrieval-baseline-results.json --repeats 5 --warmups 1 --top-k 5 --candidate-k 10 --token-budget 90
    python sdk/python/benchmark/retrieval_baselines.py --dataset sdk/python/benchmark/packing_stress_dataset.json --output packing-stress-results.json --repeats 5 --warmups 1 --top-k 5 --candidate-k 10 --token-budget 90

The JSON output includes dataset SHA-256, source revision, environment and
configuration, raw latency samples, per-query results, token usage, tenant
isolation probes, and a verified deletion check.

## Real semantic embedding evaluation

The dedicated **Semantic Retrieval + Packing Evaluation** CI job compares the
deterministic baseline with a CPU neural embedding model on the same 96-memory,
24-query, three-tenant fixture. The model is
`sentence-transformers/all-MiniLM-L6-v2`, pinned to Hugging Face revision
`1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. The workflow pins the inference
runtime in `requirements-semantic.txt`, caches model files by revision, records
the dataset SHA-256 and installed runtime versions, and uploads both raw JSON
results as an artifact. If the neural model cannot load, the run fails rather
than falling back to deterministic embeddings.

To reproduce the neural run from the repository root:

```bash
python -m pip install -e sdk/python
python -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.14.1+cpu
python -m pip install -r sdk/python/benchmark/requirements-semantic.txt
python sdk/python/benchmark/retrieval_baselines.py \
  --dataset sdk/python/benchmark/semantic_packing_eval_dataset.json \
  --output semantic-eval-neural.json \
  --embedding-provider sentence-transformers \
  --model-name sentence-transformers/all-MiniLM-L6-v2 \
  --model-revision 1110a243fdf4706b3f48f1d95db1a4f5529b4d41 \
  --repeats 5 --warmups 1 --top-k 5 --candidate-k 10 --token-budget 90
```

This is a **curated semantic evaluation**, not a standardized benchmark: its
96 documents, 24 paraphrased queries, and two relevant IDs per query are
hand-authored. They are not live user traffic and have not been independently
judged. The deterministic and neural runs use the exact same dataset SHA, so
the comparison isolates the effect of embedding choice on this fixture; it does
not prove general production quality or better LLM answers. Do not switch the
production packer objective based on this small set alone.

## External validation with reviewed LongMemEval evidence sessions

The semantic CI job downloads the corrected ReMe Cleaned-S release of LongMemEval
and runs the full **500-question** set through Synapse's retrieval and context
packing code. It verifies the exact dataset SHA-256 before evaluation, uses the
published corrected `answer_session_ids` evidence labels, and excludes every
history session later than the question timestamp. A missing or future-dated
gold evidence session fails validation rather than silently changing the metric.
The raw conversation dataset is not committed to this repository or uploaded
as a workflow artifact.

The evaluator compares BM25, pinned neural dense retrieval, and RRF hybrid
ranking at Recall@5, Recall@10, Precision@5, MRR, and nDCG@10. It also compares
context-packing strategies using evidence recall at budget, candidate recall,
retention, token usage, and budget violations. It measures retrieval of evidence
sessions, not answer-generation accuracy. LongMemEval is a general long-term
conversational-memory benchmark, not a developer-only benchmark.

Run it locally after installing the pinned semantic dependencies and downloading
the reviewed dataset file from the source card:

```bash
python -m pip install -e sdk/python
python -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.14.1+cpu
python -m pip install -r sdk/python/benchmark/requirements-semantic.txt
python sdk/python/benchmark/evaluate_longmemeval.py \
  --dataset /path/to/longmemeval_s_reme_cleaned.json \
  --output longmemeval-external-results.json \
  --embedding-provider sentence-transformers \
  --model-name sentence-transformers/all-MiniLM-L6-v2 \
  --model-revision 1110a243fdf4706b3f48f1d95db1a4f5529b4d41 \
  --top-k 5 --candidate-k 10 --token-budget 512
```

The source is
[the corrected ReMe Cleaned-S dataset card](https://huggingface.co/datasets/agentscope-ai/ReMe_longmemeval_clean_s_v2),
pinned to snapshot `f8bd08fd19ef175c99c7065c322191e16c69f0ea`. The card reports
SHA-256 `f8b308cc2d184d029dd2226e0c0a88eeac298e6318706d588e015beb1b83fc7d`,
but the file retrieved from that exact snapshot hashes to
`57ed3225673015880c42eaf764406e656d9ac3fc4821337e3ec3c28ac8259823`.
This is an unresolved upstream provenance discrepancy: the pinned snapshot and
downloaded bytes are reproducible in CI, but the dataset publisher's card does
not currently attest to those exact bytes. The evaluator preserves both hashes,
checks the downloaded bytes against the independently observed file hash, and
validates all 500 records and reviewed evidence timestamps before scoring. It
does not silently rewrite the card hash or claim that the publisher has
confirmed the discrepancy. Resolve this only after the dataset maintainer
confirms the intended artifact or updates the card. The dataset card
documents corrections to answer and evidence-session labels, including
future-evidence leakage. This is a third-party corrected benchmark label set,
not a blind annotation study conducted specifically for Synapse. Do not
redistribute the downloaded data without checking the dataset's applicable
license and terms.

## LongMemEval packing feasibility finding

The external evaluator treats each full conversation session as one indivisible
memory record and uses a 512-token optional-memory budget. This is materially
different from the curated 24-query fixture, whose memory records are short,
fact-sized items. In the latest 500-question run, the packer returned an empty
selection for 379 of 441 positive-evidence questions (86.0%); mean packed
context was only 47.5 tokens. Retrieval still placed at least one judged evidence
session in the top 10 for 96.2% of positive questions. The current result
therefore exposes a granularity/budget feasibility mismatch; it must not be
presented as evidence that the production packer generally retains only 1.1%
of ordinary memory facts.

The evaluator now reports, per packing strategy, how many candidate sessions
fit the configured budget, how many judged evidence candidates are themselves
over budget, how often selection is empty, and whether every candidate was too
large. Candidate recall/retention is computed against the exact candidate list
given to each strategy (top 5 for `top_k_fit`, top 10 for the other strategies),
rather than incorrectly reusing the top-10 set for every strategy.

Before making a packing-quality claim from LongMemEval, run a budget sweep and
use a memory granularity representative of the product (for example, fact-sized
or chunked memories with a defensible evidence-label mapping). Do not increase
the budget solely to make the score look better, and do not infer answer quality
from session inclusion. The current 512-token run remains a valid measurement
of whole-session inclusion under that strict budget, but it is not comparable
to the 90-token fact-sized fixture.

## Controlled whole-session packing budget sweep

CI runs the same pinned dataset, semantic model, retrieval configuration, and
reviewed evidence labels at **512, 1,024, 2,048, and 4,096 tokens**. Retrieval
is recomputed for each run as a cross-check; the sweep fails if ranking metrics,
dataset identity, evidence-validation metadata, or candidate recall drift
between budgets. The output reports evidence feasibility, evidence recall after
packing, empty selections, over-budget evidence candidates, token use, and
budget utilization separately for each strategy and budget.

The 512-token result remains the strict-budget baseline. Larger budgets are
sensitivity measurements, not a contest to select the best-looking setting.
No production default is changed by this benchmark.

The reviewed LongMemEval labels identify supporting **session IDs**, not
supporting turns, sentences, or token spans. Consequently, this dataset cannot
support a defensible fact/chunk-level ground-truth evaluation without new
annotations. The sweep deliberately retains whole-session granularity and
records that limitation rather than copying a session label onto every chunk.
A chunk-level experiment requires separately reviewed evidence-span annotations
before it can be scored.

Reproduce the CI sweep with:

```bash
python sdk/python/benchmark/sweep_longmemeval_budgets.py \
  --dataset /path/to/longmemeval_s_reme_cleaned.json \
  --output longmemeval-budget-sweep-results.json \
  --embedding-provider sentence-transformers \
  --model-name sentence-transformers/all-MiniLM-L6-v2 \
  --model-revision 1110a243fdf4706b3f48f1d95db1a4f5529b4d41 \
  --token-budgets 512 1024 2048 4096
```

## Developer-specific relevance review (human step required)

The same CI job creates a blinded packet from the top-ranked developer-memory
candidates across deterministic and neural runs. Reviewers score candidate
evidence from 0 (irrelevant), 1 (related but insufficient), to 2 (directly
useful evidence). Only the blind packet is uploaded. The mapping key is deliberately not published;
it can be regenerated after review from the same dataset and raw benchmark artifacts
using the same deterministic seed. Send only the packet to two reviewers and do
not share raw result artifacts or the regenerated key with them. The packet is explicitly marked
`awaiting_independent_human_review`: CI cannot manufacture independent labels.
Resolve disagreements and then calculate nDCG/MRR from adjudicated labels
before using this developer-specific evaluation to support product claims.

## How to interpret packing results

The packer optimizes the sum of each candidate's numeric relevance_score under
the token budget. The benchmark's judged relevant memory IDs are a separate
quality signal; they are not guaranteed to be proportional to those scores.
The benchmark therefore records three distinct stages:

- **Candidate recall:** what proportion of the query's judged relevant memories
  reached the hybrid top-candidate list before packing.
- **Retained candidate-relevant recall:** what proportion of those relevant
  candidate memories survived packing. Queries with no relevant candidate are
  counted separately rather than blaming the packer for an unretrieved fact.
- **Score utility retained:** how much of the raw hybrid score sum the packing
  strategy retained, which helps inspect the optimizer's stated objective.

Also compare overall relevant-fact recall after packing, mean tokens used,
budget utilization, over-budget count, and packing latency. A high score sum
does not automatically mean high judged-fact recall; conversely, high judged-fact
recall on a hand-authored fixture is not proof of better LLM answers.

## Packing objective ablation

The harness now compares a benchmark-only `rank_discount_dp` method alongside
raw-score DP. It assigns candidate rank *r* utility `1 / log2(r + 1)` and runs
the same DP under the same token budget. This tests whether rank position is a
better selection signal than the raw RRF score sum on these fixtures. Results
are mapped back to the original retrieval records before evaluating score
utility and judged-fact recall.

`rank_discount_dp` is an experiment only; production continues using the
existing raw-score DP. Do not promote the rank-discount objective until it is
tested with a real semantic embedder, representative user queries, and
independent relevance judgments.

## Knapsack precision finding

The old dynamic-programming implementation converted scores with
int(relevance_score * 1000). RRF differences are often below 0.001, so this
collapsed distinct values into integer ties. For example, a 10-token item with
score 0.0060 could win a tie against two 5-token items with score 0.00349 each,
even though the pair has the higher total score (0.00698 vs 0.0060). The DP now
preserves finite floating-point relevance values and treats non-finite scores
as zero. Regression tests assert the optimal choice remains stable when scores
are multiplied by a positive constant and that NaN/Infinity cannot poison DP.

This correction fixes the quantization bug; it does not change the objective
from score-sum maximization to ground-truth recall maximization. The larger
stress fixture is intended to reveal whether score maximization and judged
relevant-fact retention diverge when queries require multiple facts.

## Methodology and limitations

- The deterministic 128-dimensional hash embedder is not semantic. The
  paraphrase-heavy fixture stresses wording mismatch, but does not replace a
  real neural embedding model or user-derived relevance judgments.
- Every ranking method receives the same tenant-filtered corpus and query.
  BM25, exact cosine, and hybrid RRF rankings are compared over the same
  deterministic vectors. SQLite is a local exact scan, not a proxy for pgvector
  HNSW latency or recall.
- Ranker timings use a preloaded corpus and exclude process startup, database
  reads, query embedding, network, and LLM answer generation. Write and packing
  timings are reported separately.
- The dataset labels are hand-authored. Review the JSON per-query results, not
  only aggregate metrics; keep all repetitions and do not select only the best
  run.
- The CI run validates reproducible mechanics and stores measurements. Its
  timings are machine-specific and must not be published as a product SLA.

---
## Historical Mem0 head-to-head (run_mem0_benchmark)

The result and numbers in this legacy section are a single historical run from
2026-10-17 using synapse-memory-engine==1.2.0, not a measurement of the current
v1.3.1 source. Do not use them as a current product comparison; rerun the suite
on the desired revision and environment before quoting results.

Honest, measured-only head-to-head comparison of a Synapse-Memory installation
against [mem0](https://github.com/mem0/mem0) (v2.2.1) on **identical corpora,
identical queries and identical (deterministic) embeddings** — the only thing
that differs is the storage/retrieval engine.

## Why this is honest

- **No LLM API keys, no LLM calls.** The embedding provider is a shared
  deterministic (non-semantic, hash-based) provider registered with mem0's
  `EmbedderFactory` under the synthetic key `synapse_shared`. Both engines see
  the exact same vectors, so latency/quality differences are attributable to the
  engine, not to embedding quality.
- **No projections.** Results below are measured on this machine in one run. They
  are not tuned, not iterated until they look good, and not extrapolated beyond
  this machine.
- **Skips gracefully** when `mem0` is not installed, so the suite is
  dependency-optional.
- **Disclosed limitations** (as designed, not hidden): the deterministic embedder
  is lexical (hash of the text), not semantic; the corpus/needle design measures
  lexical overlap; SQLite is an exact O(N) scan — the production path is
  pgvector HNSW; mem0 ingest statistics include lazy collection/model warm-up;
  the token-budget knapsack fields are reported as `packing: none` for mem0.

## Run

```bat
cd sdk\python\benchmark
python bench_suite.py --mem0-only   # Mem0 side only (fast)
python bench_suite.py               # full suite (Synapse requires the SDK)
```

`benchmark_results.json` is written here with a `mem0_head_to_head` key holding
the complete measured record: corpus size, needle count, `top_k`, query count,
seed, per-engine versions and timestamps, and per-engine p50/p95/p99 ingest +
query (ms), recall@k, MRR, cross-tenant leak counts, token-budget packer stats.

### Reference — measured only (historical single run, seed 42)

| Metric | Synapse (SQLite) | mem0 (qdrant :memory:) |
|---|---|---|
| Ingest p50 | 115.2 ms (1,005 rows) | 12.4 ms (1,005 adds) |
| Ingest p95 | 438.7 ms | 38.4 ms |
| Ingest p99 | 1,196.1 ms | 237.5 ms |
| Query p50 | 360.4 ms | 34.8 ms |
| Recall@10 | 78 % | 78 % |
| MRR | 0.744 | 0.745 |
| Cross-tenant leaks | 0 | 0 |

Synapse details: `ingest_with_dedup` p50 **309.3** ms (200 dedupe samples),
knapsack packed 165.9 / saved 71.1 mean tokens (top-k 10). mem0 packs nothing —
it returns the raw ranked list (`packing: none`); the README's implementation is
engine code, not benchmark noise.

## Guardrails

- The suite is flake8 + mypy clean and reuses the shared benchmark embedder
  (`synapse_memory.core.embedder.SynapseEmbedder(provider="deterministic")`);
  no semantic model loads anywhere in the harness.
- Live PostgreSQL tables (`test_pgvector_integration.py`, 20/20 passing) are
  gated behind a running PG and skipped when absent — no daemon required to run
  the harness itself.


## Recording independent developer-query relevance judgments

The CI job produces a blinded JSON packet, but it cannot create independent
human labels. Download the packet artifact from the
[latest successful semantic CI run](https://github.com/721189/Synapse-Memory/actions/workflows/ci.yml)
and give each reviewer their own separate copy. Do not let reviewers edit the
same file or see each other's scores before submitting. Keep the mapping key
and raw benchmark results private until both reviews are complete.

Each reviewer grades every candidate from 0 (irrelevant), 1 (related but
insufficient), to 2 (directly useful evidence). Merge the two returned copies
into one packet by filling `reviewer_a.relevance` and
`reviewer_b.relevance`. For every disagreement, add
`adjudicated_relevance` (0/1/2) and a non-empty `adjudication_note` after
discussion. Equal labels are accepted without adjudication. Do not alter
candidate IDs, case IDs, or query/candidate content.

Download the latest successful run's `semantic-packing-evaluation` artifact from
[GitHub Actions](https://github.com/721189/Synapse-Memory/actions/workflows/ci.yml)
and extract `semantic-eval-hash-baseline.json` and `semantic-eval-neural.json`.
The mapping key is intentionally not uploaded. Regenerate it deterministically
from the version-controlled fixture and the exact result files (this also writes
a regenerated blind packet; compare it to the packet reviewed by the humans):

```bash
python sdk/python/benchmark/create_blind_developer_review_packet.py \
  --dataset sdk/python/benchmark/semantic_packing_eval_dataset.json \
  --results semantic-eval-hash-baseline.json semantic-eval-neural.json \
  --packet-output regenerated-developer-review-packet.json \
  --mapping-output developer-relevance-review-key.json \
  --max-queries 12
```

Then install the SDK and run the scorer:

```bash
python -m pip install -e sdk/python
python sdk/python/benchmark/score_developer_relevance_reviews.py \
  --packet reviewed-developer-relevance.json \
  --mapping-key developer-relevance-review-key.json \
  --results semantic-eval-hash-baseline.json semantic-eval-neural.json \
  --output developer-relevance-scored.json
```

The scorer fails closed on missing labels, invalid grades, unresolved
disagreements, missing mappings, or unjudged ranked candidates. It reports
reviewer agreement, nominal and quadratic-weighted Cohen's kappa, adjudicated
nDCG@5, MRR@5, precision@5, and recall within the reviewed candidate pool.
The recall metric is **not full-corpus recall**. Because this is a small sample
of curated developer-memory queries, treat results as exploratory evidence,
not a general product claim. Do not publish the mapping key or raw conversation
dataset.

A durable record of the current LongMemEval-S run and its limitations is
available in [the dated evaluation report](reports/longmemeval-2026-10-27.md).


## Running the extended CI tier on a candidate branch

The PR-event workflow intentionally skips the measured and semantic evaluation jobs. To run the manual full-validation tier against an exact branch, use a maintainer account with GitHub Actions permission:

```bash
gh workflow run ci.yml --repo 721189/Synapse-Memory \
  --ref release/1.5.3-main-integration-2026-12-27 \
  -f full_validation=true
gh run list --repo 721189/Synapse-Memory --workflow ci.yml --branch release/1.5.3-main-integration-2026-12-27
```

Capture the resulting run ID and head SHA. Confirm that both the measured baseline and semantic evaluation jobs completed successfully, download their artifacts, and retain any skipped steps or data-provenance warnings. These synthetic and curated evaluations do not replace independent developer-query relevance judgments or production workload measurements.
