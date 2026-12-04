"""Read bounded excerpts from public HTTPS pages chosen for one product."""

import codecs
import hashlib
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit, urlunsplit

import requests
import urllib3


MAX_INPUT_URLS = 4
MAX_EXTRA_PAGES = 2
MAX_CARDS_PER_PAGE = 3
MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
PAGE_SECONDS = 14
PRODUCT_SECONDS = 45
_DNS_SLOTS = threading.BoundedSemaphore(6)
# Loading the Windows certificate store can take seconds. All documents use
# the same system-trusted TLS policy; the request still pins its own host and IP.
_TLS_CONTEXT = ssl.create_default_context()


class WebSourceError(ValueError):
    """A user-readable acquisition error, without request headers or credentials."""


def _clean_url(value):
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise WebSourceError("请输入有效的 HTTPS 网页地址。")
    if re.search(r"[\x00-\x20\x7f\\]", value):
        raise WebSourceError("网址含有空格、控制符或反斜杠。")
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() != "https" or not parts.hostname or parts.port not in (None, 443):
            raise WebSourceError("只读取使用标准 HTTPS 端口的网页。")
        if parts.username is not None or parts.password is not None or "%" in parts.hostname:
            raise WebSourceError("网址不能包含登录信息或网络接口标识。")
        host = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError) as error:
        if isinstance(error, WebSourceError):
            raise
        raise WebSourceError("无法解析这个网址的域名或端口。") from None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or not re.fullmatch(r"[a-z0-9.-]{1,253}", host) or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")
        ):
            raise WebSourceError("请输入公开站点的完整域名。") from None
        if host.endswith((".localhost", ".local", ".internal", ".home.arpa", ".onion")):
            raise WebSourceError("只读取公开网站。")
    else:
        _public_ip(str(literal))
    if any(re.search(r"(?:token|signature|credential|api[_-]?key|password|^sig$)", key, re.I)
           for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise WebSourceError("请提供不含临时签名或凭据的公开链接。")
    authority = f"[{host}]" if ":" in host else host
    path = quote(parts.path or "/", safe="/:@!$&'()*+,;=-._~%")
    query = quote(parts.query, safe="=&/?:@!$'()*+,;-._~%")
    return urlunsplit(("https", authority, path, query, ""))


def _public_ip(value):
    addr = ipaddress.ip_address(value)
    if (not addr.is_global or addr.is_multicast or addr.is_reserved or addr.is_unspecified
            or getattr(addr, "ipv4_mapped", None) or getattr(addr, "sixtofour", None)
            or getattr(addr, "teredo", None)
            or addr.version == 6 and addr in ipaddress.ip_network("64:ff9b::/96")):
        raise WebSourceError("该站点指向非公开网络地址，已停止读取。")
    return addr


def _time_left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise WebSourceError("读取超时，可改用具体帮助页或稍后再试。")
    return left


def _resolve(host, deadline):
    # The system resolver does not expose a per-query timeout. Bound both wait
    # time and concurrent resolver workers if a local DNS server is unresponsive.
    if not _DNS_SLOTS.acquire(blocking=False):
        raise WebSourceError("域名解析繁忙，请稍后重试。")
    ready = threading.Event()
    addresses = []

    def lookup():
        try:
            results = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            addresses.extend(dict.fromkeys(row[4][0] for row in results))
        except OSError:
            pass
        finally:
            _DNS_SLOTS.release()
            ready.set()

    threading.Thread(target=lookup, daemon=True).start()
    if not ready.wait(min(4, _time_left(deadline))):
        raise WebSourceError("域名解析超时，请检查网络。")
    if not addresses:
        raise WebSourceError("域名未解析到可访问的地址。")
    return [str(_public_ip(ip)) for ip in addresses]


def _bounded_body(response, deadline):
    length = response.headers.get("Content-Length", "")
    if length.isdigit() and int(length) > MAX_BYTES:
        raise WebSourceError("网页超过 2 MiB，请选择更小的帮助页面。")
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise WebSourceError("网页使用了不支持的压缩格式。")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    body = bytearray()
    transferred = 0
    while True:
        _time_left(deadline)
        chunk = response.read1(65536, decode_content=False)
        if not chunk:
            break
        transferred += len(chunk)
        if transferred > MAX_BYTES:
            raise WebSourceError("网页超过 2 MiB。")
        body.extend(decoder.decompress(chunk, MAX_BYTES + 1 - len(body)) if decoder else chunk)
        if len(body) > MAX_BYTES:
            raise WebSourceError("网页解压后超过 2 MiB。")
    if decoder and not decoder.eof:
        raise WebSourceError("网页压缩内容不完整。")
    return bytes(body)


def _read_url(url, allowed_hosts, deadline):
    seen = set()
    for _ in range(MAX_REDIRECTS + 1):
        url = _clean_url(url)
        parts = urlsplit(url)
        host = parts.hostname
        if host.removeprefix("www.") not in allowed_hosts:
            raise WebSourceError("跳转到了未确认的站点；如确为该产品的官方站，请直接添加目标链接。")
        if url in seen:
            raise WebSourceError("网站循环跳转。")
        seen.add(url)
        # Resolve once, validate every result, and connect to the vetted numeric
        # IP while keeping the original Host, certificate name and TLS SNI.
        addresses = _resolve(host, deadline)
        proxy = requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url))
        pool_options = dict(ssl_context=_TLS_CONTEXT, assert_hostname=host, server_hostname=host, retries=False)
        if proxy:
            p = urlsplit(proxy)
            if p.scheme not in {"http", "https"} or not p.hostname or p.username is not None or p.password is not None:
                raise WebSourceError("当前代理需要认证或使用不支持的协议，请使用可公开访问的网络。")
            pool = urllib3.ProxyManager(proxy, use_forwarding_for_https=False, **pool_options)
        else:
            pool = urllib3.PoolManager(**pool_options)
        try:
            next_url = None
            for ip in addresses[:3]:
                authority = f"[{ip}]" if ":" in ip else ip
                pinned = urlunsplit(("https", authority, parts.path, parts.query, ""))
                remaining = _time_left(deadline)
                response = None
                try:
                    response = pool.request(
                        "GET", pinned, redirect=False, retries=False, preload_content=False,
                        timeout=urllib3.Timeout(total=remaining, connect=min(4, remaining), read=min(5, remaining)),
                        headers={"Host": parts.netloc, "User-Agent": "ProductResearchAssistant/1.0",
                                 "Accept": "text/html,application/xhtml+xml,text/plain", "Accept-Encoding": "identity"},
                    )
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location:
                            raise WebSourceError("网站重定向缺少目标地址。")
                        next_url = urljoin(url, location)
                        break
                    if response.status != 200:
                        raise WebSourceError(f"站点返回 HTTP {response.status}，请换一个公开的帮助链接。")
                    content_type = response.headers.get("Content-Type", "")
                    media = content_type.split(";", 1)[0].strip().lower()
                    if media not in {"text/html", "application/xhtml+xml", "text/plain"}:
                        raise WebSourceError("仅支持 HTML 或纯文本网页，请换用公开文档页面。")
                    return url, content_type, _bounded_body(response, deadline)
                except (urllib3.exceptions.HTTPError, OSError, zlib.error):
                    if ip == addresses[:3][-1]:
                        raise WebSourceError("未能安全读取网页，请检查网络、证书或代理，并尝试其他官方页面。") from None
                finally:
                    if response is not None:
                        response.close()
                        response.release_conn()
            if next_url:
                url = next_url
        finally:
            pool.clear()
    raise WebSourceError("网页重定向次数超过上限。")


