"""Answer a product question using references to the report's checked rows."""

import re
from decimal import Decimal
from unicodedata import normalize

from market_intent import is_rate_dimension
from market_routing import metric_kind

_PRICE = re.compile(r"价[格钱]|定价|月费|年费|收费|费用|付费套餐|便宜|最贵|更贵|多少钱|pricing|price|cheaper|cost", re.I)
_KINDS = {"price", "feature", "comparison"}


def model_answer_instruction(question):
    if not question or not question.strip():
        return ""
    return ('针对用户原问题，在最终 JSON 的 rows 同级加上 answer，如 '
            '"answer":{"kind":"price","dimensions":["价格"]}。kind 用 price（比价）、'
            'feature（功能或限制）或 comparison（综合比较）。dimensions 照抄回答问题所需的全部维度，'
            '即使某款产品缺资料也要选入对应维度。选择的行应直接回答用户，保留套餐、计费周期、'
            '适用条件和具体功能的原文。无需另写答案或自行指定赢家。')


def _plain(text):
    return re.sub(r"\s+", "", normalize("NFKC", text).casefold()).strip("。.!！?？")


# Accept one standalone subscription price. Additional prose may change what the
# price buys (trial, discount, minimum spend, etc.), so leave it to the reader.
_AMOUNT = r"(?:人民币|美元|港币|港元|欧元|rmb|cny|usd|hkd|eur|[$¥€])?\d+(?:\.\d+)?(?:美元|人民币|港币|港元|欧元|元|rmb|cny|usd|hkd|eur)?"
_SCOPE = r"(?:个人版|团队版|专业版|标准版|基础版|会员|个人|家庭版|pro|basic|standard|premium)?"
_PERIOD = r"(?:月费|年费|每(?:人|位用户)?每?[年月]|/(?:人/)?[年月]|/(?:user/)?(?:mo(?:nth)?|y(?:ea)?r)|per(?:userper)?(?:month|year))"
_PRICE_LINE = re.compile(rf"(?P<plan>{_SCOPE})(?:[:：])?(?:(?P<before>{_PERIOD})(?:为|是|[:：])?(?P<after_price>{_AMOUNT})|(?P<before_price>{_AMOUNT})(?P<after>{_PERIOD}))")


def _listed_price(row):
    quote = _plain(row["quote"])
    product = _plain(row["product"])
    match = _PRICE_LINE.fullmatch(quote)
    if not match and product and quote.startswith(product):
        match = _PRICE_LINE.fullmatch(quote[len(product):].lstrip(":"))
    if not match:
        return None
    amount = match["before_price"] or match["after_price"]
    number = re.search(r"\d+(?:\.\d+)?", amount)
    currency = amount[:number.start()] + amount[number.end():]
    if not currency:
        return None
    period = match["before"] or match["after"]
    cadence = "月" if re.search(r"月|mo", period) else "年"
    per_user = bool(re.search(r"人|用户|user", period))
    basis = (match["plan"], cadence, per_user, currency)
    return basis, Decimal(number[0])


def _without_products(text, rows):
    # Strip a list only if it names the complete selection. A product name
    # occurring inside a feature or a condition is part of the question.
    names = {_plain(row["product"]) for row in rows}
    name = "(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + ")"
    join = r"(?:以及|还是|和|与|、|,|/|vs\.?|and)"
    subject = rf"(?P<names>{name}(?:{join}{name})+)"
    text = _plain(text)
    match = re.search(subject, text)
    if match and set(re.findall(name, match["names"])) == names:
        return text[:match.start()] + text[match.end():]
    return text


def _price_question_matches(question, rows, basis):
    # Only make a price judgement for a bare price question or a plan explicitly
    # named in both excerpts. Preserve additional conditions as an open question.
    text = _without_products(question, rows)
    plan, period, per_user, _ = basis
    if plan:
        text = text.replace(plan, "")
    if per_user:
        text = re.sub(r"每人|每位用户", "", text)
    text = re.sub(rf"{period}费|每{period}|按{period}|{period}付", "", text)
    text = re.sub(r"(?:这|那)?(?:几|多|两|[二三四五六七八2-8])(?:款|个|家)(?:产品|软件|工具|平台|app)?", "", text)
    return not re.sub(r"请问|请比较|比较一下|对比一下|比较|对比|哪个|哪家|哪款|哪些|谁|"
                      r"分别|价格|价钱|定价|费用|收费|多少钱|是多少|多少|贵|便宜|低|高|相同|一样|"
                      r"怎么样|如何|一点儿?|一些|的|是|和|与|最|更|吗|[,，、:。?？]", "", text)


