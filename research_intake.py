"""Resolve selected products and collect documents appropriate to the question."""

import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, urlunsplit

import requests

from web_sources import WebSourceError, collect_web_sources_with_diagnostics
from market_evidence import market_cards, market_product_name
from market_intent import is_mau_dimension, is_rate_dimension
from market_routing import metric_kind, usable_market_excerpt
from research_scope import validate_products
from source_discovery import discover_market_sources, discover_product_pages


WIKIDATA = "https://www.wikidata.org/w/api.php"
APP_STORE = "https://itunes.apple.com/search"
VIDEO_SITES = {
    "腾讯视频": "https://v.qq.com/",
    "tencent video": "https://v.qq.com/",
    "爱奇艺": "https://www.iqiyi.com/",
    "爱奇艺视频": "https://www.iqiyi.com/",
    "iqiyi": "https://www.iqiyi.com/",
}
# These publisher pages supplement the directory when it points to a former
# domain or lists a suite without its individual products. Read them at run time.
_SUITE_PAGES = {
    "飞书文档": ("https://www.feishu.cn/product/docs", "https://www.feishu.cn/service?tab=free",
              "https://www.feishu.cn/hc/zh-CN/articles/360049067600"),
    "notion": ("https://www.notion.com/", "https://www.notion.com/zh-CN/pricing",
               "https://www.notion.com/zh-cn/help/understanding-block-usage"),
}
_PLANS = re.compile(r"免费|付费|价格|定价|套餐|权限|成员|pricing|permission|plans?", re.I)


def _suite_pages(product, context):
    key = _name(product)
    if key == "飞书云文档":
        key = "飞书文档"
    if key == "notion" and not re.search(r"文档|笔记|协作|团队|成员|工作区", context):
        return ()
    return _SUITE_PAGES.get(key, ())
SOFTWARE = re.compile(
    r"\b(software|app|application|editor|platform|web service|online tool|"
    r"search engine|productivity tool|note[- ]taking|browser|database system|"
    r"chatbot|office suite|collaboration tool|reference manager|editing tool|"
    r"graphics program|video game|streaming service|social network(?:ing service)?)\b|"
    r"软件|軟體|应用程序|應用程式|编辑器|編輯器|平台|笔记工具|协作工具|搜索引擎|浏览器|瀏覽器", re.I
)
ORGANIZATION = re.compile(r"\b(?:software company|software publisher|software developer|technology company)\b|软件公司|軟體公司", re.I)


class DiscoveryIssue(ValueError):
    pass


class DirectoryUnavailable(ValueError):
    pass


def _name(value):
    value = unicodedata.normalize("NFKC", str(value)).casefold().strip()
    return re.sub(r"[\s_-]+", " ", value)


def _lookup(endpoint, params):
    response = requests.get(endpoint, params=params, timeout=(4, 8), allow_redirects=False,
                            headers={"User-Agent": "CompetitiveResearchAssistant/0.4 (product website lookup)",
                                     "Accept": "application/json"})
    if response.status_code != 200:
        raise DirectoryUnavailable("公开产品目录暂时无法读取")
    return response.json()


def _website(raw):
    if not isinstance(raw, str):
        return None
    try:
        parts = urlsplit(raw.strip())
        if (parts.scheme.lower() not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443) or any(ch.isspace() for ch in raw)):
            return None
        return urlunsplit(("https", parts.netloc, parts.path or "/", parts.query, ""))
    except ValueError:
        return None


def _unique_site(urls):
    urls = list(dict.fromkeys(filter(None, urls)))
    hosts = {urlsplit(url).hostname.lower().removeprefix("www.") for url in urls}
    if len(hosts) > 1:
        raise DiscoveryIssue("目录列出了多个网站，请填入你要研究的产品官网")
    return urls[0] if urls else None


