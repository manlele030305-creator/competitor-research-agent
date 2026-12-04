"""Identify public audience measurements and screen candidate source excerpts."""

import calendar
import re
import unicodedata
from datetime import date

from market_intent import is_mau_dimension, is_rate_dimension


_METRICS = {
    "stickiness": r"(?:DAU|日活(?:跃用户)?数?)\s*(?:/|÷|占)\s*(?:MAU|月活(?:跃用户)?数?)",
    "mau_growth": r"(?:月活(?:跃用户)?(?:数|量)?|MAUs?|monthly active users?)\s*(?:的)?\s*(?:同比|环比|增长|growth|grew|increased)",
    "rate": r"月活(?:跃用户)?(?:率|比例|占比)|monthly active user (?:rate|ratio)",
    "mau": r"月(?:度|均)?活(?:跃)?|每月活跃|monthly active (?:users?|accounts?)|\bMAUs?\b",
    "dau": r"日活(?:跃)?|每日活跃|daily active (?:users?|accounts?)|\bDAUs?\b",
    "wau": r"周活(?:跃)?|每周活跃|weekly active (?:users?|accounts?)|\bWAUs?\b",
    "subscribers": r"付费(?:会员|订阅|用户)(?:数|量|规模|人数)|(?:订阅|会员)人数|paid (?:subscribers|members|memberships|users)",
    "downloads": r"下载(?:量|次数)|安装量|(?:number of )?downloads\b",
    "share": r"市场份额|市场占有率|market share",
    "revenue": r"营收|营业收入|营业额|\brevenue\b",
    "registered": r"注册(?:账号|用户)(?:人数|数|量|规模)|registered users",
    "audience": r"用户规模|用户数量|用户总数|市场规模|user base|market size",
}
_FUNCTION = re.compile(r"导[入出]|报表功能|能否统计|是否支持|如何统计")
_NUMBER = re.compile(r"(?<![\d.])\d[\d,.]*\s*(?:亿|万|千|百|人|名|户|次|[%％]|million|billion|thousand|[mbk]\b|"
                     r"(?:monthly|weekly|daily) active (?:users|accounts)|subscribers|downloads)|"
                     r"\d{1,3}(?:,\d{3})+|\d{5,}", re.I)
_MONTH = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*(?:年|[-/.])\s*(1[0-2]|0?[1-9])(?:月|(?!\d))")
_ALIASES = {"爱奇艺视频": ("爱奇艺", "iqiyi"), "腾讯视频": ("tencent video",),
            "芒果tv": ("芒果 tv", "mango tv"), "优酷视频": ("优酷", "youku")}
_POPULATIONS = (
    r"\bPC\b|电脑端|桌面端|桌面浏览器|\bdesktop\b",
    r"移动端|移动设备|手机端|手机用户|\bmobile\b",
    r"安卓|\bAndroid\b", r"苹果端|\biOS\b",
    r"全球|全世界|\bworldwide\b|\bglobal(?:ly)?\b",
    r"中国大陆|中国内地|mainland China",
    r"美国|United States|\bU\.?S\.?\b",
)


def metric_kind(dimension):
    if _FUNCTION.search(dimension):
        return None
    for kind in ("stickiness", "mau_growth"):
        if re.search(_METRICS[kind], dimension, re.I):
            return kind
    if is_rate_dimension(dimension):
        return "rate"
    for kind, pattern in _METRICS.items():
        if re.search(pattern, dimension, re.I):
            return kind
    return "mau" if is_mau_dimension(dimension) else None


def _period_matches(question, evidence):
    today = date.today()
    if re.search(r"上(?:个)?月|本月|这个月|last month|this month", question, re.I):
        previous = re.search(r"上(?:个)?月|last month", question, re.I)
        month = today.month - bool(previous)
        year = today.year if month else today.year - 1
        question += f" {year}年{month or 12}月"
    if "去年" in question:
        question += f" {today.year-1}年"
    for quarter in re.findall(r"(?:(?<![a-z])Q([1-4])(?![a-z0-9])|第?([一二三四1-4])季度)", question, re.I):
        q = quarter[0] or quarter[1]
        q = "一二三四".index(q)+1 if q in "一二三四" else int(q)
        if not re.search(fr"(?<![a-z])Q{q}(?![a-z0-9])|第?[{q}{'一二三四'[q-1]}]季度|"
                         fr"\b{('first','second','third','fourth')[q-1]} quarter\b", evidence, re.I):
            return False
    years = set(re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", question))
    if any(year not in evidence for year in years):
        return False
    for year, raw_month in _MONTH.findall(question):
        month = int(raw_month)
        month_name = calendar.month_name[month]
        month_short = calendar.month_abbr[month]
        if not (re.search(fr"{year}\s*(?:年|[-/.])\s*0?{month}(?!\d)", evidence)
                or re.search(fr"\b(?:{month_name}|{month_short})\b.{{0,14}}{year}|{year}.{{0,14}}\b{month_name}\b",
                             evidence, re.I)):
            return False
    return True


def usable_market_excerpt(card, product, dimensions, scenario):
    """A search hit becomes a candidate for reasoning only after reading the publisher's text."""
    title = card.get("title", "")
    text = unicodedata.normalize("NFKC", card.get("text", ""))
    evidence = f"{title} {text}".casefold()
    names = (product, *_ALIASES.get(product.casefold(), ()))
    if not any(name.casefold() in evidence for name in names) or not _NUMBER.search(text):
        return False
    for dimension in dimensions:
        kind = metric_kind(dimension)
        question = f"{scenario} {dimension}"
        if not kind or not _period_matches(question, evidence):
            continue
        if any(re.search(scope, question, re.I) and not re.search(scope, evidence, re.I)
               for scope in _POPULATIONS):
            continue
        if re.search(_METRICS[kind], text, re.I):
            if kind in ("rate", "mau_growth", "stickiness", "share") and not re.search(r"\d[\d.]*\s*(?:%|％|percent|成)|百分之", text, re.I):
                continue
            if kind in ("mau", "dau", "wau", "registered", "subscribers", "downloads", "audience"):
                without_rates = re.sub(r"\d[\d,.]*\s*(?:%|percent\b|个百分点)", "", text, flags=re.I)
                if not _NUMBER.search(without_rates):
                    continue
            return True
    return False
