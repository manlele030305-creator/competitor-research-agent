"""Search the project's reviewed source excerpts without network access."""

import json
import math
import re
from collections import Counter
from pathlib import Path
from unicodedata import normalize
from urllib.parse import urlsplit


SOURCE_FILE = Path(__file__).parent / "data" / "sources.json"

DIMENSION_ALIASES = {
    "回听原话": ("回听", "回放", "重听", "回看", "原话", "跳转", "定位", "播放"),
    "导出逐字稿": ("导出", "下载文本", "下载转写", "下载文字", "逐字稿", "导出字幕", "transcript"),
    "免费额度": ("免费", "额度", "配额", "套餐", "免费版", "限额", "分钟数"),
}

# Playback by selecting a transcript line is often described without the
# product terminology. Require a text anchor as well as a listening action.
TEXT_ANCHOR = re.compile(r"[这那某](?:一)?[句话段行]|文字|字幕|转写")
LISTEN_FROM_ANCHOR = re.compile(r"(?:开始|重新|再)听|听起|听一遍")


# These expressions only nominate candidates. In particular, logging in and
# playing a video concurrently require different evidence.
_CONCEPTS = tuple(re.compile(pattern) for pattern in (
    r"运费|邮费|快递费|邮寄费|寄件费|shipping (?:fee|cost)",
    r"退(?:货|换|款)(?:申请)?(?:期限|时限|窗口)|(?:几天|多久)(?:之?内)?(?:可以|能|可)?退货?|return window",
    r"登[录陆](?:设备|终端|几台|多少台)|(?:设备|终端|几台).{0,5}登[录陆]|device logins?",
    r"(?:同时|并发|同一时间).{0,8}(?:观看|播放|收看|观影|看视频)|concurrent streams?",
    r"月活|(?<![a-z])mau(?![a-z])|monthly active users?",
    r"日活|(?<![a-z])dau(?![a-z])|daily active users?",
    r"订阅价格|订阅费|会员费|会员价格|会员收费|subscription (?:fee|price)",
    r"版本日志|更新日志|版本说明|更新说明|release notes|changelog",
    r"云端录制|云录制|在线录制|cloud recording",
    r"访问权限|阅读权限|查看权限|查阅权限|查看许可|view access",
    r"转移所有权|移交所有权|更换所有者|转让所有权|transfer ownership",
))
_QUESTION_WORDS = {"可以", "是否", "如何", "什么", "几个", "多少", "哪个", "哪些", "能否",
                   "支持", "请问", "怎么", "对比", "比较", "需要", "the", "and", "can"}


def _tokens(text):
    """Retain repetition for BM25 term frequency; tokenize Chinese as bigrams."""
    words = re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", normalize("NFKC", text).casefold())
    for word in words:
        if word.isascii() or len(word) == 1:
            yield word
        else:
            for k in range(len(word) - 1):
                yield word[k:k + 2]


def lexical_terms(text: str) -> set[str]:
    return set(_tokens(text))


def _search_text(value):
    # Split calendar expressions like 本月活动 before producing bigrams and
    # matching aliases, otherwise 月活 is interpreted as an audience metric.
    return re.sub(r"(?<=[月日])(?=活动)", " ", normalize("NFKC", value).casefold())


def load_sources() -> list[dict]:
    with SOURCE_FILE.open(encoding="utf-8-sig") as file:
        try:
            sources = json.load(file)
        except json.JSONDecodeError as exc:
            raise ValueError(f"资料库 JSON 格式错误，第 {exc.lineno} 行第 {exc.colno} 列。") from exc
    return validate_sources(sources)