def _wikidata_site(product, language, context=""):
    result = _lookup(WIKIDATA, dict(action="wbsearchentities", search=product, language=language,
                                    uselang=language, limit=12, type="item", format="json"))
    if "search" not in result:
        raise DirectoryUnavailable("公开产品目录暂时无法读取")
    candidates = []
    for item in result["search"]:
        description = item.get("description", "")
        if not SOFTWARE.search(description) or ORGANIZATION.search(description):
            continue
        names = [item.get("label", ""), *item.get("aliases", []), item.get("match", {}).get("text", "")]
        if any(_name(re.sub(r"\s*\([^()]+\)$", "", n)) == _name(product) for n in names):
            if re.fullmatch(r"Q\d+", item.get("id", "")):
                candidates.append((item["id"], description))
    if len(candidates) > 1 and re.search(r"软件|工具|开源|许可证|licen[cs]e", context, re.I):
        tools = [(qid, desc) for qid, desc in candidates
                 if not re.search(r"\bvideo game\b|电子游戏|電玩遊戲", desc, re.I)]
        if tools and not re.search(r"游戏|遊戲|\bgame\b", context, re.I):
            candidates = tools
    candidates = list(dict.fromkeys(qid for qid, _ in candidates))
    if len(candidates) > 1:
        raise DiscoveryIssue("查到多个同名软件，请填入你要研究的产品官网")
    if not candidates:
        return None
    entity = candidates[0]
    claims = _lookup(WIKIDATA, dict(action="wbgetclaims", entity=entity, property="P856", format="json"))
    current = [row for row in claims.get("claims", {}).get("P856", [])
               if row.get("rank") != "deprecated" and "P582" not in row.get("qualifiers", {})]
    for rank in ("preferred", "normal"):
        site = _unique_site(_website(r.get("mainsnak", {}).get("datavalue", {}).get("value"))
                            for r in current if r.get("rank") == rank)
        if site:
            return site, f"Wikidata 的软件条目 {entity}"
    return None


def _app_store_site(product, language, *, context=""):
    result = _lookup(APP_STORE, dict(term=product, country="cn" if language == "zh" else "us",
                                    entity="software", media="software", limit=8))
    matches = []
    listings = []
    for row in result.get("results", []):
        title = row.get("trackName", "")
        if context:
            described = f"{title} {row.get('description', '')}"
            collaboration = r"collabora|workspace|shared documents|team workspace|文档协作|团队协[作同]"
            if not re.search(collaboration, described, re.I):
                continue
        head = re.split(r"\s+[-–—|]\s+|[:：]", title, maxsplit=1)[0]
        site = _website(row.get("sellerUrl"))
        exact = _name(product) in {_name(title), _name(head)}
        named_feature = (len(head.strip()) >= 2 and _name(product).startswith(_name(head))
                         and _name(product) in _name(row.get("description", "")))
        if not (exact or named_feature) or not row.get("artistId"):
            continue
        listing = _website(row.get("trackViewUrl"))
        if listing and urlsplit(listing).hostname == "apps.apple.com" and str(row.get("trackId", "")).isdigit():
            listings.append((row["artistId"], listing))
        if site and exact:
            matches.append((row["artistId"], site))
    if len({artist for artist, _ in matches + listings}) > 1:
        raise DiscoveryIssue("应用商店出现多个同名发行方，请填入产品官网")
    site = _unique_site(url for _, url in matches)
    # A publisher's corporate homepage can serve many apps. Only accept its
    # suggested link when the product name also appears in the URL.
    key = re.sub(r"[\W_]", "", _name(product))
    if site and len(key) >= 3 and key in re.sub(r"[\W_]", "", (urlsplit(site).hostname + urlsplit(site).path).casefold()):
        return site, "App Store 同名应用的发行方网站"
    if len(listings) == 1:
        if site and not product.isascii():
            return site, "App Store 发行方为同名产品提交的网页"
        return listings[0][1], "App Store 上可确认产品身份的发行方介绍页"
    return None