_BLOCK = set("p div section article h1 h2 h3 h4 h5 h6 li ul ol blockquote pre tr dl dd dt table br".split())
_IGNORE = set("script style noscript svg iframe template form footer nav header button canvas dialog".split())
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())


def _space(value):
    return " ".join(value.split())


class _Page(HTMLParser):
    """Capture visible blocks, their section/table context, and real anchors."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.buf = []
        self.has_prose = False
        self.blocks = []
        self.links = []
        self.link = None
        self.title = ""
        self.label = ""
        self.table_head = ""
        self.header_row = False
        self.heading = ""
        self.skipping = 0
        self.landing = ""
        self.description = ""
        self.article_states = []
        self.origin = ""

    def flush(self):
        text = _space("".join(self.buf)).strip(" |")
        self.buf.clear()
        if self.heading == "title":
            self.title = text or self.title
        elif self.heading:
            self.label = text
        elif self.header_row:
            self.table_head = text
        elif (self.has_prose or self.table_head) and len(text) >= (3 if self.table_head else 10) and len(self.blocks) < 5000:
            self.blocks.append((self.label, self.table_head, text))
        self.has_prose = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and (a.get("name") or "").lower() == "description":
            self.description = (a.get("content") or "")[:1800].strip()
        if tag == "link" and "canonical" in (a.get("rel") or "").lower().split():
            self.landing = a.get("href") or ""
        if tag == "meta" and (a.get("http-equiv") or "").lower() == "refresh":
            target = re.fullmatch(r"""\s*0(?:\.0*)?\s*;\s*url\s*=\s*['"]?([^'"]+?)['"]?\s*""", a.get("content") or "", re.I)
            if target:
                self.landing = target.group(1)
        if tag == "a" and "href" in a:
            self.link = (a["href"], [])
        hidden_style = re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", a.get("style") or "", re.I)
        suppressed = tag in _IGNORE or "hidden" in a or (a.get("aria-hidden") or "").lower() == "true" or bool(hidden_style)
        if tag not in _VOID:
            if len(self.stack) >= 512:
                raise WebSourceError("网页结构过于复杂，请选择正文或帮助页。")
            self.stack.append((tag, suppressed))
            self.skipping += int(suppressed)
        if self.skipping:
            return
        if tag in _BLOCK or tag == "title":
            self.flush()
        if tag in {"h1", "h2", "h3", "h4", "title"}:
            self.heading = tag
        if tag == "table":
            self.table_head = ""
        if tag == "tr":
            self.header_row = False
        if tag in {"th", "td"}:
            self.buf.append(" | ")
            self.header_row |= tag == "th" and not self.table_head

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "a" and self.link is not None:
            href, label = self.link
            if href and len(self.links) < 1000:
                self.links.append((href, _space("".join(label))))
            self.link = None
        if not self.skipping:
            if tag in _BLOCK or tag == "title":
                self.flush()
            if tag == self.heading:
                self.heading = ""
            if tag == "tr":
                self.header_row = False
            if tag == "table":
                self.table_head = ""
        for index in range(len(self.stack)-1, -1, -1):
            if self.stack[index][0] == tag:
                self.skipping -= sum(ignored for _, ignored in self.stack[index:])
                del self.stack[index:]
                break

    def handle_data(self, data):
        if (self.stack and self.stack[-1][0] == "script" and len(self.article_states) < 8
                and len(data) <= 300_000 and '"html"' in data and '"text"' in data):
            # Accept only a complete JSON object assigned to a single page state variable.
            # Never evaluate JavaScript or collect raw script strings as evidence.
            assign = re.fullmatch(r"\s*(?:window\.[\w$]+\s*=\s*)?(\{.*\})\s*;?\s*", data, re.S)
            if assign:
                self.article_states.append(assign.group(1))
        if self.link is not None:
            self.link[1].append(data)
        if not self.skipping:
            self.buf.append(data)
            if self.link is None and any(char.isalnum() for char in data):
                self.has_prose = True

    def recover_article(self):
        if self.blocks or not self.description:
            return
        anchors = [part.strip() for part in re.split(r"[\n。！？!?]|(?<=\.)\s+", self.description)
                   if len(part.strip()) >= 16]
        for state in self.article_states:
            try:
                candidates = [json.loads(state)]
            except (ValueError, RecursionError):
                continue
            for _ in range(3000):
                if not candidates:
                    break
                node = candidates.pop()
                if isinstance(node, list):
                    candidates.extend(node)
                elif isinstance(node, dict):
                    html, text = node.get("html"), node.get("text")
                    if isinstance(html, str) and isinstance(text, str) and len(html) <= 200_000:
                        # Some sites serialize both the rendered article HTML and its plaintext.
                        # Require the same page-specific passage in metadata, plaintext and rendered prose.
                        matching = [a for a in anchors if a in text]
                        if matching:
                            article = _Page()
                            article.feed(html)
                            article.close()
                            article.flush()
                            if any(a in block for a in matching for _, _, block in article.blocks):
                                self.blocks = article.blocks
                                self.origin = "页面内文章正文"
                                return
                    candidates.extend(node.values())
        if len(self.description) >= 20:
            self.blocks = [("", "", part.strip()) for part in self.description.splitlines() if part.strip()]
            self.origin = "站点页面简介"


def _decode(data, content_type):
    raw_head = data[:2048].decode("ascii", errors="ignore")
    for hint in [content_type, raw_head]:
        m = re.search(r"""charset\s*=\s*["']?([a-z0-9_-]+)""", hint, re.I)
        if m:
            encoding = m.group(1).lower()
            if encoding in {"gb2312", "gbk"}:
                encoding = "gb18030"
            try:
                return data.decode(codecs.lookup(encoding).name)
            except (LookupError, UnicodeError):
                pass
    for encoding in ("utf-8-sig", "gb18030", "windows-1252"):
        try:
            return data.decode(encoding)
        except UnicodeError:
            pass
    raise WebSourceError("无法识别网页编码。")


