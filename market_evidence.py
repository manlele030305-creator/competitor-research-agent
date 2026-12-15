"""Reviewed, dated excerpts for market metrics. No live market feed is implied."""

import re
import calendar
from decimal import Decimal
from unicodedata import normalize

from market_intent import is_mau_dimension, is_rate_dimension
from market_routing import metric_kind


_REPORT_URL = (
    "https://disc.static.szse.cn/disc/disk03/finalpage/2026-08-22/"
    "f3f33daf-3eee-49cb-b24e-e1d97ed191e3.PDF#page=10"
)
_CHECKED_ON = "2026-12-04"
# PDF page 10 (printed page 9), “长视频用户规模增长承压”. The report
# identifies QM as QuestMobile on PDF page 5. PDF line wrapping is removed.
_EXCERPT = (
    "QM 数据显示，2026 年 6 月，腾讯视频、爱奇艺、芒果 TV 和优酷视频四大在线视频平台 MAU 分别为 "
    "3.19 亿、2.91 亿、2.43 亿和 1.61 亿，同比均有不同程度下降。"
)
_OBSERVATIONS = {
    "腾讯视频": ("M-QM-202606-TENCENT", "3.19"),
    "爱奇艺": ("M-QM-202606-IQIYI", "2.91"),
    "芒果TV": ("M-QM-202606-MANGO", "2.43"),
    "优酷视频": ("M-QM-202606-YOUKU", "1.61"),
}
_ALIASES = {
    "腾讯视频": "腾讯视频", "tencentvideo": "腾讯视频",
    "爱奇艺视频": "爱奇艺", "爱奇艺": "爱奇艺", "iqiyi": "爱奇艺",
    "芒果tv": "芒果TV", "mangotv": "芒果TV",
    "优酷": "优酷视频", "优酷视频": "优酷视频", "youku": "优酷视频",
}
_MONTH_NAMES = {
    key: month for month in range(1, 13)
    for key in (calendar.month_name[month].casefold(), calendar.month_abbr[month].casefold(),
                ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")[month-1] + "月")
}
_MONTH_NAMES["sept"] = 9
_ENGLISH_MONTH = re.compile(r"(?<![a-z])(?:" + "|".join(k for k in _MONTH_NAMES if k.isascii()) + r")(?![a-z])")
# One platform-wide monthly count cannot answer a request for a series,
# a current observation, an average or a narrower population.
_UNSUPPORTED_SCOPE = re.compile(
    r"最新|实时|当前|目前|本月|上个?月|下个?月|本季度|上季度|下季度|"
    r"去年|前年|明年|(?:过去|近)\s*[一二两三四五六七八九十\d]+\s*个?(?:月|季度|年|周|天)|最近|近期|"
    r"同比|环比|增长率|增速|趋势|逐月|各月|每月分别|月均|平均|"
    r"[上下]半年|全年|年度平均|季度|[一二三四1-4]季|q[1-4]|"
    r"海外|境外|国际版?|全球|北美|美国|台湾|香港|澳门|中国|国内|内地|大陆|日本|韩国|印度|欧洲|英国|"
    r"付费|会员|留存|新增|安卓|苹果端|手机端|移动端|网页端|电视端|"
    r"(?<![a-z])(?:ios|android|windows|pc|global|overseas|latest|current|average|trend)(?![a-z])",
    re.I,
)


def _matches_scope(query, year=2026, month=6, scope="", day=None):
    query = normalize("NFKC", query).casefold()
    if scope:
        query = query.replace(scope, "")
    if _UNSUPPORTED_SCOPE.search(query):
        return False
    days = re.findall(r"(?:月\s*|\d{4}[-./]\d{1,2}[-./])(\d{1,2})(?:\s*[日号]|(?!\d))", query)
    if any(int(d) != day for d in days):
        return False
    if any(int(y) != year for y in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", query)):
        return False
    # “2026-06”, “2026年6月” and “6月份” are commonly entered in the UI.
    months = re.findall(r"(?<!\d)\d{4}\s*[-./]\s*(\d{1,2})(?!\d)", query)
    months.extend(re.findall(r"(?<!\d)(\d{1,2})\s*月", query))
    if any(int(m) != month for m in months):
        return False
    named = re.findall(r"[一二三四五六七八九十]+月", query) + _ENGLISH_MONTH.findall(query)
    return all(_MONTH_NAMES.get(m) == month for m in named)


def market_product_name(product):
    return _ALIASES.get("".join(normalize("NFKC", product).casefold().split()))


def market_cards(product: str, dimensions: list[str], scenario: str = "") -> list[dict]:
    """Return the reviewed June 2026 MAU excerpt for matching dimensions."""
    name = market_product_name(product)
    if name is None or not _matches_scope(scenario):
        return []
    tags = [
        d for d in dimensions
        if is_mau_dimension(d) and not is_rate_dimension(d) and _matches_scope(d)
    ]
    if not tags:
        return []
    source_id, value = _OBSERVATIONS[name]
    claim = f"据芒果超媒半年报引用的 QuestMobile 数据，2026年6月{name}的月活跃用户数为{value}亿人。"
    return [{
        "id": source_id, "product": product, "source_kind": "market_report",
        "title": f"{name} · 2026年6月月活跃用户数（MAU）{value}亿人 · "
                 "芒果超媒2026年半年度报告引用QuestMobile（PDF第10页）",
        "url": _REPORT_URL, "date": _CHECKED_ON, "text": _EXCERPT,
        "tags": tags, "keywords": ["MAU", "月活跃用户数", "月活", "QuestMobile"],
        "verified_claim": claim, "count_in_hundred_millions": value, "period": "2026年6月",
        "series": "QuestMobile", "metric": "mau",
    }]


_UNIT_TO_YI = {"亿": Decimal(1), "万": Decimal("0.0001"), "": Decimal("0.00000001")}


_AUDIENCE_NAME = {"mau": "月活跃用户", "dau": "日活跃用户", "wau": "周活跃用户"}


def public_audience_observation(source):
    """Read an unambiguous, dated one-product statement; never use card titles as data."""
    if source.get("source_kind") not in {"web_excerpt", "public_report_excerpt"}:
        return None
    product = re.escape(normalize("NFKC", source["product"]).strip())
    period = (r"(?:截至\s*)?(?P<year>(?:19|20)\d\d)\s*年\s*(?P<month>1[0-2]|0?[1-9])\s*月"
              r"(?:\s*(?P<day>3[01]|[12]\d|0?[1-9])\s*日)?")
    subject = rf"{product}(?:的)?\s*(?P<scope>全球|中国大陆|中国|美国|海外|移动端|网页端)?\s*"
    metric = r"(?P<metric>[月日周]活(?:跃)?用户数(?:量)?|[MDW]AU)"
    count = r"(?:为|达到|达|约为|约|[:：])?\s*(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>亿|万)?\s*人"
    text = normalize("NFKC", source["text"]).strip().rstrip("。.！!")
    match = re.fullmatch(rf"{period}\s*[,，]?\s*{subject}{metric}\s*{count}", text, re.I)
    if not match:
        return None
    year, month = int(match["year"]), int(match["month"])
    kind = metric_kind(match["metric"])
    day = int(match["day"]) if match["day"] else None
    if (kind == "mau") != (day is None) or (day and day > calendar.monthrange(year, month)[1]):
        return None
    period_label = f"{year}年{month}月" + (f"{day}日" if day else "")
    value = Decimal(match["value"]) * _UNIT_TO_YI[match["unit"] or ""]
    return dict(source, verified_claim=source["text"].rstrip("。.") + "。",
                period=period_label, year=year, month=month, day=day, metric=kind,
                series=match["scope"] or "", count_in_hundred_millions=format(value, "f"),
                display_count=f"{match['value']}{match['unit'] or ''}人")


def verified_market_card(source, product, dimension, question):
    if source["product"] != product:
        return None
    if source.get("source_kind") != "market_report":
        observation = public_audience_observation(source)
        if (observation and metric_kind(dimension) == observation["metric"]
                and _matches_scope(question + " " + dimension, observation["year"], observation["month"],
                                   observation["series"], observation["day"])):
            return observation
        return None
    return next((card for card in market_cards(product, [dimension], question)
                 if all(card[key] == source[key] for key in ("id", "url", "text"))), None)


def audience_comparison(verified):
    """Call only for a fully observed selection with comparable MAU measurements."""
    if len(verified) < 2 or not all(c.get("series") for c in verified):
        return ""
    if len({(c["url"], c["period"], c["series"], c["metric"]) for c in verified}) != 1:
        return ""
    if any(c["source_kind"] != "market_report" for c in verified):
        # A report can have separate tables for mobile and web. Section titles
        # may differ by product but must otherwise agree for a computed ranking.
        names = "|".join(re.escape(c["product"]) for c in sorted(verified, key=lambda c: -len(c["product"])))
        contexts = {re.sub(names, "", c["title"], flags=re.I).strip().casefold() for c in verified}
        if len(contexts) != 1:
            return ""
    ranked = sorted(verified, key=lambda c: Decimal(c["count_in_hundred_millions"]), reverse=True)
    high, low = (Decimal(c["count_in_hundred_millions"]) for c in (ranked[0], ranked[-1]))
    leaders = [c["product"] for c in ranked if Decimal(c["count_in_hundred_millions"]) == high]
    metric = _AUDIENCE_NAME[ranked[0]["metric"]]
    if high == low:
        lead = f"所选产品的{metric}数相同"
    elif len(leaders) > 1:
        lead = "、".join(leaders) + f"的{metric}数并列最多"
    else:
        lead = leaders[0] + f"的{metric}" + ("更多" if len(ranked) == 2 else "最多")
    facts = "，".join(c["product"] + "约" + c.get("display_count", c["count_in_hundred_millions"] + "亿人") for c in ranked)
    difference = format(((high-low)*10000).normalize(), "f")
    diff = f"，相差约{difference}万人" if len(ranked) == 2 and high > low else ""
    return f"{ranked[0]['period']}，{lead}。按 {ranked[0]['series']} 同期口径，{facts}{diff}。"
