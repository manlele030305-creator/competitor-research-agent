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


def lexical_terms(text: str) -> set[str]:
    """Use Latin words and adjacent Chinese characters, including mixed-format file names."""
    words = re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", normalize("NFKC", text).casefold())
    terms = set()
    for word in words:
        if word.isascii() or len(word) == 1:
            terms.add(word)
        else:
            terms.update(word[k:k + 2] for k in range(len(word) - 1))
    return terms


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


def search_sources(sources: list[dict], product: str, query: str) -> list[dict]:
    """Return up to three candidate cards. Full excerpts require read_source."""
    product = product.strip()
    query = normalize("NFKC", query).casefold().strip()
    if not query:
        return []

    wanted_dimensions = {
        dimension
        for dimension, aliases in DIMENSION_ALIASES.items()
        if any(alias in query for alias in aliases)
    }
    if TEXT_ANCHOR.search(query) and LISTEN_FROM_ANCHOR.search(query):
        wanted_dimensions.add("回听原话")
    pool = [s for s in sources if not product or product == s["product"]]
    indexed = [
        lexical_terms(" ".join([s["title"], s["text"], *s["tags"], *s.get("keywords", [])]))
        for s in pool
    ]
    frequency = Counter(t for terms in indexed for t in terms)
    query_terms = lexical_terms(query.replace(product.casefold(), "") if product else query)
    ranked = []
    for source, terms in zip(pool, indexed):
        tags = source.get("tags", [])
        score = 5 * len(wanted_dimensions.intersection(tags))
        for keyword in source.get("keywords", []) + tags:
            if keyword.casefold() in query:
                score += 2
        if query in (source["title"] + source["text"]).casefold():
            score += 1
        # Rare terms distinguish clauses such as download rights and file formats.
        shared = query_terms & terms
        score += sum(math.log((len(pool) + 1) / frequency[t]) for t in sorted(shared))
        if score:
            ranked.append((score, source))

    ranked.sort(key=lambda item: -item[0])
    return [
        {key: source[key] for key in ("id", "product", "title", "tags")}
        for score, source in ranked[:3]
    ]


def read_source(sources: list[dict], source_id: str) -> dict | None:
    return next((source for source in sources if source["id"] == source_id), None)