_TOPICS = [
    ("价格 定价 套餐 费用 订阅 便宜 多少钱 付费 购买 基础版 商业版 企业版", "price pricing plans subscription billing"),
    ("免费 额度", "free quota allowance limits"),
    ("隐私 数据保留", "privacy retention"),
    ("安全 加密", "security encrypted encryption"),
    ("权限 授权", "permissions authorization"),
    ("本地 离线 断网", "local locally offline device"),
    ("导出", "export exporting"),
    ("开源 开放源代码 自由软件 许可证", "open source free software license licensed GPL"),
    ("转写 逐字稿", "transcript transcription"),
    ("模型 上下文 输入 输出", "models context input output tokens"),
    ("月活 月活跃用户 月活率", "monthly active users MAU MAUs"),
    ("日活 日活跃用户", "daily active users DAU DAUs"),
    ("营收 收入", "revenue revenues"),
    ("付费用户 订阅用户", "subscribers"),
    ("市场份额 占有率", "market share"),
]
_DETAIL = re.compile(r"pric(?:e|ing)|plans?|features?|docs?|help|support|privacy|security|产品|价格|定价|功能|文档|帮助|隐私", re.I)
_HELP = re.compile(r"(?:^|[ /_-])(?:help|docs?|documentation|guide|manual)(?:$|[ /_-])|帮助|文档|手册", re.I)
_AUDIENCE = re.compile(r"monthly active (?:users?|accounts?)|\bMAUs?\b|月(?:度|均)?活(?:跃)?(?:用户)?", re.I)
_AUDIENCE_VALUE = re.compile(r"\d[\d,.]*\s*(?:million|billion|thousand|[万亿](?:人|户)?)(?!\s*(?:dollars|yuan|元))", re.I)
_PLAN_NAMES = re.compile(r"基础版|商业版|企业版|标准版|专业版|免费版|\b(?:basic|enterprise|business|professional|starter|premium)\b", re.I)


