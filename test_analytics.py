"""Exercise the dashboard and case lifecycle in a temporary, offline workspace."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

import analytics_store as store
import analytics_ui as ui


def demo():
    return dict(model="hy4-flash", scenario="秘密问题 13812345678 sk-testOnly123 手机端可以使用吗？",
                elapsed_seconds=2.5, strategy="team", products=["私有产品甲", "私有产品乙"],
                report=dict(summary="私有结论", rows=[
                    dict(status="有依据", quote="本地原文", product="私有产品甲", dimension="价格"),
                    dict(status="待核实", product="私有产品乙", dimension="价格")],
                    usage=dict(requests=2, prompt_tokens=510, completion_tokens=70)))


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "metrics.sqlite3"
        env = patch.dict(os.environ, RESEARCH_ANALYTICS_DB=str(self.path))
        env.start()
        self.addCleanup(env.stop)

    def test_dedup_by_execution_and_default_minimization(self):
        snap = demo()
        key = store.record_run(snap)
        self.assertEqual(store.record_run(dict(snap)), key)
        self.assertNotEqual(store.record_run(demo()), key)
        self.assertEqual(len(store.runs()), 2)
        self.assertEqual(store.runs()[0]["strategy"], "并行协作")
        self.assertIn("1 项待核实", store.case_reason(store.runs()[0]))
        for secret in ("秘密问题", "私有产品", "价格", "sk-testOnly123", "私有结论", "本地原文"):
            self.assertNotIn(secret.encode(), self.path.read_bytes())

    def test_user_consent_redaction_and_review_cycle(self):
        key = store.record_run(demo())
        text = demo()["scenario"] + " me@nowhere.invalid https://example.com?secret=ref"
        store.save_feedback(key, store.ISSUES[2], question=text)
        self.assertFalse(store.get_feedback(key)["question"])
        store.save_feedback(key, store.ISSUES[2], question=text, position=2, consent=True)
        saved = store.get_feedback(key)
        self.assertEqual(saved["position"], 2)
        self.assertIn("手机端", saved["question"])
        for private in ("sk-test", "13812345678", "nowhere", "secret=ref"):
            self.assertNotIn(private, saved["question"])
        with self.assertRaises(ValueError):
            store.save_feedback(key, "未经核实")
        with self.assertRaises(ValueError):
            store.save_feedback(key, store.ISSUES[0], position=3)
        store.review_case(key, "已修正待复测", remove_question=True)
        row, = store.runs()
        self.assertFalse(row["question"])
        self.assertEqual(row["review"], "已修正待复测")
        store.review_case(key, "复测通过")
        self.assertEqual(store.runs()[0]["review"], "复测通过")
        store.save_feedback(key, store.ISSUES[0])
        self.assertEqual(store.runs()[0]["review"], "待复核")

    def test_pricing_and_unknown_usage_are_not_conflated(self):
        store.record_run(demo())
        self.assertIsNone(store.summary(store.runs())["estimate"])
        store.set_price("hy4-flash", 1.2, 2.5)
        partial = demo()
        partial["report"]["usage"]["unreported_requests"] = 1
        store.record_run(partial)
        store.record_run({"report": {"rows": [], "usage": {"requests": 0}}})
        store.record_failure("custom-id", 9.5, "private error sk-testOnly123")
        rows = store.runs()
        self.assertEqual(rows[0]["failure"], "执行中断")
        self.assertNotIn(b"custom-id", self.path.read_bytes())
        self.assertNotIn(b"private error", self.path.read_bytes())
        s = store.summary(rows)
        self.assertEqual((s["count"], s["priced"], s["incomplete"], s["failures"]), (4, 1, 2, 1))
        self.assertEqual((s["input_tokens"], s["output_tokens"]), (1020, 140))
        self.assertEqual((s["p95_seconds"], s["mean_seconds"]), (2.5, 2.5))
        self.assertAlmostEqual(s["estimate"], (510 * 1.2 + 70 * 2.5) / 1_000_000)
        store.clear_price("hy4-flash")
        self.assertIsNone(store.summary(store.runs())["estimate"])
        for invalid in (float("nan"), float("inf"), -1):
            with self.assertRaises(ValueError):
                store.set_price("hy4-flash", invalid, 1)

    def test_empty_and_invalid_holdout(self):
        location = self.path.with_name("missing.json")
        with patch.object(ui, "HOLDOUT", location):
            view = AppTest.from_string("import analytics_ui as a\na.render_dashboard()", default_timeout=15).run()
            self.assertFalse(view.exception)
            self.assertTrue(view.info)
            location.write_text("{", encoding="utf-8")
            view.run()
            self.assertFalse(view.exception)
            self.assertTrue(view.warning)

    def test_feedback_dashboard_chart_and_review(self):
        key = store.record_run(demo())
        panel = AppTest.from_string(
            "from test_analytics import demo\nfrom analytics_ui import render_feedback\n"
            f"render_feedback(dict(demo(),run_id='{key}'),'case')", default_timeout=15).run()
        self.assertFalse(panel.exception)
        panel.selectbox[0].set_value(store.ISSUES[1]).run()
        self.assertFalse(panel.exception)
        panel.checkbox[0].check().run()
        panel.button[0].click().run()
        self.assertFalse(panel.exception)
        self.assertTrue(store.get_feedback(key)["question"])
        metric = dict(answerable=2, insufficient=1, hit1=1, hit_at_1=.5, recalled=2, targets=2,
                      recall_at_3=1., mrr_at_3=.75, mean_ms=1.02, p95_ms=2.32, missing_with_candidates=1)
        holdout = dict(total=3, answerable=2, insufficient=1, created_at="2026-01-01",
                       strategies={s: dict(overall=metric, pool_gt3=metric, by_industry={"长视频": metric})
                                   for s in ui.MODEL_LABELS})
        fixture = self.path.with_name("fixture.json")
        fixture.write_text(json.dumps(holdout), encoding="utf-8")
        with patch.object(ui, "HOLDOUT", fixture):
            view = AppTest.from_string("import analytics_ui as a\na.render_dashboard()", default_timeout=20).run()
            self.assertFalse(view.exception)
            self.assertFalse(view.warning)
            self.assertEqual(len(view.dataframe), 2)
            view.selectbox(key="eval_range").set_value("长视频").run()
            self.assertFalse(view.exception)
            view.number_input(key="cost_in_hy4-flash").set_value(1.50)
            next(b for b in view.button if b.label == "保存单价").click().run()
            self.assertFalse(store.prices())
            view.number_input(key="cost_out_hy4-flash").set_value(0.)
            next(b for b in view.button if b.label == "保存单价").click().run()
            self.assertFalse(view.exception)
            self.assertEqual(store.prices()["hy4-flash"], (1.5, 0.0))
            view.selectbox(key="resolution_" + key).set_value("复测通过")
            next(b for b in view.button if b.label == "保存复核结果").click().run()
            self.assertFalse(view.exception)
            self.assertEqual(store.runs()[0]["review"], "复测通过")
            self.assertEqual(len(store.runs()), 1)


if __name__ == "__main__":
    unittest.main()

