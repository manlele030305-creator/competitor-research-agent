"""Find candidate public originals. Only a subsequent read of the URL is evidence."""

import json
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from calendar import month_name
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from web_sources import (WebSourceError, _Page, _clean_url, _decode, _detail_links, _query_terms,
                         _read_url, _tokens)


_BING_WEB = "https://www.bing.com/search"
_BING_NEWS = "https://www.bing.com/news/search"
_EDGAR = "https://efts.sec.gov/LATEST/search-index"
_PR_NEWSWIRE = "https://www.prnewswire.com/search/news/"
_INDEX_LIMIT = 800_000
_INDEX_SECONDS = 12
_REPORT_SITES = {
    "sec.gov": "监管披露", "hkexnews.hk": "港交所公告", "cninfo.com.cn": "巨潮资讯公告",
    "sse.com.cn": "上交所公告", "szse.cn": "深交所公告", "londonstockexchange.com": "交易所公告",
    "stats.gov.cn": "统计机构", "census.gov": "统计机构", "ec.europa.eu": "欧盟公开资料",
    "questmobile.com.cn": "QuestMobile 研究报告", "data.ai": "行业研究机构",
    "sensortower.com": "Sensor Tower 研究报告", "similarweb.com": "Similarweb 统计资料",
    "prnewswire.com": "美通社企业发布渠道", "businesswire.com": "Business Wire 企业发布渠道",
    "globenewswire.com": "GlobeNewswire 企业发布渠道",
}
_METRICS = (
    (r"月活|每月活跃|\bmau[s]?\b|monthly active", "monthly active users", "月活跃用户"),
    (r"日活|\bdau[s]?\b|daily active", "daily active users", "日活跃用户"),
    (r"周活|\bwau[s]?\b|weekly active", "weekly active users", "周活跃用户"),
    (r"订阅|会员|付费用户|subscribers", "subscribers", "付费用户"),
    (r"收入|营收|revenue", "revenue", "营收"),
    (r"份额|占有率|market share", "market share", "市场份额"),
    (r"下载|downloads?", "downloads", "下载量"),
    (r"注册用户|registered users", "registered users", "注册用户"),
    (r"用户规模|用户数量|用户总数|user base", "users", "用户规模"),
    (r"市场规模|market size", "market size", "市场规模"),
)


def _index(endpoint, params):
    """Only fixed provider endpoints. Never fetch any URL in their search results here."""
    deadline = time.monotonic() + _INDEX_SECONDS
    with requests.get(endpoint, params=params, stream=True, allow_redirects=False, timeout=(4, 6),
                      headers={"User-Agent": "CompetitiveResearchAssistant/1.0 (public research discovery)"}) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("目录未返回结果")
        data = bytearray()
        for chunk in response.iter_content(32768):
            if time.monotonic() >= deadline or len(data) + len(chunk) > _INDEX_LIMIT:
                raise ValueError("目录响应超时或过大")
            data.extend(chunk)
        return bytes(data)


def _key(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def _named(name, value):
    parts = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name).casefold())
    if not parts:
        return False
    pattern = r"[\W_]*".join(map(re.escape, parts))
    return bool(re.search(r"(?<![a-z0-9])"+pattern+r"(?![a-z0-9])", value.casefold()))


def _host_matches(host, base):
    return bool(base and (host == base or host.endswith("." + base)))


def _rss(endpoint, query):
    data = _index(endpoint, {"q": query, "format": "rss"})
    if b"\x00" in data or re.search(br"<!DOCTYPE|<!ENTITY", data, re.I):
        raise ValueError("不支持的目录格式")
    result = []
    for item in ET.fromstring(data).findall("./channel/item")[:24]:
        link = item.findtext("link") or ""
        parts = urlsplit(link)
        if _host_matches(parts.hostname or "", "bing.com"):
            link = parse_qs(parts.query).get("url", [""])[0]
        try:
            url = _clean_url(link)
        except WebSourceError:
            continue
        result.append((url, (item.findtext("title") or "")[:300]))
    return result


