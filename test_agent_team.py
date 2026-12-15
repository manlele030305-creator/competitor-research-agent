"""Exercise concurrent model conversations without network calls or API keys."""

import json
import threading
import unittest
from contextvars import ContextVar
from unittest.mock import patch

from agent_team import MAX_WORKERS, run_team
from market_evidence import market_cards
from research_agent import ResearchError
from workspace_research import run_workspace_research


def card(product, text=None, suffix="1"):
    return dict(id=f"{product}-{suffix}", product=product, date="2026-01-01", title="产品说明",
                url="https://example.org/terms", text=text or f"{product}提供导出。", tags=["导出"])


def read(sid):
    return {"tool_calls": [{"type": "function", "id": "read", "function": {
        "name": "read_source", "arguments": json.dumps({"source_id": sid})}}]}


def claim(source, field="导出", *, supported=True):
    return dict(product=source["product"], dimension=field, status="有依据" if supported else "待核实",
                source_id=source["id"], quote=source["text"], claim=source["text"])


def response(*rows):
    return {"content": json.dumps({"rows": rows})}


def task_of(payload, usage):
    usage["requests"] += 1
    usage["prompt_tokens"] += 10
    usage["completion_tokens"] += 2
    usage["total_tokens"] += 12
    return json.loads(payload["messages"][1]["content"])


