"""Small offline regression set, deliberately including previously seen failures."""

import unittest

from chat_workspace import _contextual_question
from market_routing import metric_kind
from research_question import named_products_in_question, plan_question


VIDEO = ["腾讯视频", "爱奇艺"]
NAMES = [
    ("腾讯视频和爱奇艺最近的月活分别是多少？", VIDEO),
    ("京东和天猫无理由退货运费谁出？", ["京东", "天猫"]),
    ("腾讯视频和爱奇艺，过去三个月谁的月活增长更快？", VIDEO),
    ("帮我比较下腾讯视频和爱奇艺会员哪个更划算？", VIDEO),
    ("腾讯视频和爱奇艺最近一周有哪些产品功能更新？", VIDEO),
    ("腾讯视频和爱奇艺最新的月活分别是多少？", VIDEO),
    ("京东和天猫七天无理由退货运费谁承担？", ["京东", "天猫"]),
    ("微信支付和支付宝哪个用的人多？", ["微信支付", "支付宝"]),
    ("Microsoft Teams 与 Zoom 谁的用户更多？", ["Microsoft Teams", "Zoom"]),
    ("对比腾讯视频、优酷和爱奇艺，谁家的会员能在电视上用？", ["腾讯视频", "优酷", "爱奇艺"]),
    ("2026年6月，腾讯视频和爱奇艺哪个用的人更多？", VIDEO),
    ("在 Krita、Inkscape 和 GIMP 中，哪款更便宜？", ["Krita", "Inkscape", "GIMP"]),
]
FIELDS = [
    ("比较腾讯视频和爱奇艺的会员价格、同时播放设备数和投屏限制", ["会员价格", "同时播放设备数", "投屏限制"]),
    ("腾讯视频和爱奇艺的价格和月活分别是多少？", ["价格", "月活"]),
    ("腾讯视频和爱奇艺的会员价格、电视端权益和投屏限制", ["会员价格", "电视端权益", "投屏限制"]),
    ("腾讯视频和爱奇艺的月活和价格分别是多少？", ["月活", "价格"]),
]
PREVIOUS = {"scenario": "2026年6月，腾讯视频和爱奇艺哪个用的人更多？",
            "products": VIDEO, "dimensions": ["月活跃用户数（MAU）"]}
FOLLOWUPS = [
    ("那7月呢？", "mau", ("2026年7月",)),
    ("那去年同期呢？", "mau", ("2025年6月",)),
    ("那上个月呢？", "mau", ("上月", "上个月")),
    ("那付费会员呢？", "subscribers", ("2026年6月",)),
]


class IntentMatrixTests(unittest.TestCase):
    def test_exact_names(self):
        for question, expected in NAMES:
            with self.subTest(question=question):
                self.assertEqual(named_products_in_question(question), expected)

    def test_one_field_per_requested_criterion(self):
        for question, expected in FIELDS:
            with self.subTest(question=question):
                fields, _ = plan_question(question, VIDEO)
                self.assertEqual(len(fields), len(expected))
                self.assertTrue(all(key in field for key, field in zip(expected, fields)))

    def test_followups_replace_only_the_requested_scope(self):
        for question, kind, periods in FOLLOWUPS:
            with self.subTest(question=question):
                effective = _contextual_question(question, PREVIOUS)
                fields, _ = plan_question(effective, VIDEO)
                self.assertEqual([metric_kind(field) for field in fields], [kind])
                self.assertTrue(any(period in effective for period in periods))
                if "2026年6月" not in periods:
                    self.assertNotIn("2026年6月", effective)