def _press_releases(product, phrase):
    # Search the distributor's own published releases. Titles locate the original
    # but never become evidence, and publisher membership alone does not verify a claim.
    query = f"{product} {phrase}"
    data = _index(_PR_NEWSWIRE, {"keyword": query})
    page = _Page()
    page.feed(_decode(data, "text/html"))
    hits = []
    for href, title in page.links:
        if not title or not _named(product, title) or not re.fullmatch(r"/news-releases/[^/?#]+-\d+\.html", href):
            continue
        if not re.search(r"results|earning|report|users?|subscribers?|revenue|milestone|statistics|业绩|财报|用户|报告", title, re.I):
            continue
        hits.append((urljoin(_PR_NEWSWIRE, href), title))
    return hits


def _metrics(question):
    return [(en, zh) for pattern, en, zh in _METRICS if re.search(pattern, question, re.I)]


def _report_type(url, product, official_host):
    parts = urlsplit(url)
    host = parts.hostname
    if _host_matches(host, official_host):
        return "已定位的产品网站"
    for base, label in _REPORT_SITES.items():
        if _host_matches(host, base):
            return label
    # This is a candidate only. A matching name in a hostname does not establish ownership.
    key = _key(product)
    if len(key) >= 3 and key in _key(host) and re.search(
            r"investor|(?:^|\.)ir\.|press-release|newsroom|financial-results|statistics|transparency", url, re.I):
        return "同名发布方页面（身份待核）"
    return ""


def _candidate(url, title, channel):
    return {"url": url, "title": title, "publisher": urlsplit(url).hostname, "channel": channel}


def _edgar(product, phrase, years):
    # Search filings (including exhibits). Build the archive URL only from validated EDGAR identifiers.
    safe_name = re.sub(r'["\\]', " ", product).strip()[:100]
    params = {"q": f'"{safe_name}" "{phrase}"', "forms": "8-K,6-K,10-Q,10-K,20-F"}
    if years:
        params["startdt"] = f"{min(years)}-01-01"
        params["enddt"] = min(date.today().isoformat(), f"{max(years)+1}-12-31")
    hits = json.loads(_index(_EDGAR, params)).get("hits", {}).get("hits", [])
    rows = []
    for hit in hits:
        source = hit.get("_source", {})
        match = re.fullmatch(r"(\d{10}-\d{2}-\d{6}):([A-Za-z0-9_.-]+\.html?)", hit.get("_id", ""), re.I)
        ciks = source.get("ciks") or []
        if not match or not ciks or not re.fullmatch(r"\d{1,10}", str(ciks[0])):
            continue
        accession, document = match.groups()
        url = f"https://www.sec.gov/Archives/edgar/data/{int(ciks[0])}/{accession.replace('-', '')}/{document}"
        names = " ".join(source.get("display_names") or [])
        form = str(source.get("file_type") or source.get("form") or "")
        filing_date = str(source.get("file_date") or "")
        title = f"{names} · {form} · {filing_date}"
        score = 6 + 8 * _named(product, names) + 2 * ("EX-99" in form)
        score += 3 * (not years or filing_date[:4] in {str(y) for y in years})
        rows.append((score, filing_date, _candidate(url, title, "SEC EDGAR 监管披露")))
    return rows


def _parallel(jobs):
    results, notes = [], []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        pending = [(label, pool.submit(fn, *args)) for label, fn, args in jobs]
        for label, task in pending:
            try:
                results.append((label, task.result()))
            except (requests.RequestException, ValueError, ET.ParseError, TypeError, KeyError):
                notes.append(f"{label} 暂时无法提供检索结果。")
    return results, notes