class AgentTeamTests(unittest.TestCase):
    def test_independent_sessions_bounded_workers_shared_strategy_and_only_caller_updates_ui(self):
        products = ["平台甲", "平台乙", "平台丙", "平台丁", "平台戊"]
        sources = [card(p) for p in products]
        context = ContextVar("strategy")
        context.set("hybrid")
        barrier = threading.Barrier(MAX_WORKERS, timeout=4)
        lock = threading.Lock()
        calls = []
        updates = []

        def responder(key, base, payload, usage, mode):
            request = task_of(payload, usage)
            p, = request["产品"]
            docs = [s["product"] for s in request["本次来源目录"]]
            with lock:
                calls.append((p, docs, context.get(), threading.get_ident()))
                wait = len(calls) <= MAX_WORKERS
            if wait:
                barrier.wait()
            if len(payload["messages"]) == 2:
                return read(card(p)["id"])
            return response(claim(card(p)))

        with patch("research_agent._post", side_effect=responder):
            report = run_team(products, ["导出"], "能否导出？", mode="hunyuan", sources=sources,
                              on_progress=lambda msg: updates.append((threading.get_ident(), msg)))
        self.assertEqual(len(calls), 2 * len(products))
        self.assertEqual(len({c[3] for c in calls}), MAX_WORKERS)
        self.assertTrue(all(passed == [p] and active == "hybrid" for p, passed, active, _ in calls))
        self.assertTrue(all(identifier == threading.get_ident() for identifier, _ in updates))
        self.assertTrue(any("打开" in msg for _, msg in updates))
        self.assertEqual([r["product"] for r in report["rows"]], products)
        self.assertTrue(all(r["status"] == "有依据" for r in report["rows"]))
        self.assertEqual(report["team"]["failed"], 0)
        self.assertEqual(report["team"]["reviewed"], 0)
        self.assertEqual(report["usage"]["total_tokens"], 120)

    def test_handoff_only_unresolved_dimension_and_no_prior_result_overwrite(self):
        a, b = "甲平台", "乙平台"
        initial = card(a)
        extra = dict(card(a, "退回运费由商家承担。", "2"), tags=["退回运费"])
        reviews = []

        def responder(key, base, payload, usage, mode):
            task = task_of(payload, usage)
            if "可用资料原文" in task:
                reviews.append(task)
                return response(claim(extra, "退回运费"), claim(extra, "导出"))
            if len(payload["messages"]) == 2:
                return read(initial["id"])
            return response(claim(initial), claim(initial, "退回运费", supported=False))

        with patch("research_agent._post", side_effect=responder):
            report = run_team([a, b], ["导出", "退回运费"], "分别比较", mode="hunyuan", sources=[initial, extra])
        self.assertEqual([s["比较维度"] for s in reviews], [["退回运费"]])
        self.assertEqual(report["team"]["reviewed"], 1)
        self.assertEqual(report["team"]["tasks"][0]["recovered"], 1)
        self.assertEqual([r["source_id"] for r in report["rows"]], [initial["id"], extra["id"], "", ""])
        self.assertEqual(report["usage"]["requests"], 3)
        self.assertEqual(report["usage"]["total_tokens"], 36)

    def test_duplicate_material_does_not_trigger_review(self):
        def responder(key, base, payload, usage, mode):
            task_of(payload, usage)
            if len(payload["messages"]) == 2:
                return read("甲-1")
            return response(claim(card("甲"), supported=False))

        with patch("research_agent._post", side_effect=responder):
            report = run_team(["甲", "乙"], ["导出"], "比较", mode="hunyuan",
                              sources=[card("甲"), card("甲", suffix="2")])
        self.assertEqual(report["usage"]["requests"], 2)
        self.assertEqual(report["team"]["reviewed"], 0)
        self.assertEqual([r["status"] for r in report["rows"]], ["待核实", "待核实"])

    def test_failed_reviewer_keeps_verified_results_and_partial_usage(self):
        first = card("甲")
        extra = card("甲", "第二天可退货。", "2")

        def responder(key, base, payload, usage, mode):
            if "可用资料原文" in payload["messages"][1]["content"]:
                raise ResearchError("模拟超时")
            task_of(payload, usage)
            if len(payload["messages"]) == 2:
                return read(first["id"])
            return response(claim(first), claim(first, "退货", supported=False))

        with patch("research_agent._post", side_effect=responder):
            report = run_team(["甲", "乙"], ["导出", "退货"], "比较", mode="live", sources=[first, extra])
        self.assertEqual(report["team"]["failed"], 1)
        self.assertEqual(report["team"]["reviewed"], 1)
        self.assertEqual(report["usage"]["requests"], 3)
        self.assertEqual(report["usage"]["total_tokens"], 24)
        self.assertEqual(report["usage"]["unreported_requests"], 1)
        self.assertEqual([r["status"] for r in report["rows"]][:2], ["有依据", "待核实"])

    def test_failure_and_foreign_quotes_do_not_poison_other_products(self):
        products = ["平台甲", "平台乙", "平台丙"]
        sources = [card(p) for p in products]

        def responder(key, base, payload, usage, mode):
            task = task_of(payload, usage)
            p, = task["产品"]
            if len(payload["messages"]) == 2:
                return read(card(p)["id"])
            if p == products[0]:
                raise ResearchError("LOCAL_SECRET")
            if p == products[1]:
                return response(dict(claim(sources[2]), product=p))
            return response(claim(sources[2]))

        with patch("research_agent._post", side_effect=responder):
            report = run_team(products, ["导出"], "比较", mode="hunyuan", sources=sources)
        self.assertEqual(report["team"]["failed"], 1)
        self.assertEqual(report["usage"]["requests"], 6)
        self.assertEqual(report["usage"]["total_tokens"], 72)
        self.assertNotIn("LOCAL_SECRET", str(report))
        self.assertEqual([r["status"] for r in report["rows"]], ["待核实", "待核实", "有依据"])

    def test_global_comparison_rejects_market_quote_containing_both_products(self):
        a, b = "白桦", "云杉"
        source = card(a, "2025年7月白桦月活跃用户数为8万人，云杉月活跃用户数为3万人。")

        def responder(key, base, payload, usage, mode):
            task_of(payload, usage)
            if len(payload["messages"]) == 2:
                return read(source["id"])
            return response(claim(source, "月活跃用户数"))

        with patch("research_agent._post", side_effect=responder):
            report = run_team([a, b], ["月活跃用户数"], "比较", mode="hunyuan", sources=[source])
        self.assertEqual([r["status"] for r in report["rows"]], ["待核实", "待核实"])

    def test_verified_statistics_and_empty_coverage_do_not_call_a_model(self):
        products = ["腾讯视频", "爱奇艺", "未收录"]
        cards = [c for p in products for c in market_cards(p, ["MAU"], "2026年6月")]
        with patch("research_agent._post") as cloud:
            report = run_team(products, ["MAU"], "2026年6月谁更多？", mode="hunyuan", sources=cards)
        cloud.assert_not_called()
        self.assertEqual([r["status"] for r in report["rows"]], ["有依据", "有依据", "待核实"])
        self.assertEqual(report["usage"]["requests"], 0)
        self.assertNotIn("最多", report["summary"])

    def test_workspace_accounts_for_planning_once_and_respects_direct_and_demo_modes(self):
        products = ["腾讯视频", "爱奇艺"]
        q = "2026年6月谁的月活更多？"
        cards = [c for p in products for c in market_cards(p, ["MAU"], q)]
        intent = dict(products=products, question=q, dimensions=["MAU"], usage=dict(requests=1, total_tokens=50))
        with (patch("workspace_research.knowledge_cards", return_value=[]),
              patch("workspace_research.prepare_research_sources", return_value=(cards, [])),
              patch("research_agent._post") as cloud):
            answer = run_workspace_research(products, q, team=True, intent=intent)
            self.assertIn("team", answer["report"])
            self.assertEqual(answer["report"]["usage"]["requests"], 1)
            self.assertEqual(answer["report"]["usage"]["total_tokens"], 50)
            self.assertIn("腾讯视频", answer["report"]["summary"])
            self.assertNotIn("team", run_workspace_research(products, q, team=True, direct=True)["report"])
            self.assertNotIn("team", run_workspace_research(products, q, team=True, mode="demo")["report"])
        cloud.assert_not_called()

