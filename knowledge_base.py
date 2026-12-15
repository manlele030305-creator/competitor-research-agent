"""Dated video-platform evidence, with transactional revisions and source checks."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urljoin, urlsplit

import requests

from market_evidence import market_cards, market_product_name
from web_sources import _Page, _decode


ROOT = Path(__file__).resolve().parent
APPS = {458318329: "腾讯视频", 393765873: "爱奇艺", 629774477: "芒果TV", 336141475: "优酷视频"}
PLATFORMS = tuple(APPS.values())
CHECKED = "2026-12-06"
IR_HOST = "ir.iqiyi.com"
IR_INDEX = f"https://{IR_HOST}/news-releases"
SEC_FILINGS = "https://data.sec.gov/submissions/CIK0001722608.json"
QUARTERS = ("first", "second", "third", "fourth")
TENCENT_AGREEMENT = "https://rule.tencent.com/rule/399ab3d0-4989-4f34-9d7b-99c579b4cbdf"
TENCENT_DOCUMENT = "https://rule.tencent.com/rule_out_api/domestic/web/info"
MIIT_ALGORITHM = ("https://www.miit.gov.cn/gyhxxhb/jgsj/cyzcyfgs/bmgz/xxtxl/art/2022/"
                  "art_336d2f9477e04e76bdc7372d58dd298c.html")


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@contextmanager
def database():
    path = Path(os.environ.get("RESEARCH_KB_DB") or ROOT / ".runtime" / "knowledge.sqlite3")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=20)) as db:
        db.row_factory = sqlite3.Row
        with db:
            yield db


_FEATURE_CHANGE = re.compile(
    r"(?:新增|上线|新支持|开放|增加|改版|调整|升级|优化|支持|改为|移至).{0,18}"
    r"(?:功能|模式|界面|入口|字幕|倍速|投屏|清晰度|评论|回复|弹幕|通知|搜索|同步|缓存|下载|播放|登录)"
    r"|(?:评论区|消息中心|播放器|搜索页|首页|导航栏|弹幕|投屏|字幕|播放页|下载页|会员页).{0,14}"
    r"(?:新增|调整|改版|上线|支持|升级|优化|改为|移至)"
)
_CONTENT_PROMO = re.compile(r"《[^》\n]+》|开播|独播|热播|追剧|大片|首播|上线新剧")
_FEATURE_REQUEST = re.compile(r"新功能|功能(?:上新|更新|迭代|变化|改动|升级)|(?:新增|更新).{0,8}功能|改版")
_FEATURE_TYPES = ("功能迭代", "功能与内容")


def _classify_release(card):
    """Classify existing snapshots on read without changing their stored quotes or revision."""
    if card["category"] != "更新日志":
        return card
    text = card["text"]
    promotion = bool(_CONTENT_PROMO.search(text))
    # Titles often contain UI nouns. Only consider the publisher's description.
    description = re.sub(r"《[^》\n]*》", "", text)
    if _FEATURE_CHANGE.search(description):
        kind = "功能与内容" if promotion else "功能迭代"
    elif promotion:
        kind = "内容上新"
    elif re.search(r"修复|修正|稳定性|优化体验|性能优化|问题优化|已知问题", text):
        kind = "体验维护"
    else:
        kind = "未分类"
    card["release_kind"] = kind
    for field in ("tags", "keywords"):
        if field in card:
            terms = [t for t in card[field] if t != "新功能"]
            if kind in _FEATURE_TYPES:
                terms.append("新功能")
            card[field] = terms
    return card


def _release(raw):
    app_id = raw["trackId"]
    product = APPS[app_id]
    version, notes = raw["version"], raw["releaseNotes"].strip()
    released = datetime.fromisoformat(raw["currentVersionReleaseDate"].replace("Z", "+00:00")).date()
    if not notes or not re.fullmatch(r"[\d.]{1,25}", version) or released > date.today():
        raise ValueError("开发者版本、发布日期或更新说明无效。")
    return _classify_release(dict(
        id=f"K-IOS-{app_id}", product=product, category="更新日志",
        title=f"{product} iOS {version} · 开发者版本说明", period=released.isoformat(),
        text=notes[:500], tags=["版本日志", "更新日志", "版本更新", "更新内容"],
        url=f"https://apps.apple.com/cn/app/id{app_id}",
    ))


@lru_cache(maxsize=1)
def _seeds():
    def read(name):
        return json.loads((ROOT / "data" / name).read_text(encoding="utf-8"))
    rows = read("video_knowledge.json")
    rows.extend(_release(raw) for raw in read("video_releases.json"))
    for name in PLATFORMS:
        card, = market_cards(name, ["月活跃用户数"])
        rows.append(dict(card, category="行业报告"))
    return rows


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def searchable_terms(terms):
    bookkeeping = {"start", "end", "val", "accn", "fy", "fp", "filed", "frame", "form"}
    return [t for t in terms if t.casefold() not in bookkeeping]


def initialize():
    with database() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS revisions(
              source TEXT NOT NULL, revision INTEGER NOT NULL, observed TEXT NOT NULL, card TEXT NOT NULL,
              PRIMARY KEY(source,revision));
            CREATE TABLE IF NOT EXISTS checks(
              source TEXT PRIMARY KEY, checked TEXT NOT NULL, ok INTEGER NOT NULL, detail TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS verified_terms(
              source TEXT NOT NULL, revision INTEGER NOT NULL, terms TEXT NOT NULL,
              PRIMARY KEY(source,revision));
        """)
        for row in _seeds():
            card = dict(row)
            card.pop("anchor", None)
            card.setdefault("date", CHECKED)
            card.setdefault("keywords", list(card["tags"]))
            card.setdefault("source_kind", "web_excerpt")
            db.execute("INSERT OR IGNORE INTO revisions VALUES (?,1,?,?)",
                       (card["id"], card["date"], _dump(card)))