def validate_sources(sources, *, products=None) -> list[dict]:
    """Validate card identity and product scope before returning independent copies."""
    if not isinstance(sources, list):
        raise ValueError("资料库最外层应为 JSON 数组。")
    supplied = products is not None
    validated = []
    seen_ids = set()
    for index, source in enumerate(sources, start=1):
        label = f"第 {index} 张资料卡"
        if not isinstance(source, dict):
            raise ValueError(f"{label}应为 JSON 对象。")
        if supplied:
            fields = ("id", "product", "title", "url", "date", "text", "tags", "keywords", "source_kind", "requested_url")
            source = {field: source[field] for field in fields if field in source}
            source.setdefault("tags", [])
        else:
            source = dict(source)
        for field in ("id", "product", "title", "url", "date", "text"):
            value = source.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{label}的 {field} 应为非空文本。")
            source[field] = value.strip()
            if field == "id":
                label += f"（{source['id']}）"
        identity = normalize("NFKC", source["id"]).casefold() if supplied else source["id"]
        if supplied and any(c.isspace() or not c.isprintable() for c in identity):
            raise ValueError(f"第 {index} 张资料卡的 id 不能含空白或控制字符。")
        if identity in seen_ids:
            raise ValueError(f"{label}的 id 与已有资料卡重复。")
        seen_ids.add(identity)
        if supplied and source["product"] not in products:
            raise ValueError(f"{label}的产品不属于本次选择。")
        if supplied and "source_kind" in source and not isinstance(source["source_kind"], str):
            raise ValueError(f"{label}的 source_kind 应为文本。")
        for field in ("url", "requested_url") if supplied and "requested_url" in source else ("url",):
            value = source[field]
            try:
                url = urlsplit(value)
                valid_url = url.scheme in {"http", "https"} and bool(url.hostname)
                if supplied:
                    valid_url = (valid_url and url.username is None and url.password is None
                                 and not any(c.isspace() or ord(c) < 32 for c in value))
            except (ValueError, TypeError, AttributeError):
                valid_url = False
            if not valid_url:
                raise ValueError(f"{label}的 {field} 应为包含站点名的 HTTP 或 HTTPS 链接。")
        for field in ("tags", "keywords"):
            if field == "keywords" and field not in source:
                continue
            values = source.get(field)
            if not isinstance(values, list) or (field == "tags" and not supplied and not values):
                raise ValueError(f"{label}的 {field} 应为文本数组；预置卡的 tags 至少需要一项。")
            for position, value in enumerate(values, start=1):
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{label}的 {field} 第 {position} 项应为非空文本。")
            source[field] = [value.strip() for value in values]
        validated.append(source)
    return validated


def search_sources(sources: list[dict], product: str, query: str, *, strategy=None) -> list[dict]:
    """Return up to three candidate cards. Full excerpts require read_source."""
    product = product.strip()
    query = _search_text(query).strip()
    if product:
        name = normalize("NFKC", product).casefold()
        if name.isascii():
            query = re.sub(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", " ", query).strip()
        else:
            query = query.replace(name, " ").strip()
    pool = [s for s in sources if not product or product == s["product"]]
    query_terms = lexical_terms(query) - _QUESTION_WORDS
    if not pool or not query_terms:
        return []

    wanted_dimensions = {
        dimension
        for dimension, aliases in DIMENSION_ALIASES.items()
        if any(alias in query for alias in aliases)
    }
    if TEXT_ANCHOR.search(query) and LISTEN_FROM_ANCHOR.search(query):
        wanted_dimensions.add("回听原话")
    concepts = [pattern for pattern in _CONCEPTS if pattern.search(query)]
    documents = []
    frequency = Counter()
    for source in pool:
        fields = set(source["tags"] + source.get("keywords", []))
        body = " ".join((source["title"], source["text"], *sorted(fields)))
        body = _search_text(body)
        counts = Counter(_tokens(body))
        frequency.update(counts.keys())
        documents.append((source, fields, body, counts))
    average = sum(counts.total() for _, _, _, counts in documents) / len(pool) or 1

    # BM25 saturates repeated terms and compensates for long web excerpts.
    k1, b = 1.2, 0.75
    weights = {term: math.log((len(pool) + 1) / (frequency[term] + 0.5))
               for term in sorted(query_terms) if frequency[term]}
    ranked = []
    for source, fields, body, counts in documents:
        norm = k1 * (1 - b + b * counts.total() / average)
        score = sum(idf * (k1 + 1) * counts[t] / (counts[t] + norm)
                    for t, idf in weights.items() if t in counts)
        score += 5 * len(wanted_dimensions.intersection(source["tags"]))
        score += 3 * sum(bool(pattern.search(body)) for pattern in concepts)
        score += 2 * sum(_search_text(word) in query for word in fields)
        if query in body:
            score += 1
        if score:
            ranked.append((score, source))

    ranked.sort(key=lambda item: -item[0])
    from semantic_retrieval import select_candidates
    selected = select_candidates(query, pool, [card for _, card in ranked], strategy)
    return [
        {key: source[key] for key in ("id", "product", "title", "tags")}
        for source in selected
    ]


def read_source(sources: list[dict], source_id: str) -> dict | None:
    return next((source for source in sources if source["id"] == source_id), None)
