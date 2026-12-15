"""No model downloads or network calls are needed for the evaluator tests."""

from collections import Counter
from itertools import permutations
import unittest

from evaluate_holdout import STRATEGIES, benchmark, fingerprint, load_holdout, measure, metrics


class HoldoutTests(unittest.TestCase):
    def test_frozen_inputs(self):
        corpus, cases = load_holdout()
        self.assertEqual(len(corpus), 40)
        self.assertEqual(len(cases), 48)
        self.assertEqual(len({c["query"] for c in cases}), 48)
        self.assertTrue(all(c["reference"] for c in cases))
        self.assertEqual(Counter(c["industry"] for c in cases),
                         {"协同办公": 18, "长视频": 18, "电商售后": 12})
        self.assertEqual(Counter(c["industry"] for c in cases if not c["evidence"]),
                         {"协同办公": 4, "长视频": 4, "电商售后": 4})
        self.assertEqual(sum(len(c["evidence"]) for c in cases), 42)
        self.assertEqual(fingerprint({"b": "测", "a": 1}), fingerprint({"a": 1, "b": "测"}))

    def test_rank_and_evidence_use_separate_denominators(self):
        rows = [
            dict(evidence=["X", "Y"], first_rank=1, recalled=1, elapsed_ms=3),
            dict(evidence=["A"], first_rank=3, recalled=1, elapsed_ms=5),
            dict(evidence=["B"], first_rank=None, recalled=0, elapsed_ms=8),
            dict(evidence=[], first_rank=None, recalled=0, elapsed_ms=4, retrieved=["C"]),
        ]
        m = metrics(rows)
        self.assertEqual(m["targets"], 4)
        self.assertEqual(m["recall_at_3"], 0.5)
        self.assertEqual(m["complete_at_3"], 1)
        self.assertAlmostEqual(m["hit_at_1"], 1/3, places=6)
        self.assertAlmostEqual(m["mrr_at_3"], 4/9, places=6)
        self.assertEqual(m["missing_with_candidates"], 1)
        self.assertEqual(m["mean_ms"], 5)
        self.assertEqual(m["p95_ms"], 8)
        self.assertIsNone(metrics(rows[-1:])["recall_at_3"])
        self.assertIsNone(metrics([])["mrr_at_3"])

    def test_all_strategies_receive_same_inputs_in_balanced_order(self):
        corpus, cases = load_holdout()
        calls = []
        def spy(sources, product, query, *, strategy):
            self.assertIs(sources, corpus)
            self.assertTrue(all("evidence" not in s and "reference" not in s for s in sources))
            calls.append((strategy, product, query))
            return []
        result = benchmark(spy, corpus, cases)
        self.assertEqual(len(calls), 144)
        orders = Counter(tuple(x[0] for x in calls[i:i+3]) for i in range(0, len(calls), 3))
        self.assertEqual(orders, {order: 8 for order in permutations(STRATEGIES)})
        for i, case in enumerate(cases):
            self.assertTrue(all(p == case["product"] and q == case["query"]
                                for _, p, q in calls[3*i:3*i + 3]))
        for run in result["strategies"].values():
            self.assertEqual(run["overall"]["answerable"], 36)
            self.assertEqual(run["overall"]["recalled"], 0)
            self.assertEqual(run["by_industry"]["电商售后"]["targets"], 10)
            self.assertEqual(run["pool_gt3"]["total"], 29)

    def test_duplicate_out_of_scope_or_excess_candidates_rejected(self):
        example = dict(id="Q1", industry="测试", product="A", query="问", evidence=["x"])
        for invalid in [["x", "x"], ["z"], ["a", "b", "c", "x"]]:
            with self.subTest(ids=invalid), self.assertRaises(ValueError):
                measure(lambda *args, **kwargs: [{"id": key} for key in invalid],
                        [], example, "lexical", {"a", "b", "c", "x"})

    def test_search_failure_aborts_instead_of_creating_fake_scores(self):
        corpus, cases = load_holdout()
        def failed(*args, **kwargs):
            raise RuntimeError("模型不可用")
        with self.assertRaisesRegex(RuntimeError, "模型不可用"):
            benchmark(failed, corpus, cases)


if __name__ == "__main__":
    unittest.main()
