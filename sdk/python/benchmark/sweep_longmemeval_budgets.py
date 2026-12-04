#!/usr/bin/env python3
"""Run a controlled LongMemEval packing-budget sweep with fixed retrieval inputs."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from evaluate_longmemeval import (  # noqa: E402
    EXPECTED_DATASET_SHA256,
    MODEL_NAME,
    MODEL_REVISION,
    evaluate,
)


DEFAULT_BUDGETS = (512, 1024, 2048, 4096)


def _ranking_signature(result: Dict[str, Any]) -> str:
    """Ignore timing noise; ranking quality must be invariant across budgets."""
    ranking = {}
    for method, values in result["ranking"].items():
        ranking[method] = {
            key: value for key, value in values.items() if key != "latency_ms"
        }
    return json.dumps(ranking, sort_keys=True, separators=(",", ":"))


def run_sweep(
    dataset_path: Path,
    embedding_provider: str = "sentence-transformers",
    expected_sha256: str = EXPECTED_DATASET_SHA256,
    budgets: Sequence[int] = DEFAULT_BUDGETS,
    top_k: int = 5,
    candidate_k: int = 10,
    model_name: str = MODEL_NAME,
    model_revision: str = MODEL_REVISION,
) -> Dict[str, Any]:
    normalized_budgets = tuple(int(value) for value in budgets)
    if not normalized_budgets or any(value < 1 for value in normalized_budgets):
        raise ValueError("At least one positive token budget is required.")
    if len(set(normalized_budgets)) != len(normalized_budgets):
        raise ValueError("Token budgets must be unique.")
    if top_k < 1 or candidate_k < top_k:
        raise ValueError("Require top-k >= 1 and candidate-k >= top-k.")

    runs: Dict[int, Dict[str, Any]] = {}
    for budget in normalized_budgets:
        runs[budget] = evaluate(
            dataset_path=dataset_path,
            embedding_provider=embedding_provider,
            expected_sha256=expected_sha256,
            top_k=top_k,
            candidate_k=candidate_k,
            token_budget=budget,
            model_name=model_name,
            model_revision=model_revision,
        )

    reference = runs[normalized_budgets[0]]
    ranking_signature = _ranking_signature(reference)
    source_signature = (
        reference["source"]["dataset_sha256"],
        reference["source"]["dataset_revision"],
        reference["source"]["question_count"],
        reference["source"]["positive_evidence_question_count"],
        reference["source"]["no_evidence_question_count"],
        reference["source"]["future_sessions_excluded_before_query_time"],
    )
    budget_results: Dict[str, Any] = {}
    for budget in normalized_budgets:
        result = runs[budget]
        current_source = (
            result["source"]["dataset_sha256"],
            result["source"]["dataset_revision"],
            result["source"]["question_count"],
            result["source"]["positive_evidence_question_count"],
            result["source"]["no_evidence_question_count"],
            result["source"]["future_sessions_excluded_before_query_time"],
        )
        if current_source != source_signature:
            raise ValueError("Dataset or evidence-validation metadata changed across budget runs.")
        if _ranking_signature(result) != ranking_signature:
            raise ValueError("Retrieval ranking changed across budget runs; sweep is not controlled.")

        packing = result["context_packing"]
        for method, metrics in packing.items():
            if metrics["over_budget_query_count"] != 0:
                raise ValueError(
                    "Packing method {0} exceeded budget {1}.".format(method, budget)
                )
        budget_results[str(budget)] = {
            "token_budget": budget,
            "context_packing": packing,
            "per_query_packing": {
                query_id: query_data["packing"]
                for query_id, query_data in result["per_query"].items()
            },
        }

    # Candidate recall is independent of budget. A change here indicates a
    # methodology or implementation regression, not a packing-budget effect.
    methods = tuple(reference["context_packing"])
    for method in methods:
        values = {
            budget_results[str(budget)]["context_packing"][method]["mean_candidate_recall"]
            for budget in normalized_budgets
        }
        if len(values) != 1:
            raise ValueError(
                "Candidate recall changed across budgets for method {0}.".format(method)
            )

    return {
        "schema_version": 1,
        "benchmark": "longmemeval_reme_reviewed_session_packing_budget_sweep",
        "source": reference["source"],
        "environment": reference["environment"],
        "ranking": reference["ranking"],
        "configuration": {
            "token_budgets": list(normalized_budgets),
            "top_k": top_k,
            "candidate_k": candidate_k,
            "retrieval_fixed_across_budgets": True,
            "dataset_and_evidence_validation_fixed_across_budgets": True,
            "packing_granularity": "whole conversation sessions; no inferred chunk-level evidence labels",
            "interpretation": (
                "Budget sweep measures session inclusion feasibility and packing selection. "
                "It does not measure answer-generation accuracy or establish a production default."
            ),
        },
        "budgets": budget_results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument(
        "--embedding-provider",
        choices=("deterministic", "sentence-transformers"),
        default="sentence-transformers",
    )
    parser.add_argument("--model-name", default=MODEL_NAME)
    parser.add_argument("--model-revision", default=MODEL_REVISION)
    parser.add_argument("--expected-sha256", default=EXPECTED_DATASET_SHA256)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--candidate-k", type=int, default=10)
    parser.add_argument("--token-budgets", type=int, nargs="+", default=list(DEFAULT_BUDGETS))
    args = parser.parse_args()
    try:
        result = run_sweep(
            dataset_path=args.dataset.resolve(),
            embedding_provider=args.embedding_provider,
            expected_sha256=args.expected_sha256,
            budgets=args.token_budgets,
            top_k=args.top_k,
            candidate_k=args.candidate_k,
            model_name=args.model_name,
            model_revision=args.model_revision,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, RuntimeError) as exc:
        print("LongMemEval budget sweep failed: {0}".format(exc), file=sys.stderr)
        return 2

    print("LongMemEval budget sweep written to {0}".format(args.output.resolve()))
    print("Dataset SHA-256:", result["source"]["dataset_sha256"])
    print("Retrieval hybrid Recall@10:", result["ranking"]["hybrid_rrf"]["mean_recall_at_10"])
    for budget, data in result["budgets"].items():
        ranked = data["context_packing"]["ranked_fit"]
        print(
            "budget={0} ranked_fit evidence_recall={1:.3f} "
            "candidate_recall={2:.3f} empty_queries={3} mean_tokens={4:.1f}".format(
                budget,
                ranked["mean_evidence_recall_at_budget"],
                ranked["mean_candidate_recall"],
                ranked["queries_with_empty_selection"],
                ranked["mean_tokens_used"],
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
