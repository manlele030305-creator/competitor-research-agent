"""Resolve the comparison fields for monthly audience questions in the research form."""

import re
import unicodedata


MAU_DIMENSION = "月活跃用户数（MAU）"
RATE_DIMENSION = "月活跃用户比例（月活率）"

_MONTHLY = (
    r"(?:月(?:度|均)?活(?!动)(?:跃)?(?:的)?(?:用户|人数|人群)?(?:人数|数量|数|量)?"
    r"|每月(?:活跃|使用)(?:的)?(?:用户|人数)(?:数量|数)?"
    r"|(?<![a-z0-9_])(?:mau|monthly\s+active\s+users?)(?![a-z0-9_]))"
)
_DENOMINATOR = r"(?:(?:总|全部|同期|注册|累计|安装|平台|全网|行业)[^,;。？！/]{0,12}?(?:人数|用户|设备)(?:数|量)?|用户总数)"
_RATE = (
    rf"{_MONTHLY}\s*(?:的\s*)?(?:百分比|百分率|比例|占比|比率|率|[%％]|rate\b|ratio\b|percentage\b)"
    rf"|{_MONTHLY}\s*(?:\(\s*%\)|(?:/|÷|除以|占)\s*{_DENOMINATOR})"
    rf"|{_MONTHLY}(?:占|在)[^，。？！,;；]{{0,18}}?(?:百分之几|百分比|比例|比率|比重|占比|多少|几成)"
)
_IGNORED = (
    rf"(?:(?<![a-z0-9_])dau|日活(?:跃用户)?数?)\s*(?:/|÷|占)\s*{_MONTHLY}"
    rf"|(?:(?<![a-z0-9_])dau|日活(?:跃用户)?数?)\s*(?:与|和)\s*{_MONTHLY}\s*的?\s*(?:比值|比率|比例|比)"
    rf"|{_MONTHLY}(?:率|占比|比例)?\s*(?:的)?\s*(?:同比|环比|增速|增长|增长率|growth\b|retention\b)"
)
_METRIC = re.compile(rf"(?P<other>{_IGNORED})|(?P<rate>{_RATE})|(?P<count>{_MONTHLY})", re.I)
_BARE_METRIC = re.compile(rf"{_MONTHLY}(?:\s*(?:的)?(?:比例|占比|比率|率|rate|ratio))?", re.I)
_POPULARITY = re.compile(
    r"(?:谁|哪个|哪款|哪家|哪一个|哪一款)(?:平台|软件|产品|视频|app)?(?:的)?"
    r"(?:(?:在)?(?:用|使用)(?:它)?的?人|用户(?:使用|用)?的?|使用人数|人用)(?:数|量)?(?:比较|更|最)?多"
    r"|(?:哪[个款家]|谁)(?:平台|软件|产品|app)?(?:有)?(?:比较|更|最)多(?:人|用户)(?:在)?(?:用|使用)?"
    r"|(?:用|使用)(?:的)?(?:人|用户)(?:数)?(?:哪个|哪款|谁)(?:比较|更|最)?多",
    re.I,
)
_DIFFERENT_AUDIENCE = re.compile(
    r"日活|周活|每天|每日|每周|付费|会员|订阅|注册|累计|新增|同时在线|使用次数|时长|下载|安装量|"
    r"(?<![a-z0-9_])(?:dau|wau)(?![a-z0-9_])", re.I,
)
_RATIO_UNIT = re.compile(
    r"百分(?:比|率|之几)|\(\s*%\s*\)|以\s*%\s*(?:表示|计)|(?:为|作|是)分母|分母(?:为|是|取|采用)"
)
_EXAMPLE_GROUPS = (
    {"markdown", "离线查看笔记(offline)"},
    {"主要功能", "使用限制"},
)
_EXAMPLES = set.union(*_EXAMPLE_GROUPS)


def _text(value):
    return unicodedata.normalize("NFKC", value or "").casefold().strip()


def _metrics(value):
    text = _text(value)
    matches = list(_METRIC.finditer(text))
    kinds = []
    for match in matches:
        if match.lastgroup == "other":
            continue
        # Exporting or importing an audience report asks about software behavior.
        before = re.split(r"[,;。?!]|以及", text[:match.start()])[-1]
        after = re.split(r"[,;。?!]|以及", text[match.end():])[0]
        if re.search(r"导出|导入", before) or re.match(r"(?:数据|统计)?(?:报表|报告|文件).{0,15}导[入出]", after):
            continue
        kind = RATE_DIMENSION if match.lastgroup == "rate" else MAU_DIMENSION
        # A separately stated output unit can specify how a single metric is measured.
        if len(matches) == 1 and _RATIO_UNIT.search(text):
            kind = RATE_DIMENSION
        if kind not in kinds:
            kinds.append(kind)
    if not matches and _POPULARITY.search(re.sub(r"\s+", "", text)) and not _DIFFERENT_AUDIENCE.search(text):
        kinds.append(MAU_DIMENSION)
    return kinds


def is_mau_dimension(value):
    return MAU_DIMENSION in _metrics(value)


def is_rate_dimension(value):
    return RATE_DIMENSION in _metrics(value)


def _example_key(value):
    return re.sub(r"\s+", "", _text(value))


def _mentioned_example(key, scenario):
    # Treat a familiar example as a real field when the question asks for it.
    return key.partition("(")[0] in scenario


def resolve_market_dimensions(scenario, dimensions):
    """Return effective fields and notices explaining any inferred comparison."""
    fields = []
    for dimension in dimensions:
        field = dimension.strip()
        parts = re.split(r"\s*(?:以及|和|及|与|、|\+)\s*", field)
        # The form accepts free text, so two simple metrics can occupy one field.
        if len(parts) > 1 and all(_BARE_METRIC.fullmatch(_text(part)) for part in parts):
            fields.extend(parts)
        elif field:
            fields.append(field)
    fields = list(dict.fromkeys(fields))
    requested = _metrics(scenario)
    example_keys = {_example_key(field) for field in fields}
    example_only = example_keys <= _EXAMPLES
    stale = set().union(*(group for group in _EXAMPLE_GROUPS if group <= example_keys))
    normal_scenario = _example_key(scenario)
    result, seen, notices = [], set(), []
    removed = []
    for field in fields:
        key = _example_key(field)
        if (requested and key in _EXAMPLES and (example_only or key in stale)
                and not _mentioned_example(key, normal_scenario)):
            removed.append(field)
            continue
        kinds = _metrics(field)
        seen.update(kinds)
        # Keep dates, denominators and other qualifiers supplied in the field.
        if len(kinds) == 1 and _BARE_METRIC.fullmatch(_text(field)):
            field = kinds[0]
        if field not in result:
            result.append(field)
    missing = [metric for metric in requested if metric not in seen]
    result.extend(missing)
    if removed:
        notices.append(f"已根据使用场景移除示例维度“{'、'.join(removed)}”。")
    if missing:
        if MAU_DIMENSION in missing and not _METRIC.search(_text(scenario)):
            notices.append("将使用人数多少按月活跃用户数（MAU）比较。")
        else:
            notices.append(f"按使用场景加入比较维度“{'、'.join(missing)}”。")
    return result, notices