def _price_comparison(rows, question):
    prices = [_listed_price(row) for row in rows]
    if (not all(prices) or len({p[0] for p in prices}) != 1
            or not _price_question_matches(question, rows, prices[0][0])):
        return "按所问条件，现有引文不足以确定各款产品的价格高低。"
    amounts = [p[1] for p in prices]
    def at_price(value):
        return "、".join(row["product"] for row, amount in zip(rows, amounts) if amount == value)

    low, high = min(amounts), max(amounts)
    if low == high:
        return f"按引文列出的计费方式，{at_price(low)} 的标价相同。"
    if len(rows) == 2:
        return f"按引文列出的计费方式，{at_price(low)} 的标价低于 {at_price(high)}。"
    low_label = "并列最低" if amounts.count(low) > 1 else "最低"
    high_label = "并列最高" if amounts.count(high) > 1 else "最高"
    return f"按引文列出的计费方式，{at_price(low)} 的标价{low_label}，{at_price(high)} 的标价{high_label}。"


_CONDITION = re.compile(r"仅|除非|如果|限于|套餐|付费版|桌面版|移动版|企业版|免费版|"
                        r"\b(?:only|unless|except|requires?|paid|desktop|enterprise|premium)\b", re.I)
_NEGATIVE = re.compile(r"不支持|不可以|不能|不允许|无法|\b(?:not|cannot|unsupported|unavailable)\b", re.I)


def _feature_support(row, feature):
    # Only a plain, explicit yes/no statement about this exact feature can
    # identify a supported product. Preserve longer, qualified quotes as-is.
    text = _plain(row["claim"])
    text = text.removeprefix(_plain(row["product"])).lstrip(":")
    if _CONDITION.search(row["quote"]):
        return None
    if text in {f"支持{feature}", f"可以{feature}", f"可{feature}", f"能够{feature}", f"supports{feature}"}:
        return None if _NEGATIVE.search(row["quote"]) else True
    if text in {f"不支持{feature}", f"暂不支持{feature}", f"不可以{feature}", f"doesnotsupport{feature}"}:
        return False if _NEGATIVE.search(row["quote"]) else None
    return None


def _asked_feature(text, rows):
    feature = _without_products(text, rows).removeprefix("请问").lstrip(",，:")
    return re.sub(r"^(?:(?:这|那)?(?:几|多|两|[二三四五六七八2-8])(?:款|家|个)(?:产品|软件|工具|平台|app)?|两者)?"
                  r"(?:哪个|哪家|哪款|哪些|谁)?(?:都)?(?:可以|是否支持|能否|能不能|支持|能)?", "", feature).removesuffix("吗")


def _feature_comparison(rows, dimension, question):
    feature = _asked_feature(dimension, rows)
    if question and _asked_feature(question, rows) != feature:
        return ""
    if not feature or feature in {"功能", "主要功能", "特性", "使用限制", "功能对比"}:
        return ""
    states = [_feature_support(row, feature) for row in rows]
    if None in states:
        return ""
    join = " 和 " if len(rows) == 2 else "、"
    yes = join.join(r["product"] for r, state in zip(rows, states) if state)
    no = join.join(r["product"] for r, state in zip(rows, states) if not state)
    if not no:
        return f"{yes} 都支持{feature}。"
    if not yes:
        return f"{no} 的资料均明确写明不支持{feature}。"
    return f"{yes} 支持{feature}，{no} 的资料明确写明不支持。"


def _finding(row):
    claim = row["claim"].strip().rstrip("。.!！")
    quote = row["quote"].strip().rstrip("。.!！")
    # A short paraphrase can drop a plan, period or negation. Preserve the
    # cited wording when it changes the scope of that paraphrase.
    if (_listed_price(row) is not None or
            _CONDITION.search(quote) and not _CONDITION.search(claim) or
            bool(_NEGATIVE.search(quote)) != bool(_NEGATIVE.search(claim))):
        claim = quote
    product = row["product"]
    if claim.startswith(product):
        return claim + "。"
    if claim.startswith(("支持", "不支持", "可", "不可以", "仅", "允许", "暂不", "提供", "需要")):
        return f"{product} {claim}。"
    return f"{product} 的资料显示，{claim}。"


_SELECTION = re.compile(
    r"(?:哪[一]?[款个家些]|谁).{0,28}?(?:适合|合适|值得推荐|值得选)|(?:适合|合适).{0,20}?哪[款个家]|"
    r"选哪[款个家]|(?:怎么|如何)选(?:择)?(?=[呀呢啊？?。，,\s]|$)|"
    r"(?:请|帮我|给我|能否|可以)?推荐(?:一款|一个软件|哪款|一下)|有什么推荐[呢？?。\s]*$"
)


def _has_evidence(row):
    return row["status"] == "有依据" and row.get("quote") and row.get("source_id") and row.get("claim")


