"""Turn the user's question into evidence requests without assuming a product category."""

import re

from market_intent import MAU_DIMENSION, resolve_market_dimensions


_INTRO = r"(?:(?:请问|请|帮我|你觉得|我想知道|我想|看看|比较一下|对比一下|比较|对比|分析一下|分析)\s*)*"
_JOIN = re.compile(r"\s*(?:以及|和|与|、|[,，]|(?<![a-z])vs\.?(?![a-z])|\s+and\s+)\s*", re.I)
_NAME = re.compile(r"[\w.+#&·()（）'’ -]{1,120}")
_COUNT = r"[一二两三四五六七八九十百千\d]+"
_SUBJECT_END = re.compile(
    r"的|这[几两三四五六七八]|哪个|哪款|哪家|哪一个|哪一款|谁|分别|各自|(?:都|均)(?:能|支持|可|有|允许|提供|是)|"
    r"是否|是(?=.+(?:吗|[?？]))|能否|可以|支持|怎么样|如何|比一比|相比|对比|在.+?(?:能否|是否|可以|方面|情况下)|"
    r"[,，:：?？;；]|$", re.I,
)
_REQUEST_START = re.compile(
    rf"^(?:{_COUNT}\s*(?:人|名|位)|我|我们|用|按|看|从|想|重点|关注|主要|适合|用于|针对|"
    r"免费|付费|团队|个人|如果|价格|功能|权限|市场|比较|对比|请|谁|哪|分别|各自|能否|是否|在)"
)
# Only grammatical subjects should replace names the user entered in the form.
# A pair of requested attributes can occupy the same position as product names.
_TOPIC_WORDS = re.compile(
    r"月活|日活|周活|离线|断网|下载量|价格|定价|会员数|用户数|能力|功能|格式|限制|"
    r"费率|留存率|同步|导出|导入|编辑|协作|隐私|权限|便宜|多少|能否|是否|哪个|这两|那两|[吗的]|"
    r"市场规模|市场份额|用户规模|收费|多少钱|使用时长|数据保留|流失率|成员人数|套餐|免费版|"
    r"^(?:两款|两个|两家|它们|谁|免费版|付费版|安全性?|性能|稳定性|速度|界面|体验|成本|"
    r"兼容性|可靠性|存储|备份|搜索|国内|海外|全球|markdown|pdf|dau|mau|wau)$", re.I,
)
_OBJECT_LABEL = re.compile(
    r"(?:^|[？?。！!；;，,\n])\s*(?:(?:比较|对比|研究)(?:的)?对象|候选(?:产品|名单)|产品名单)"
    r"\s*(?:分别)?\s*(?:是|为|包括|如下)?\s*[:：]?\s*"
)
_GROUP_REFERENCE = re.compile(rf"(?:这|那|以下)(?:(?:几|{_COUNT})(?:款|个|家)|些)\s*(?:产品|应用|软件|工具|平台|app)", re.I)
_IN_LIST = re.compile(r"^(?:在|从)\s*(.+?)\s*(?:之中|当中|之间|中|里)\s*[,，:：]?\s*((?:哪|谁|能否|是否|有哪|选哪|怎么选).+)$")


def _product_list(text):
    names = [s.strip() for s in _JOIN.split(text.strip().rstrip("？?。！!；;"))]
    if len(names) < 2 or any(not _NAME.fullmatch(n) or _TOPIC_WORDS.search(n) for n in names):
        return []
    return names


def _framed_subject(body):
    if marker := _OBJECT_LABEL.search(body):
        names = _product_list(body[marker.end():])
        return names, body[:marker.start()].strip() if names else body
    if enclosed := _IN_LIST.fullmatch(body):
        names = _product_list(enclosed[1])
        return names, enclosed[2] if names else body
    parts = re.split(r"[:：]", body, maxsplit=1)
    if len(parts) == 2 and _GROUP_REFERENCE.search(parts[0]) and not re.search(r"维度|方面|指标如下", parts[0]):
        names = _product_list(parts[1])
        return names, parts[0].strip() if names else body
    return None