def all_cards():
    initialize()
    with database() as db:
        rows = db.execute("""
            SELECT r.*, c.checked, c.ok, c.detail, v.terms FROM revisions r
            JOIN (SELECT source, MAX(revision) AS revision FROM revisions GROUP BY source) l
              USING(source,revision) LEFT JOIN checks c USING(source)
              LEFT JOIN verified_terms v USING(source,revision) ORDER BY r.source""")
        return [dict(_classify_release(json.loads(row["card"])), revision=row["revision"], observed=row["observed"],
                     verified_terms=searchable_terms(json.loads(row["terms"] or "[]")),
                     last_check=row["checked"], check_ok=row["ok"], check_detail=row["detail"]) for row in rows]


def history(source):
    with database() as db:
        return [(r[0], r[1], _classify_release(json.loads(r[2]))) for r in db.execute(
            "SELECT revision,observed,card FROM revisions WHERE source=? ORDER BY revision DESC", (source,))]


def knowledge_cards(product, dimensions, scenario=""):
    name = market_product_name(product)
    if name is None:
        return []
    result = market_cards(product, dimensions, scenario)
    for row in all_cards():
        if row["product"] not in (name, "行业通用") or row["category"] == "行业报告":
            continue
        terms = [*row["tags"], *row["verified_terms"]]
        if row["category"] == "财报公告":
            terms.extend(["财报", "财务报告"])
        elif row["category"] == "更新日志":
            terms.extend(["更新了", "迭代记录", "发版"])
        tags = []
        for dim in dimensions:
            if row["category"] == "更新日志" and (_FEATURE_REQUEST.search(dim)
                                               or len(dimensions) == 1 and _FEATURE_REQUEST.search(scenario)):
                if row["release_kind"] in _FEATURE_TYPES:
                    tags.append(dim)
            elif any(word.casefold() in dim.casefold() for word in terms):
                tags.append(dim)
        if not tags:
            continue
        # General regulatory requirements do not establish any product's actual compliance.
        if row["product"] == "行业通用" and re.search(r"是否合规|符合规定|违规|已落实", scenario):
            continue
        context = scenario + " ".join(tags)
        if re.search(r"当前|最新|现行|现在|目前", context):
            last = (row["last_check"] or row["date"])[:10]
            if row["check_ok"] == 0 or last != date.today().isoformat():
                continue
        if row["category"] == "财报公告":
            years = set(re.findall(r"(?:19|20)\d{2}", context))
            if re.search(r"当前|最新|本季|今年|去年|实时", context) or any(y not in row["period"] for y in years):
                continue
            def periods(text):
                text = text.upper().translate(str.maketrans("一二三四", "1234"))
                text = re.sub(r"第?([1-4])季(?:度)?", r"Q\1", text)
                return set(re.findall(r"Q[1-4]|[上下]半年|全年|年度|财年", text))
            if periods(context) - periods(row["period"]):
                continue
        card = {k:row[k] for k in ("id", "url", "date", "text", "source_kind", "keywords")}
        card["keywords"] = list(dict.fromkeys([*card["keywords"], *row["verified_terms"]]))
        if row["product"] == "行业通用":
            card["id"] += "-" + str(next(app for app, label in APPS.items() if label == name))
        note = " · 最近抓取失败，沿用历史摘录" if row["check_ok"] == 0 else ""
        if row.get("release_kind"):
            note += " · " + row["release_kind"]
        card.update(product=product, title=f"{row['product']} · {row['title']} · {row['period']}{note}", tags=tags)
        result.append(card)
    return result


