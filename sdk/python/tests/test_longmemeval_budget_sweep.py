import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).parents[1] / "benchmark" / "sweep_longmemeval_budgets.py"
sys.path.insert(0, str(SCRIPT.parent))
SPEC = importlib.util.spec_from_file_location("sweep_longmemeval_budgets", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


def result(budget, recall=0.8):
    return {
        "source": {
            "dataset_sha256": "abc",
            "dataset_revision": "rev",
            "question_count": 500,
            "positive_evidence_question_count": 441,
            "no_evidence_question_count": 59,
            "future_sessions_excluded_before_query_time": 1475,
        },
        "environment": {"embedding_model_revision": "model-rev"},
        "ranking": {
            "hybrid_rrf": {
                "mean_recall_at_10": 0.962,
                "latency_ms": {"mean": 10 + budget},
            }
        },
        "context_packing": {
            "ranked_fit": {
                "mean_candidate_recall": 0.962,
                "mean_evidence_recall_at_budget": recall,
                "queries_with_empty_selection": 10,
                "mean_tokens_used": min(budget, 100),
                "over_budget_query_count": 0,
            }
        },
        "per_query": {"q1": {"packing": {"ranked_fit": {"tokens_used": 10}}}},
    }


class LongMemEvalBudgetSweepTests(unittest.TestCase):
    def test_runs_every_budget_and_keeps_retrieval_fixed(self):
        with patch.object(MODULE, "evaluate", side_effect=[result(512), result(1024), result(2048), result(4096)]) as evaluate:
            sweep = MODULE.run_sweep(Path("dataset.json"))
        self.assertEqual(evaluate.call_count, 4)
        self.assertEqual(list(sweep["budgets"]), ["512", "1024", "2048", "4096"])
        self.assertTrue(sweep["configuration"]["retrieval_fixed_across_budgets"])
        self.assertEqual(sweep["ranking"]["hybrid_rrf"]["mean_recall_at_10"], 0.962)

    def test_rejects_duplicate_or_invalid_budgets(self):
        with self.assertRaisesRegex(ValueError, "unique"):
            MODULE.run_sweep(Path("dataset.json"), budgets=[512, 512])
        with self.assertRaisesRegex(ValueError, "positive"):
            MODULE.run_sweep(Path("dataset.json"), budgets=[0])

    def test_rejects_retrieval_drift_between_budgets(self):
        changed = result(1024)
        changed["ranking"]["hybrid_rrf"]["mean_recall_at_10"] = 0.9
        with patch.object(MODULE, "evaluate", side_effect=[result(512), changed]):
            with self.assertRaisesRegex(ValueError, "ranking changed"):
                MODULE.run_sweep(Path("dataset.json"), budgets=[512, 1024])

    def test_rejects_candidate_recall_drift(self):
        changed = result(1024)
        changed["context_packing"]["ranked_fit"]["mean_candidate_recall"] = 0.9
        with patch.object(MODULE, "evaluate", side_effect=[result(512), changed]):
            with self.assertRaisesRegex(ValueError, "Candidate recall changed"):
                MODULE.run_sweep(Path("dataset.json"), budgets=[512, 1024])

    def test_rejects_budget_violation(self):
        changed = result(1024)
        changed["context_packing"]["ranked_fit"]["over_budget_query_count"] = 1
        with patch.object(MODULE, "evaluate", side_effect=[result(512), changed]):
            with self.assertRaisesRegex(ValueError, "exceeded budget"):
                MODULE.run_sweep(Path("dataset.json"), budgets=[512, 1024])


if __name__ == "__main__":
    unittest.main()
