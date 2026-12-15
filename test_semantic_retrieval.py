"""Exercise the embedding, rerank and reporting boundaries without network or secrets."""
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

import semantic_retrieval as sr
from research_tools import search_sources
from research_agent import _parse_report
from research_metrics import measured


def make_card(i, name="产品甲"):
    return {"product": name, "id": str(i), "title": "产品文档", "text": "申请说明" + str(i), "tags": []}


class RetrievalSessionTest(unittest.TestCase):
    def test_retrieval_misses_and_explicit_errors_are_not_silently_improved(self):
        with patch.object(sr, "ensure_ready", side_effect=RuntimeError("missing")):
            with self.assertRaises(RuntimeError):
                search_sources([make_card(1)], "产品甲", "说明", strategy="rerank")
            with sr.retrieval_session("rerank") as summary:
                result = search_sources([make_card(1)], "产品甲", "说明")
                self.assertEqual(result[0]["id"], "1")
                self.assertEqual(summary["fallback"], 1)
                self.assertIn("已改用", sr.describe(summary))
        self.assertIsNone(sr._CURRENT.get())

    def test_vector_only_candidates_and_new_ranking_cannot_cross_products(self):
        cards = [make_card(i) for i in range(4)] + [make_card(5, "其他产品")]
        with patch.object(sr, "ensure_ready"), patch.object(sr, "_load") as model:
            model.return_value.similarities.return_value = [0.56, 0.7, 0.8, 0.6]
            model.return_value.batch.return_value = [0, 0, 0, 5]
            self.assertFalse(search_sources(cards, "产品甲", "退款"))
            self.assertEqual(search_sources(cards, "产品甲", "退款", strategy="hybrid")[0]["id"], "2")
            self.assertEqual(search_sources(cards, "产品甲", "退款", strategy="rerank")[0]["id"], "0")
            with sr.retrieval_session("hybrid") as stats:
                ordered = sr.order_catalog(cards, ["产品甲"], "退款")
                self.assertEqual(ordered[0]["id"], "2")
                self.assertEqual({s["id"] for s in ordered}, {s["id"] for s in cards})
                self.assertEqual(stats["calls"], 1)

    def test_analytics_failure_preserves_the_interactive_report(self):
        with patch("research_metrics.record_run", side_effect=sqlite3.OperationalError):
            answer = measured(lambda: {"report": {"summary": "完整报告"}}, channel="chat",
                              model_mode="demo", strategy="demo", retrieval="lexical")
        self.assertEqual(answer["report"]["summary"], "完整报告")
        self.assertTrue(answer["notices"])

    def test_a_deadline_is_not_an_item_condition(self):
        text = "签收后7天内申请"
        source = dict(make_card(1), text=text)
        rows = [dict(product="产品甲", dimension=d, status="有依据", source_id="1", claim=text, quote=text)
                for d in ("退货条件", "退货期限")]
        report = _parse_report(json.dumps({"rows": rows}), ["产品甲"], ["退货条件", "退货期限"],
                               {"1": source}, [], {}, supplied_products={"产品甲"})
        self.assertEqual([r["status"] for r in report["rows"]], ["待核实", "有依据"])

    @unittest.skipUnless("rerank" in sr.available(), "optional CPU models not installed")
    def test_installed_models_use_real_private_local_search(self):
        catalog = json.loads((Path(__file__).parent / "data" / "mcp_catalog.json").read_text(encoding="utf-8"))
        with sr.retrieval_session("rerank") as stats:
            hits = search_sources(catalog, "京东", "寄回去的邮费由谁承担")
            self.assertEqual(hits[0]["id"], "MCP-JD-FREIGHT")
            self.assertEqual((stats["calls"], stats["fallback"]), (1, 0))