class MissingRelease(ValueError):
    """A candidate release was absent. Other errors stop discovery for this source."""


def _fetch(url, *, document=None):
    # Called with known publishers or a same-host vetted IR permalink.
    deadline = time.monotonic() + 18
    options = dict(stream=True, timeout=(6, 10), allow_redirects=False,
                   headers={"User-Agent": "CompetitiveResearchAssistant/1.0"})
    request = requests.get(url, **options) if document is None else requests.post(url, json=document, **options)
    with request as response:
        if response.status_code == 404 or (response.status_code == 302 and response.headers.get("Location") == "/404"):
            raise MissingRelease("来源返回 HTTP 404。")
        if response.status_code != 200:
            raise ValueError(f"来源返回 HTTP {response.status_code}。")
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > 2_000_000 or time.monotonic() > deadline:
                raise ValueError("资料体积或读取时间超过限制。")
        return bytes(data), response.headers.get("Content-Type", "")


def _page(url):
    data, mime = _fetch(url)
    page = _Page()
    page.feed(_decode(data, mime))
    page.close()
    page.flush()
    return page


def _app_update(app_id):
    data, _ = _fetch(f"https://itunes.apple.com/lookup?id={app_id}&country=cn")
    rows = [r for r in json.loads(data)["results"] if r.get("trackId") == app_id]
    if len(rows) != 1:
        raise ValueError("中国区商店未返回匹配的 App ID。")
    return _release(rows[0])


def _clause_update(seed):
    if seed["id"] == "K-TENCENT-FEATURES":
        return _tencent_clause(seed)
    if seed["id"] == "K-CAC-ALGORITHM":
        return _algorithm_clause(seed)
    page = _page(seed["url"])
    plain = " ".join(text for _, _, text in page.blocks)
    anchor = seed.get("anchor")
    if not anchor:
        if re.sub(r"\s+", "", seed["text"]) not in re.sub(r"\s+", "", plain):
            raise ValueError("页面中未找到已核验的原文，保留历史版本待复核。")
        return seed
    match = re.search(re.escape(anchor) + r"[^。]{1,360}。", plain)
    if not match:
        raise ValueError("无法定位完整对应条款，保留历史版本待复核。")
    excerpt = match[0]
    if re.sub(r"\s+", "", excerpt) == re.sub(r"\s+", "", seed["text"]):
        return seed
    return dict(seed, text=excerpt, period="官方页面条款，生效日期待复核")


def _algorithm_clause(seed):
    """Verify article 17 with a co-publisher when the primary site cannot be reached."""
    try:
        page = _page(seed["url"])
    except (requests.RequestException, OSError, ValueError) as primary:
        try:
            page = _page(MIIT_ALGORITHM)
        except (requests.RequestException, OSError, ValueError) as backup:
            raise ValueError(f"网信办（{_source_issue(primary)}），工信部（{_source_issue(backup)}）。") from None
        seed = dict(seed, url=MIIT_ALGORITHM, check_via="工信部公布的第十七条原文")
    text = re.sub(r"\s+", "", page.title + "".join(heading+line for heading, _, line in page.blocks))
    if "互联网信息服务算法推荐管理规定" not in text or "第十七条" + seed["text"] not in text:
        raise ValueError("未能核对规定标题与第十七条原文，保留历史版本待复核。")
    return seed


def _tencent_clause(seed):
    """The public agreement HTML contains only a shell. Read its published document."""
    if seed["url"] != TENCENT_AGREEMENT:
        raise ValueError("腾讯视频协议地址已变更，需要核对协议编号。")
    link = TENCENT_AGREEMENT.rsplit("/", 1)[-1]
    response = json.loads(_fetch(TENCENT_DOCUMENT, document={"link": link})[0])
    if response["code"] != 0:
        raise ValueError("腾讯规则中心未返回已发布的条款。")
    info = response["data"]["info"]
    if (info["ruleName"] != "腾讯视频用户服务协议" or info["state"] != "Have_Released"
            or str(info["validUrl"]) != "1"):
        raise ValueError("腾讯视频协议标题、链接状态或发布状态未通过核验。")
    effective = date.fromisoformat(info["effectTime"])
    if effective > date.today():
        raise ValueError("新协议尚未生效，保留已入库版本。")
    for item in info["section"]:
        text = item["content"]
        clause = re.search(r"(?m)^\s*1\.1\.2\s+(.*?)(?=^\s*1\.1\.3\s|\Z)", text, re.S)
        if clause and seed["text"] in clause[1]:
            return dict(seed, period=f"{effective} 生效的协议", check_via="腾讯规则中心已发布协议第 1.1.2 条")
    raise ValueError("腾讯视频协议第 1.1.2 条已变化或未找到，保留历史原文待复核。")