def selection_summary(question, rows, dimensions):
    """Answer a suitability question once, grouping verified facts and outstanding conditions."""
    if len(dimensions) < 2 or not _SELECTION.search(question):
        return None
    products = list(dict.fromkeys(r["product"] for r in rows))
    grid = {(r["product"], r["dimension"]): r for r in rows}
    if len(products) < 2 or len(grid) != len(rows) or any((p, d) not in grid for p in products for d in dimensions):
        return None

    prefixes = {d.rpartition("的")[0] for d in dimensions}
    scope = prefixes.pop() if len(prefixes) == 1 else ""
    labels = {d: d.removeprefix(scope + "的").rstrip("？?") if scope else d.rstrip("？?") for d in dimensions}
    condition = "按" + (scope + "的条件" if scope else "你列出的条件")
    parts, unknown_groups, support = [], {}, {}
    has_gap = False
    for product in products:
        facts, missing = [], []
        for dimension in dimensions:
            row = grid[product, dimension]
            if _has_evidence(row):
                facts.append(_finding(row))
                if re.search(r"待核实|尚需核实|未明确|未说明", row["claim"]):
                    missing.append(labels[dimension])
            else:
                missing.append(labels[dimension])
        if not missing:
            support[product] = [_feature_support(grid[product, d], _plain(labels[d])) for d in dimensions]
        has_gap |= bool(missing)
        if facts:
            paragraph = "".join(dict.fromkeys(facts))
            if missing:
                paragraph += "仍需核实" + "、".join(missing) + "。"
            parts.append(paragraph)
        else:
            unknown_groups.setdefault(tuple(missing), []).append(product)
    for missing, names in unknown_groups.items():
        parts.append("、".join(names) + "的" + "、".join(missing) + "均待核实。")
    if has_gap:
        lead = condition + "，现有资料还不足以选定一款。"
    elif all(None not in states for states in support.values()):
        matches = [product for product, states in support.items() if all(states)]
        lead = ("同时要求" + "、".join(labels.values()) + "时，"
                + ("、".join(matches) + "满足全部要求。" if matches else "所选产品均不能满足全部要求。"))
    else:
        lead = condition + "，各款产品都有可核实的资料。最终选择取决于你更看重哪项要求。"
    return "\n\n".join([lead, *parts])


def _answers(dimensions, rows, kind, question=""):
    if selection := selection_summary(question, rows, dimensions):
        return selection
    products = list(dict.fromkeys(r["product"] for r in rows))
    paragraphs = []
    for dimension in dimensions:
        group = [r for r in rows if r["dimension"] == dimension]
        if len(group) != len(products) or {r["product"] for r in group} != set(products):
            return None
        checked = [r for r in group if _has_evidence(r)]
        missing = [r["product"] for r in group if r not in checked]
        facts = "".join(_finding(r) for r in checked)
        if missing:
            answer = facts + f"{'、'.join(missing)} 在这项上缺少可核实的资料，暂时无法比较全部所选产品。"
            if is_rate_dimension(dimension):
                answer += "月活率还需核对同月、同一范围的分母。"
        elif metric_kind(dimension):
            answer = facts + "各项引文的统计来源、月份、人群范围与指标定义尚未全部核对为一致，无法据此排名。"
        elif _PRICE.search(dimension) or (kind == "price" and len(dimensions) == 1):
            answer = _price_comparison(checked, question or dimension) + facts
        else:
            answer = _feature_comparison(checked, dimension, question if len(dimensions) == 1 else "") or facts
        if len(dimensions) > 1 or not checked:
            answer = f"关于“{dimension.rstrip('？?')}”，{answer}"
        paragraphs.append(answer)
    return "\n\n".join(paragraphs) or None


def parse_question_answer(raw, rows, *, question=""):
    """Use a model's choice of dimensions, never its suggested winner or prose."""
    answer = raw.get("answer") if isinstance(raw, dict) else None
    if not isinstance(answer, dict):
        return None
    kind = answer.get("kind")
    selected = answer.get("dimensions")
    available = {r["dimension"] for r in rows}
    if (not isinstance(kind, str) or kind not in _KINDS or not isinstance(selected, list)
            or not selected or any(not isinstance(d, str) or d not in available for d in selected)):
        return None
    fields = list(dict.fromkeys([*selected, *(r["dimension"] for r in rows)]))
    return _answers(fields, rows, kind, question)


def row_question_answer(question, rows):
    """Provide the same evidence-based comparison for older models and offline runs."""
    if not question or not question.strip() or not rows:
        return None
    fields = list(dict.fromkeys(r["dimension"] for r in rows))
    return _answers(fields, rows, "price" if _PRICE.search(question) else "comparison", question)