def discover_market_sources(product, dimensions, scenario="", *, official_site=None, limit=4):
    """Return (candidate dictionaries, diagnostics), without treating a search hit as evidence."""
    question = " ".join([*dimensions, scenario])
    metrics = _metrics(question)
    years = [int(y) for y in re.findall(r"(?<!\d)(20\d{2})(?!\d)", question)]
    years = [y for y in years if y <= date.today().year]
    zh = bool(re.search(r"[\u3400-\u9fff]", product))
    terms = " ".join(m[1 if zh else 0] for m in metrics) or " ".join(dimensions)[:90]
    months = re.findall(r"(?:20\d{2})\s*(?:年|[-/.])\s*(1[0-2]|0?[1-9])(?:月|(?!\d))", question)
    period = " ".join([*map(str, sorted(set(years))), *dict.fromkeys(m+"月" if zh else month_name[int(m)] for m in months)])
    region = re.findall(r"中国大陆|中国|美国|全球|海外|日本|欧洲|东南亚|亚太|\b(?:China|global|worldwide|Europe|US|India)\b", question, re.I)
    query = " ".join(filter(None, [product, terms, period, " ".join(dict.fromkeys(region)),
                                   "报告 公告" if zh else "investor financial results"]))
    official_host = (urlsplit(official_site).hostname or "").removeprefix("www.") if official_site else ""
    jobs = [("Bing 网页目录", _rss, (_BING_WEB, query)), ("Bing 新闻目录", _rss, (_BING_NEWS, query))]
    # A release about a reporting month can be indexed under its later release
    # date. Keep a parallel, date-neutral query; the caller screens the actual
    # article against the original requested period before admitting evidence.
    if period or region:
        broad = f"{product} {terms} " + ("报告 公告" if zh else "investor financial results")
        jobs.append(("Bing 新闻目录（不限日期）", _rss, (_BING_NEWS, broad)))
    if metrics and not zh:
        jobs.append(("SEC EDGAR", _edgar, (product, metrics[0][0], years)))
        jobs.append(("美通社公告目录", _press_releases, (product, metrics[0][0])))
    groups, notes = _parallel(jobs)
    ranked = []
    for label, hits in groups:
        if label == "SEC EDGAR":
            ranked.extend(hits)
            continue
        for index, (url, title) in enumerate(hits):
            channel = _report_type(url, product, official_host)
            material = _key(title + " " + url)
            if not channel or not _named(product, title+" "+url) or len(urlsplit(url).path.strip("/")) < 2:
                continue
            score = 5 + 3 * any(_key(name) in material for pair in metrics for name in pair)
            score += 2 * bool(re.search(r"report|results|earnings|财报|业绩|研报|报告", url+" "+title, re.I))
            score += 2 * any(str(y) in material for y in years)
            platforms = re.findall(r"\b(?:PC|Android|iOS|desktop|mobile)\b|移动端|电脑端", question, re.I)
            score += 5 * any(_named(p, title) for p in platforms)
            ranked.append((score - index/100, "", _candidate(url, title, channel)))
    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    ordered = {}
    for _, _, hit in ranked:
        ordered.setdefault(hit["url"], hit)
    # Avoid letting filings crowd out the issuer's own announcement or a primary statistical series.
    channels = {}
    for hit in ordered.values():
        channels.setdefault(hit["publisher"], []).append(hit)
    limit = max(0, min(limit, 8))
    result = []
    for rank in range(limit):
        for rows in channels.values():
            if rank < len(rows) and len(result) < limit:
                result.append(rows[rank])
    if not result:
        notes.append("没有检索到可定位的披露文件、统计报告或发布方原文。")
    return result, notes


def discover_product_pages(product, site, dimensions):
    """Look for relevant pages only on an already identified product's host and its subdomains."""
    root = _clean_url(site)
    host = urlsplit(root).hostname.removeprefix("www.")
    terms = _query_terms(dimensions)
    keywords = sorted(terms & set("pricing plans privacy security export offline models".split()))
    query = f"site:{host} {product} " + (" ".join(keywords) or " ".join(dimensions)[:90])
    def linked_pages():
        final, media, body = _read_url(root, {host}, time.monotonic() + _INDEX_SECONDS)
        page = _Page()
        page.feed(_decode(body, media))
        page.close()
        labels = {urljoin(final, href): title for href, title in page.links}
        return [(url, labels.get(url, "")) for url in _detail_links(page, final, terms)[:4]]

    groups, notes = _parallel([("官网导航", linked_pages, ()), ("Bing 官网索引", _rss, (_BING_WEB, query))])
    hits = []
    for channel, rows in groups:
        for url, title in rows:
            parts = urlsplit(url)
            if _host_matches(parts.hostname, host) and parts.path.strip("/") and url != root:
                shared = terms & _tokens(parts.path + " " + title)
                help_page = re.search(r"help|documentation|(?:^|[/ .])docs(?:[/ .]|$)|帮助|文档", url + " " + title, re.I)
                if shared or (channel == "官网导航" and help_page):
                    hits.append((len(shared) + (channel == "官网导航"), _candidate(url, title, "已定位的产品网站")))
    hits.sort(key=lambda row: row[0], reverse=True)
    unique = {}
    for _, hit in hits:
        unique.setdefault(hit["url"], hit)
    return list(unique.values())[:3], notes