def _ir_quarter():
    pattern = r"/news-releases/news-release-details/iqiyi-announces-(first|second|third|fourth)-quarter(?:-and-fiscal-year)?-(20\d\d)-financial-results(?:-\d+)?/?"
    candidates = []
    for href, _ in _page(IR_INDEX).links:
        url = urljoin(IR_INDEX, href)
        parsed = urlsplit(url)
        match = re.fullmatch(pattern, parsed.path)
        if match and parsed.scheme == "https" and parsed.netloc == IR_HOST and not parsed.query:
            candidates.append((int(match[2]), QUARTERS.index(match[1]) + 1, url))
    if not candidates:
        raise ValueError("公告目录中未找到带报告期的季度业绩原文。")
    year, q, url = max(candidates)
    text = " ".join(block for _, _, block in _page(url).blocks)
    return _quarter_card(text, year, q, url)


def _quarter_card(text, year, q, url):
    end = ("March 31", "June 30", "September 30", "December 31")[q-1]
    if not re.search(rf"{end},?\s+{year}", text, re.I):
        raise ValueError("正文无法核对公告报告期。")
    if q == 4:
        # The same press release also contains the full fiscal year's revenue.
        split = re.search(rf"Fourth Quarter {year} Financial Results", text, re.I)
        if not split:
            raise ValueError("未能区分第四季度与全年业绩。")
        text = re.split(rf"(?:Fiscal Year|Full Year) {year} (?:Highlights|Financial Results)", text[split.start():], flags=re.I)[0]
    match = re.search(r"Membership services revenue was RMB\s*[\d,.]+\s*(?:million|billion)(?:\s*\(US\$[\d,.]+\s*(?:million|billion)\))?(?:, (?:decreasing|increasing) [\d.]+% year over year)?", text, re.I)
    if not match:
        raise ValueError("公告未定位到会员服务收入原文。")
    quarter_label = "一二三四"[q-1]
    return dict(id=f"K-IQIYI-{str(year)[2:]}Q{q}", product="爱奇艺", category="财报公告",
                title=f"爱奇艺第{quarter_label}季度业绩 · 会员服务收入", period=f"{year}年第{quarter_label}季度",
                url=url, text=match[0], tags=["公司财报", "财报公告", "会员服务收入", "会员收入"])


def _nasdaq_quarter():
    """Use SEC filing dates for discovery. Only the issuer's press release supplies figures."""
    data = json.loads(_fetch(SEC_FILINGS)[0])
    if str(data["cik"]).lstrip("0") != "1722608" or "IQ" not in data["tickers"]:
        raise ValueError("SEC 公司编号或交易代码不匹配。")
    recent = data["filings"]["recent"]
    dates = sorted({date.fromisoformat(when) for form, when in zip(recent["form"], recent["filingDate"])
                    if form == "6-K" and when}, reverse=True)
    # One filing may be unrelated to earnings. An announcement can precede its filing by a day.
    tried = set()
    for filed in dates[:3]:
        if not 0 <= (date.today() - filed).days <= 125:
            continue
        q = (filed.month - 1) // 3 or 4
        year = filed.year - int(q == 4)
        slug = QUARTERS[q - 1] + "-quarter" + ("-and-fiscal-year" if q == 4 else "")
        for released in (filed, filed - timedelta(days=1)):
            if released in tried:
                continue
            tried.add(released)
            url = f"https://www.nasdaq.com/press-release/iqiyi-announces-{slug}-{year}-financial-results-{released}"
            try:
                page = _page(url)
            except MissingRelease:
                continue
            text = " ".join(block for _, _, block in page.blocks)
            if not re.search(r"iQIYI,?\s+Inc\.\s*\(Nasdaq:\s*IQ\)", text, re.I):
                continue
            if not re.search(rf"for the {QUARTERS[q-1]} quarter (?:and fiscal year )?ended", text, re.I):
                continue
            return _quarter_card(text, year, q, url)
    raise ValueError("近期 6-K 公告未匹配到可验证的季度业绩。")


def _source_issue(exc):
    if isinstance(exc, requests.Timeout):
        return "连接或读取超时"
    if isinstance(exc, requests.exceptions.SSLError):
        return "无法验证网站证书"
    if isinstance(exc, requests.ConnectionError):
        return "无法建立连接或连接被中断"
    if isinstance(exc, (requests.RequestException, OSError)):
        return "网络、证书或发布站点暂不可用"
    if isinstance(exc, ValueError):
        return str(exc).rstrip("。")[:125]
    return "发布方资料格式发生变化"