def discover_official_site(product, context=""):
    if suite := _suite_pages(product, context):
        return suite[0], "已核对的产品官网记录"
    known_site = VIDEO_SITES.get(_name(product))
    if known_site:
        return known_site, "已核对的产品官网记录"
    language = "zh" if re.search(r"[\u3400-\u9fff]", product) else "en"
    unavailable = False
    for directory in (_wikidata_site, _app_store_site):
        try:
            match = (directory(product, language, context) if directory == _wikidata_site
                     else directory(product, language))
        except DiscoveryIssue:
            if directory == _wikidata_site and context and re.search(
                    r"文档|协作|团队|成员", context):
                # A product-store listing can disambiguate software when its title
                # also describes the requested use (e.g. a note-taking app).
                try:
                    store = _app_store_site(product, language, context=context)
                except (requests.RequestException, DirectoryUnavailable):
                    store = None
                if store:
                    return store
            raise
        except (requests.RequestException, ValueError):
            unavailable = True
            continue
        if match:
            return match
    message = "目录未能返回可确认的官网" if unavailable else "没有找到能确认身份的同名工具官网"
    raise DiscoveryIssue(message + "，请填入该产品的官网或帮助页")


def _collect_product_pages(product, urls, dimensions, seed_cards):
    notes = []
    existing = []
    if not urls:
        existing = [dict(card, product=product) for card in seed_cards if _name(card["product"]) == _name(product)]
        if existing and (not any(c.get("text") for c in existing) or all(
                any(d in card.get("tags", []) for card in existing) for d in dimensions)):
            return existing, [f"{product} 使用资料库中已核对的 {len(existing)} 张卡。"]
        try:
            site, directory = discover_official_site(product, " ".join(dimensions))
        except DiscoveryIssue as exc:
            return existing, [f"{product}：{exc}。"]
        except (requests.RequestException, DirectoryUnavailable, TimeoutError):
            return existing, [f"{product}：查询产品目录失败。" + ("已保留本地资料。" if existing else "本次没有本地资料。")]
        urls = [site]
        notes.append(f"{product}：通过 {directory} 找到 {site} 。")
        if urlsplit(site).hostname != "apps.apple.com" and any(_PLANS.search(d) for d in dimensions):
            try:
                candidates, discovery_notes = discover_product_pages(product, site, dimensions)
            except (requests.RequestException, TimeoutError):
                candidates, discovery_notes = [], [f"{product}：补查详情页失败，继续使用已知来源。"]
            suite = _suite_pages(product, " ".join(dimensions))
            urls = list(dict.fromkeys([*suite[1:], *[c["url"] for c in candidates], *urls]))[:4]
            notes.extend(discovery_notes)
    else:
        notes.append(f"{product}：按你填写的网址读取页面。")
    try:
        cards, issues = collect_web_sources_with_diagnostics(product, urls, dimensions)
    except WebSourceError as exc:
        cards, issues = [], [str(exc)]
    except (requests.RequestException, TimeoutError):
        cards, issues = [], ["读取网页失败，保留已有资料。"]
    return existing + cards, notes + [f"{product}：{issue}" for issue in issues]


def _public_market_pages(product, dimensions, scenario, urls):
    notes = []
    if not urls:
        candidates, notes = discover_market_sources(product, dimensions, scenario)
        urls = [c["url"] for c in candidates][:4]
    if not urls:
        return [], notes
    try:
        pages, issues = collect_web_sources_with_diagnostics(product, urls, dimensions)
    except WebSourceError as exc:
        pages, issues = [], [str(exc)]
    usable = [c for c in pages if usable_market_excerpt(c, product, dimensions, scenario)]
    if pages and not usable:
        notes.append(f"{product}：候选网页的原文没有同时给出可归属到该产品、符合问题的指标和数值。")
    return usable, notes + [f"{product}：{issue}" for issue in issues]