def _leading_subject(body):
    for end in _SUBJECT_END.finditer(body):
        prefix = body[:end.start()].strip()
        names = _product_list(prefix)
        if not names:
            continue
        tail = body[end.start():].lstrip("的,，:：;； ").strip()
        if end[0] in (",", "，") and not _REQUEST_START.match(tail):
            # A comma followed by another name still belongs to the list.
            continue
        has_list = any(separator in prefix for separator in ("、", ",", "，"))
        if not tail.rstrip("?？") and not has_list and not re.search(r"\bvs\.?\b", prefix, re.I):
            continue
        return names, tail
    return [], body


def _named_subject(question):
    """Identify the list and keep the actual request regardless of list position."""
    body = re.sub(rf"^{_INTRO}", "", question.strip(), count=1)
    return _framed_subject(body) or _leading_subject(body)


def named_products_in_question(question: str) -> list[str]:
    return _named_subject(question)[0]


def question_after_product_names(question: str) -> str:
    names, tail = _named_subject(question)
    return tail if names else question


_SUBJECT = re.compile(
    rf"^(?:这|那)?(?:两者|(?:{_COUNT}|几)(?:个|款|家)(?:\s*(?:app|应用|软件|产品|平台|工具))?)(?:的)?\s*", re.I,
)
_ASK = re.compile(r"哪个|哪款|谁|能否|能不能|是否|可不可以|可以|支持|吗|多少|如何|怎样|怎么|多少钱")
_TOPIC = re.compile(
    rf"^{_INTRO}(?:月活(?:跃用户数|用户数|人数|率)?|日活|周活|MAU|DAU|WAU|价格|定价|下载量|付费会员数|"
    r"功能权限|权限|协作权限|功能|使用限制|免费额度|市场规模|用户规模|市场份额)"
    r"\s*(?:分别|各自)?(?:是多少|多少|如何|怎么样)?$", re.I,
)
_NEXT = re.compile(r"^(?:另外|还想知道|哪|谁|能否|是否|能不能|可不可以|支持|导出|导入|断网|离线|可以)")
_BREAKS = re.compile(r"[?？;；\n]+|[,，、]\s*(?:以及|并且|还有)?|以及|并且|还有|和|与")
_MODAL = re.compile(r"能否|能不能|是否|可不可以")
_SCOPE = re.compile(r"版|套餐|账户|账号|订阅|成员|用户|设备|录制|客户端|系统|平台|仅|只能|在|如果|当|没有|\d\.\d")
_METRIC_SCOPE = re.compile(
    r"\d|分母|注册|付费|会员|地区|国内|海外|全球|移动端|网页端|安卓|最新|本月|上月|去年|"
    r"本季度|季度|目前|按.+(?:统计|拆分)|ios|android", re.I,
)
_TRAILING = " \t\r\n?？。.!！"


def _scope(clause):
    modal = _MODAL.search(clause)
    prefix = clause[:modal.start()] if modal else ""
    return prefix if _SCOPE.search(prefix) else ""


def _clauses(text):
    """Split independent requests. A comma in a condition still belongs to its question."""
    start = 0
    pieces = []
    for boundary in _BREAKS.finditer(text):
        left = text[start:boundary.start()].strip()
        right = text[boundary.end():].strip()
        if not left or not right:
            continue
        hard = boundary[0][0] in "?？;；\n"
        topic = re.split(r"[?？,，、;；及和与]", right, maxsplit=1)[0].rstrip(_TRAILING)
        if hard or ((_ASK.search(left) or _TOPIC.fullmatch(left))
                    and (_NEXT.match(right) or _TOPIC.fullmatch(topic) or _scope(topic))):
            pieces.append(left)
            start = boundary.end()
    pieces.append(text[start:].strip())
    if len(pieces) > 1:
        # Keep shared qualifiers such as “在免费版中” with each dependent request.
        if prefix := _scope(pieces[0]):
            pieces[1:] = [p if _scope(p) else prefix + p for p in pieces[1:]]
    return pieces