def _financial_update():
    try:
        return _ir_quarter()
    except (requests.RequestException, OSError, ValueError, KeyError, TypeError) as primary:
        issue = _source_issue(primary)
    try:
        card = _nasdaq_quarter()
    except (requests.RequestException, OSError, ValueError, KeyError, TypeError) as backup:
        raise ValueError(f"爱奇艺官网（{issue}），SEC 与纳斯达克备用来源（{_source_issue(backup)}）。") from None
    card["check_via"] = f"爱奇艺官网（{issue}），经 SEC 披露日期和纳斯达克公司公告核验"
    return card


def _annual_revenue():
    url = ("https://data.sec.gov/api/xbrl/companyconcept/CIK0001722608/us-gaap/"
           "RevenueFromContractWithCustomerExcludingAssessedTax.json")
    data = json.loads(_fetch(url)[0])
    if str(data["cik"]).lstrip("0") != "1722608" or data["tag"] != "RevenueFromContractWithCustomerExcludingAssessedTax":
        raise ValueError("披露主体或会计指标与资料源不一致。")
    annual = []
    for row in data["units"]["CNY"]:
        if row.get("form") != "20-F" or row.get("fp") != "FY" or not row.get("start"):
            continue
        start, end = date.fromisoformat(row["start"]), date.fromisoformat(row["end"])
        if 360 <= (end-start).days <= 370 and end <= date.today() and type(row.get("val")) in (float, int):
            annual.append((end, row["filed"], row))
    if not annual:
        raise ValueError("未找到人民币口径的完整财年数据。")
    end, _, row = max(annual, key=lambda a:a[:2])
    return dict(id=f"K-IQIYI-SEC-{end}", product="爱奇艺", category="财报公告",
                title="爱奇艺公司合并财报 · 客户合同收入（不含代收税，人民币元）",
                period=f"{end.year}年全年（{row['start']} 至 {end}）", url=url,
                text=json.dumps(row, ensure_ascii=False), tags=["公司财报", "年度收入", "合并收入", "公司营收", "财报公告"])


def _save_check(label, started, card=None, error=""):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        check = db.execute("SELECT checked FROM checks WHERE source=?", (label,)).fetchone()
        if check and check[0] > started:
            return "较新的核验已完成"
        result = "失败" if error else "无变化"
        if card is not None:
            source = card["id"]
            previous = db.execute("SELECT revision,card FROM revisions WHERE source=? ORDER BY revision DESC LIMIT 1",
                                  (source,)).fetchone()
            prior = json.loads(previous["card"]) if previous else {}
            if card["category"] == "更新日志" and prior.get("period", "") > card["period"]:
                result, error = "失败", "来源返回早于已存版本的发布日期。"
            elif any(card.get(k) != prior.get(k) for k in ("text", "period", "url", "title")):
                clean = {k:v for k,v in card.items() if k not in ("anchor", "check_via")}
                clean.update(date=started[:10], keywords=card["tags"], source_kind="web_excerpt")
                rev = previous["revision"] + 1 if previous else 1
                db.execute("INSERT INTO revisions VALUES (?,?,?,?)", (source, rev, started, _dump(clean)))
                result = "更新" if previous else "新增"
        if card and card.get("check_via") and not error:
            result += " · " + card["check_via"]
        db.execute("INSERT OR REPLACE INTO checks VALUES (?,?,?,?)", (label, started, int(not error), error or result))
        if card and card["id"] != label:
            db.execute("INSERT OR REPLACE INTO checks VALUES (?,?,?,?)", (card["id"], started, int(not error), error or result))
        return result


def refresh_knowledge():
    initialize()
    started = timestamp()
    jobs = [(f"K-IOS-{key}", _app_update, (key,)) for key in APPS]
    jobs.extend((r["id"], _clause_update, (r,)) for r in _seeds() if r["category"] in ("功能与权益", "监管规定"))
    jobs.append(("IQIYI-IR", _financial_update, ()))
    jobs.append(("IQIYI-SEC", _annual_revenue, ()))
    def collect(job):
        label, func, args = job
        try:
            card = func(*args)
        except (requests.RequestException, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            error = _source_issue(exc) + "。"
        else:
            return label, _save_check(label, started, card)
        _save_check(label, started, error=error)
        return label, "失败 · " + error
    with ThreadPoolExecutor(max_workers=4) as workers:
        return dict(workers.map(collect, jobs))
