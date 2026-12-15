"""Spot checks for ranked candidates, covering wording absent in the catalog."""

import json
from pathlib import Path
import unittest

from research_tools import search_sources


def excerpt(key, text, product="A"):
    return {"id": key, "product": product, "title": "帮助文档", "text": text, "tags": []}


class RetrievalRankTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).parent / "data" / "mcp_catalog.json"
        cls.catalog = json.loads(path.read_text(encoding="utf-8"))

    def test_colloquial_queries_reach_the_intended_public_terms(self):
        cases = [
            ("京东", "寄回去的邮费谁出", "MCP-JD-FREIGHT"),
            ("天猫", "七日退换时往返快递费谁付", "MCP-TMALL-FREIGHT"),
            ("爱奇艺", "最多能登陆几台机器", "MCP-IQIYI-LOGIN"),
            ("京东", "几天内可退", "MCP-JD-RETURNS"),
        ]
        for product, query, expected in cases:
            with self.subTest(query=query):
                hits = search_sources(self.catalog, product, query)
                self.assertEqual(hits[0]["id"], expected)
                self.assertTrue(all(hit["product"] == product for hit in hits))
                self.assertEqual(set(hits[0]), {"id", "product", "tags", "title"})

    def test_product_or_question_words_alone_do_not_retrieve_evidence(self):
        for query in ("天猫", "天猫可以", "火星公转周期", ""):
            with self.subTest(query=query):
                self.assertEqual(search_sources(self.catalog, "天猫", query), [])

    def test_short_product_name_does_not_corrupt_metric_names(self):
        cards = [excerpt("D", "报告披露日活。"), excerpt("M", "月活跃用户数")]
        self.assertEqual([s["id"] for s in search_sources(cards, "A", "A 的 MAU")], ["M"])
        self.assertEqual(search_sources(cards, "A", "本月活动"), [])

    def test_concurrent_streams_and_login_limits_have_separate_meanings(self):
        cards = [excerpt("login", "白金会员登录设备上限为8台。"),
                 excerpt("play", "白金会员可同时观看3路视频。")]
        self.assertEqual(search_sources(cards, "A", "concurrent streams")[0]["id"], "play")
        self.assertEqual(search_sources(cards, "A", "device logins")[0]["id"], "login")

    def test_length_normalization_and_top_three_are_stable(self):
        cards = [excerpt("unrelated", "蓝鲸" + "海洋" * 100),
                 excerpt("short", "蓝鲸"), excerpt("second", "蓝鲸"), excerpt("third", "蓝鲸"),
                 excerpt("wrong-product", "蓝鲸", product="B")]
        self.assertEqual([s["id"] for s in search_sources(cards, "A", "蓝鲸")],
                         ["short", "second", "third"])


if __name__ == "__main__":
    unittest.main()