def _tokens(text):
    words = re.findall(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]+|[^\W_]+", text.casefold())
    terms = set()
    for word in words:
        if re.search(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", word) and len(word) > 1:
            terms.update(word[i:i+2] for i in range(len(word)-1))
        else:
            terms.add(word)
    return terms


def _query_terms(dimensions):
    original = _tokens(" ".join(dimensions))
    terms = set(original)
    for zh, en in _TOPICS:
        if original & _tokens(zh + " " + en):
            terms.update(_tokens(zh + " " + en))
    return terms


def _detail_links(page, url, terms):
    host = urlsplit(url).hostname
    ranked = {}
    help_targets = {}
    for href, label in page.links:
        try:
            target = _clean_url(urljoin(url, href))
        except (ValueError, UnicodeError):
            continue
        dest = urlsplit(target)
        clue = label + " " + unquote(dest.path).replace("-", " ").replace("/", " ")
        shared = _tokens(clue) & terms
        # Product homepages often link to their own docs.example.com or
        # help.example.com. Only follow an observed child of the input host.
        base = host.removeprefix("www.")
        own_host = dest.hostname == base or dest.hostname.endswith("." + base)
        if not own_host or target == url or not (shared or _DETAIL.search(clue + " " + dest.hostname)):
            continue
        if re.search(r"login|sign[-_]?in|account|checkout|donat(?:e|ion)|careers|merch|javascript:|登录|注册|结账|捐赠", dest.path, re.I):
            continue
        score = len(shared) + 1 / (1 + dest.path.count("/"))
        ranked[target] = max(score, ranked.get(target, 0))
        if _HELP.search(clue) or dest.hostname.split(".")[0] in {"docs", "help", "support"}:
            help_targets[target] = score
    choices = sorted(ranked, key=ranked.get, reverse=True)
    if help_targets:
        best_help = max(help_targets, key=help_targets.get)
        if best_help not in choices[:MAX_EXTRA_PAGES]:
            choices.insert(MAX_EXTRA_PAGES - 1, best_help)
    return choices


def _excerpts(page, product, url, requested, terms, date):
    ranked = []
    seen = set()
    for heading, columns, block in page.blocks:
        for fragment in re.split(r"(?<=[。！？])|(?<=[.!?])\s+", block):
            fragment = fragment.strip()
            if len(fragment) < (3 if columns else 10) or fragment in seen:
                continue
            seen.add(fragment)
            # Keep an exact, bounded excerpt; do not attach a guessed feature or
            # paraphrase an entitlement. Table headings remain in the source title.
            start = 0
            metric = _AUDIENCE.search(fragment) if terms & {"mau", "maus", "月活"} else None
            if metric and metric.end() > 230:
                # A press release may put the requested metric late in a long sentence.
                start = max(0, metric.start() - 110)
                boundary = fragment.find(" ", start, start + 22)
                if boundary >= 0:
                    start = boundary + 1
            text = fragment[start:start+260]
            if len(fragment) > start+260 and " " in text[-40:]:
                text = text.rsplit(" ", 1)[0]
            if re.search(r"enable javascript|javascript (?:is )?required|please turn javascript on|需要启用\s*javascript|请开启\s*javascript|please verify you are human", text, re.I):
                continue
            # Menus, heading-only banners and CTA labels are poor factual evidence.
            # Keep brief factual table rows, including prices and plan names.
            cjk_length = len(re.findall(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", text))
            sentence_end = bool(re.search(r"[.!?。！？]$", text))
            word_count = len(text.split())
            prose = cjk_length >= 12 or word_count >= 6 or sentence_end and (cjk_length >= 7 or word_count >= 4)
            if not columns and not prose:
                continue
            overlap = terms & _tokens(text)
            if page.origin == "站点页面简介" and not overlap:
                continue
            scope = terms & _tokens(heading + " " + columns)
            score = 3 * len(overlap) + len(scope)
            if "pricing" in terms and re.search(r"免费|付费|购买|收费|\bfree\b|\bpaid\b|[$¥€£]", text, re.I):
                # Compare plan entitlements before generic billing or add-on instructions.
                score += 4 * min(3, len(set(_PLAN_NAMES.findall(text))))
            if metric and _AUDIENCE_VALUE.search(text):
                score += 18
            quality = (bool(columns or heading), sentence_end, min(len(text), 160))
            ranked.append((score, quality, heading, columns, text, sorted(overlap)))
    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    cards = []
    for score, _, heading, columns, text, matched in ranked:
        if cards and not score:
            break
        digest = hashlib.sha256("\0".join((product,url,text)).encode()).hexdigest()[:12]
        title = " · ".join(dict.fromkeys(part[:180] for part in (page.title or urlsplit(url).hostname,
                                                               page.origin, heading, columns) if part))
        cards.append(dict(id="W"+digest, product=product, title=title, url=url, date=date,
                          text=text, tags=["网页摘录"], keywords=matched[:12], source_kind="web_excerpt",
                          requested_url=requested))
        if page.origin:
            cards[-1]["excerpt_origin"] = page.origin
        if len(cards) >= MAX_CARDS_PER_PAGE:
            break
    return cards


def collect_web_sources_with_diagnostics(product, urls, dimensions):
    """Return (cards, issues). Invalid task inputs raise; individual page failures are recorded."""
    if not isinstance(product, str) or not product.strip():
        raise WebSourceError("请填写产品名称。")
    if not isinstance(urls, (list, tuple)) or not 1 <= len(urls) <= MAX_INPUT_URLS:
        raise WebSourceError(f"每款产品请提供 1–{MAX_INPUT_URLS} 个官方链接。")
    if not isinstance(dimensions, (list, tuple)) or not all(isinstance(d, str) for d in dimensions):
        raise WebSourceError("比较维度应为文本列表。")
    issues, pending, allowed = [], [], set()
    for index, value in enumerate(urls, 1):
        try:
            raw = value.strip() if isinstance(value, str) else value
            url = _clean_url(raw)
        except WebSourceError as failure:
            issues.append(f"第 {index} 个链接：{failure}")
            continue
        if url not in [start for start, _ in pending]:
            pending.append((url, url))
            allowed.add(urlsplit(url).hostname.removeprefix("www."))
    end = time.monotonic() + PRODUCT_SECONDS
    date = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    product = product.strip()
    terms = _query_terms(dimensions)
    cards = {}
    scheduled = {u for u, _ in pending}
    extra = 0
    for index, (start, requested) in enumerate(pending, 1):
        host = urlsplit(start).hostname
        try:
            final, content_type, raw = _read_url(start, allowed, min(end, time.monotonic()+PAGE_SECONDS))
            body = _decode(raw, content_type)
            page = _Page()
            if content_type.lower().startswith("text/plain"):
                page.blocks = [("", "", _space(line)) for line in body.splitlines() if line.strip()]
            else:
                page.feed(body)
                page.close()
                page.flush()
            # Only a submitted homepage may discover links. Read the anchors
            # actually present in its HTML; never guess a product's pricing URL.
            is_home = re.fullmatch(r"/(?:[a-z]{2}(?:[-_][a-z]{2})?/?)?", urlsplit(start).path, re.I)
            if start == requested and is_home and not page.blocks and page.landing:
                target = _clean_url(urljoin(final, page.landing))
                if urlsplit(target).hostname == urlsplit(final).hostname and target not in scheduled:
                    pending.append((target, requested))
                    scheduled.add(target)
                    continue
            page.recover_article()
            if is_home and extra < MAX_EXTRA_PAGES:
                for url in _detail_links(page, final, terms):
                    if url not in scheduled and extra < MAX_EXTRA_PAGES:
                        pending.append((url, requested))
                        allowed.add(urlsplit(url).hostname.removeprefix("www."))
                        scheduled.add(url)
                        extra += 1
            extracted = _excerpts(page, product, final, requested, terms, date)
            if not extracted:
                raise WebSourceError("没有可提取的静态正文，可能需要登录或浏览器渲染；请提供具体帮助页。")
            for card in extracted:
                cards[card["id"]] = card
            if not any(c["keywords"] for c in extracted):
                issues.append(f"第 {index} 页（{host}）的摘录未直接命中比较词，请核对适用性。")
        except (WebSourceError, ValueError, RecursionError) as failure:
            message = str(failure) if isinstance(failure, WebSourceError) else "网页格式无法解析，请更换链接。"
            issues.append(f"第 {index} 页（{host}）：{message}")
    return list(cards.values()), issues


def collect_web_sources(product, urls, dimensions):
    """Return all usable cards. Raise WebSourceError only when none are usable."""
    cards, issues = collect_web_sources_with_diagnostics(product, urls, dimensions)
    if not cards:
        raise WebSourceError(" ".join(issues) or "没有可用的网页资料。")
    return cards