def _collect_product(product, urls, dimensions, seed_cards, scenario):
    market = [d for d in dimensions if metric_kind(d)]
    if not market:
        return _collect_product_pages(product, urls, dimensions, seed_cards)

    other = [d for d in dimensions if d not in market]
    cards = market_cards(product, market, scenario)
    if not urls:
        known_ids = {card["id"] for card in cards}
        for card in seed_cards:
            if card["product"] != product or card["id"] in known_ids or card.get("source_kind") == "market_report":
                continue
            if usable_market_excerpt(card, product, market, scenario):
                cards.append(card)
                known_ids.add(card["id"])
    remaining = list(urls)
    if urls:
        # An explicitly selected source takes priority. A known report URL can
        # reuse its checked snapshot even when the original is a PDF.
        selected = {url.partition("#")[0] for url in urls}
        cards = [c for c in cards if c["url"].partition("#")[0] in selected]
        known = {c["url"].partition("#")[0] for c in cards}
        remaining = [url for url in urls if url.partition("#")[0] not in known]
    notes = []
    if any(c.get("source_kind") == "market_report" for c in cards):
        notes.append(f"{product}：采用已核对的公开报告摘录，统计月份见来源标题。")
    covered = {d for c in cards for d in c["tags"]}
    if re.search(r"最新|最近|当前|目前|实时", scenario):
        covered.clear()
    missing = [d for d in market if d not in covered]
    # An undefined ratio cannot be searched or calculated consistently.
    searchable = [d for d in missing if not is_rate_dimension(d)
                  or re.search(r"分母|注册用户|安装用户|日活.*月活|/|÷", f"{d} {scenario}")]
    if (remaining or not urls) and searchable:
        pages, findings = _public_market_pages(product, searchable, scenario, remaining)
        cards.extend(pages)
        notes.extend(findings)
    if not cards and any(is_mau_dimension(d) for d in market):
        notes.append(f"{product}：未取得符合所选时间和口径的月活跃用户数。")
    if any(is_rate_dimension(d) for d in market):
        notes.append(f"{product}：月活率需要明确分母及同期、同范围的数据。可填写披露该口径的报告网页。")
    if other:
        pages, page_notes = _collect_product_pages(product, urls, other, seed_cards)
        seen = {c["id"] for c in cards}
        cards.extend(c for c in pages if c["id"] not in seen)
        notes.extend(page_notes)
    return cards, notes


def prepare_research_sources(products, urls_by_product, dimensions, seed_cards, *, scenario="", allow_empty=False):
    products = validate_products(products)
    context = " ".join(dimensions)
    identities = [market_product_name(p) or next(iter(_suite_pages(p, context)), None) for p in products]
    sites = [site for site in identities if site]
    if len(set(sites)) != len(sites):
        raise ValueError("名单中有多个名称指向同一款产品，请合并后再研究。")
    with ThreadPoolExecutor(max_workers=min(4, len(products))) as executor:
        tasks = [executor.submit(_collect_product, product, urls_by_product.get(product, []),
                                 dimensions, seed_cards, scenario) for product in products]
        results = []
        for product, task in zip(products, tasks):
            try:
                results.append(task.result())
            except (requests.RequestException, WebSourceError, DirectoryUnavailable, DiscoveryIssue, TimeoutError):
                results.append(([], [f"{product}：本次读取公开来源失败，可补充具体页面再试。"]))
    cards = []
    notes = []
    for product, (found, notices) in zip(products, results):
        cards.extend(found)
        notes.extend(notices)
        if not found:
            notes.append(f"{product}：本次缺少可用证据，报告中该产品的结论将标为待核实。")
    only_market = bool(dimensions) and all(metric_kind(d) for d in dimensions)
    if not cards and not only_market and not allow_empty:
        label = "两款工具" if len(products) == 2 else "所选产品"
        raise ValueError(f"{label}均未取得可引用资料。可分别填写公开帮助页或功能页后重试。\n" + "\n".join(notes))
    if len({card["id"] for card in cards}) != len(cards):
        raise ValueError("来源编号重复，请更换重复的页面后重试。")
    return cards, notes