def _subjectless(question, products):
    body = re.sub(rf"^{_INTRO}", "", question.strip(), count=1)
    framed = _framed_subject(body)
    names, tail = framed or _leading_subject(body)
    fallback = question
    if names and {s.casefold() for s in names} == {s.strip().casefold() for s in products}:
        body = tail
        if framed:
            fallback = tail
    return _SUBJECT.sub("", body).strip(), fallback


_SIMPLE_FIELDS = (
    (r"(?:哪[个款家]|谁)(?:的)?(?:价格)?(?:更|比较|最)?(?:便宜|贵)|(?:价格|定价)(?:分别|各自)?(?:是多少|如何|怎么样)?", "价格"),
    (r"(?:都|均)?(?:是否|是|是不是)(?:属于)?开源(?:软件|工具|项目)?(?:吗)?", "是否开源"),
    (r"(?:能否|能不能|可不可以|是否(?:可以|支持)?|可以|支持)?\s*(?:写|编辑)\s*markdown(?:\s*(?:吗|笔记))?", "Markdown 编辑"),
    (r"(?:都|均)?(?:能否|能不能|可不可以|是否(?:可以|支持)?|可以|支持|能)?(?:离线|断网)(?:后)?(?:还)?(?:能|可以)?(?:查?看|阅读)(笔记)?(?:吗)?", None),
)

_TEAM_SIZE = re.compile(rf"{_COUNT}\s*(?:位|名)?\s*(?:人|成员|同事)(?:的)?(?:小)?团队|"
                        rf"{_COUNT}\s*(?:人|名成员|位成员)")
_SUITABILITY = re.compile(r"合适|适合|怎么选|如何选|选哪|推荐")


def _free_team_fields(clause):
    if "免费版" not in clause or not _SUITABILITY.search(clause):
        return []
    team = _TEAM_SIZE.search(clause)
    if not team and "团队" not in clause:
        return []
    scope = (team[0] if team else "团队") + "使用免费版"
    return [f"{scope}的成员人数上限", f"{scope}的协作权限", f"{scope}的用量限制"]


def plan_question(question: str, products) -> tuple[list[str], list[str]]:
    """Use scoped questions as fields and disclose any interpretation of a colloquial metric."""
    question = question.strip()
    if not question:
        raise ValueError("请输入想比较的问题。")
    text, fallback = _subjectless(question, products)
    if not text.rstrip(_TRAILING) and named_products_in_question(question):
        return ["主要功能", "价格与套餐", "使用限制"], ["未指定比较维度，按主要功能、价格与套餐和使用限制逐项核对。"]
    clauses = _clauses(text or question)
    dimensions, notices = [], []
    for clause in clauses:
        simple = clause.rstrip(_TRAILING)
        metrics, hints = resolve_market_dimensions(simple, [])
        if metrics:
            fields = [simple] if len(metrics) == 1 and _METRIC_SCOPE.search(simple) else metrics
            if metrics == [MAU_DIMENSION]:
                notices.extend(h for h in hints if "按月活跃用户数" in h)
        elif fields := _free_team_fields(simple):
            notices.append("按成员人数上限、协作权限和用量限制核对免费版是否适合团队。")
        else:
            fields = [fallback if len(clauses) == 1 else clause]
            if _TOPIC.fullmatch(simple):
                fields = [simple]
            for pattern, label in _SIMPLE_FIELDS:
                match = re.fullmatch(pattern, simple, re.I)
                if match:
                    fields = [label or ("离线查看" + (match[1] or ""))]
                    break
        dimensions.extend(fields)
    return list(dict.fromkeys(dimensions)), list(dict.fromkeys(notices))
