"""A conversational front end for the evidence-checked research pipeline."""

import re
from datetime import date, timedelta
from time import monotonic
from urllib.parse import quote, urlsplit

import streamlit as st

from market_routing import metric_kind
from research_question import (PERIOD_PATTERN, named_products_in_question, needs_intent_resolution,
                               plan_question, question_after_product_names)
from research_scope import MAX_PRODUCTS, validate_products


EXAMPLE = "腾讯视频和爱奇艺哪个用的人更多？"
_NO_RESEARCH = re.compile(
    r"^(?:(?:请|帮我|给我|麻烦你|你能|能不能)\s*)*(?:"
    r"(?:写|讲|创作|编)(?:一[首篇个段])?(?:诗|故事|笑话|情书|小说)|"
    r"(?:给我)?(?:订|预订)(?:机票|酒店)|(?:今[天晚]|明天|后天)?(?:的)?天气(?:怎么样|如何|预报)?[？?。！!]*$)"
)
_RECALL = re.compile(
    r"^(?:(?:请|那|能否|可以|帮我|再|给我|看一下|上[一轮次]+的?)\s*)*(?:"
    r"(?:依据|证据|来源|出处|原文|引用|链接)(?:是(?:什么|哪[个些里])|在哪[里儿]?|有哪些|呢|是什么)?|"
    r"(?:列出|给出|展示|展开|查看|核对)(?:一下)?(?:这些|上轮的|相关|原文)?(?:依据|证据|来源|出处|原文|引用|链接)|"
    r"为什么(?:这么说|这样说|得出这个结论)?|(?:总结|概括|回顾)(?:一下)?(?:刚才|上[一轮次]+)(?:的)?(?:结论|结果|回答)?)"
    r"(?:吗|呢)?[？?。！!]*$"
)
_TIER = r"免费版|付费版|个人版|团队版|企业版|专业版|基础版|标准版"
_TEAM = r"[一二两三四五六七八九十百千\d]+(?:人|名成员|位成员)(?:的)?(?:小)?团队"
_REGION = r"中国大陆|中国内地|全球|海外|国内|美国"
_PLATFORM = r"移动端|手机端|桌面端|网页端|安卓端|iOS端"
_SCOPE_GROUPS = [_TIER, PERIOD_PATTERN, _TEAM, _REGION, _PLATFORM]
_COUNT_METRICS = {"mau", "dau", "wau", "subscribers", "registered", "audience", "downloads"}
_NEXT_TOPIC = re.compile(r"^(?:那(?:么)?|再看(?:看)?|继续(?:比较)?|另外|还有|换成|如果(?:是)?|改成|只看)\s*")
_NEW_INTENT = re.compile(r"^(?:换个话题|重新比较|新问题|重新研究)\s*[，,：:]?\s*")
_AMBIGUOUS = re.compile(r"^(?:那|然后|继续|再看看|还有呢|详细[一点些]*|展开[一点些]*|它呢|这个呢)[？?。！!]*$")
_REPLACE_PRODUCT = re.compile(r"^(?:请)?[把将]\s*(.+?)\s*(?:换成|替换为|替换成)\s*(.+?)\s*[。！!]?$")
_ADD_PRODUCT = re.compile(r"^(?:请)?(?:再加上|再加入|加入产品|添加产品)\s*(.+?)\s*[。！!]?$")


def product_list(text):
    return [p.strip() for p in re.split(r"[、,，;；\n]+", text) if p.strip()]


def products_only(answer):
    """Accept a clarification such as 'Microsoft Teams 和 Zoom'."""
    text = answer.strip().rstrip("。.!！")
    if not text or re.search(r"[?？]|谁|哪个|哪款|如何|能否|是否", text):
        return []
    return named_products_in_question(text + " 哪款更便宜？")


def _change_products(question, previous):
    replacement = _REPLACE_PRODUCT.fullmatch(question)
    addition = _ADD_PRODUCT.fullmatch(question)
    if not (replacement or addition):
        return None
    products = previous["products"]
    if replacement:
        old, new = replacement.groups()
        if old.casefold() not in {name.casefold() for name in products}:
            if any(re.fullmatch(group, old) and re.fullmatch(group, new) for group in _SCOPE_GROUPS):
                return None
            raise ValueError("上一轮比较的是" + "、".join(products) + "。请写明要替换的产品。")
        updated = [new.strip() if p.casefold() == old.casefold() else p for p in products]
    else:
        new = addition[1]
        updated = [*products, *(products_only(new) or product_list(new))]
    if re.search(r"[？?，,；;]|能否|是否|再比较|继续比较|重新比较", new):
        raise ValueError("请在一个问题中写出完整的新产品名单和比较指标。")
    return validate_products(updated)


_POPULARITY_ASK = re.compile(
    r"(?:哪个|哪款|哪家|哪一个|哪一款|谁)\s*(?:平台|软件|产品|视频|app)?\s*(?:的)?"
    r"(?:(?:用|使用)(?:它)?的人|使用人数|用户(?:数|量)?|人用)(?P<degree>更|比较|最)?多", re.I)
_EXPLICIT_AUDIENCE = re.compile(r"付费|会员|订阅|注册|累计|新增|下载|安装|每天|每周|"
                                r"日活|周活|月活(?:跃用户)?(?:率|占比|比例)|\b(?:DAU|WAU)\b", re.I)
_SELECTING = re.compile(r"哪(?:一)?[个款家](?:最|更|比较)?(?:好用|合适|适合)|怎么选|如何选|选哪[个款家]|该选谁")


def question_suggestion(question, products):
    """Explain inferred criteria and keep the user's qualifiers in the editable text."""
    original = question.strip()
    names = named_products_in_question(original)
    body = question_after_product_names(original).strip() if names else original
    body = re.sub(r"^(?:请问一下|请问|帮我看看|我想知道)\s*[，,]?\s*", "", body, count=1).rstrip("？?。")
    if not body or not products:
        return original, []
    _, notes = plan_question(original, products)
    explanations = []
    if any("按月活跃用户数" in note for note in notes) and not _EXPLICIT_AUDIENCE.search(body):
        revised, count = _POPULARITY_ASK.subn(
            lambda m: "哪款产品的月活跃用户数（MAU）" + ("最高" if m["degree"] == "最" else "更高"), body)
        body = revised if count else body + "（使用人数按月活跃用户数 MAU 比较）"
        explanations.append("初稿将“使用人数”理解为月活跃用户数（MAU），即一个月内活跃的去重用户数。比较时要核对统计月份、覆盖范围和去重单位。")
    if any("成员人数上限、协作权限和用量限制" in note for note in notes):
        body = "核对免费版的成员人数上限、协作权限和用量限制后，" + body
        explanations.append("初稿将团队能否使用免费版拆成三个可核实的问题。团队规模和其他已写明的需求保留在问题中。")
    elif _SELECTING.search(body):
        body += "（请逐项说明每款产品满足哪些已提及的需求，并指出会影响选择的使用限制）"
    return body + "？比较对象：" + "、".join(products), explanations


def polish_question(question, products):
    return question_suggestion(question, products)[0]


def usage_line(snapshot):
    usage = snapshot["report"].get("usage")
    if not usage:
        return "接口未返回模型用量"
    calls = usage.get("requests")
    prefix = f"模型调用 {calls} 次" if isinstance(calls, int) else "模型调用次数未知"
    unreported = usage.get("unreported_requests", 0)
    if unreported:
        prefix += f" · {unreported} 次未返回完整 token 用量"
        if isinstance(calls, int) and calls == unreported:
            return prefix
        prefix += " · 已报告部分"
    input_count = usage.get("prompt_tokens", usage.get("input_tokens"))
    output_count = usage.get("completion_tokens", usage.get("output_tokens"))
    if input_count is None or output_count is None:
        return prefix + " · token 用量未知"
    return f"{prefix} · 输入 {input_count:,} / 输出 {output_count:,} tokens"


def _period_followup(short, last):
    """Keep the previous metric, changing just the period named in the new turn."""
    periods = list(dict.fromkeys(re.findall(PERIOD_PATTERN, last)))
    if len(periods) > 1:
        raise ValueError("上一轮涉及多个时期，请写明要沿用的指标和新的统计时期。")
    old = periods[0] if periods else ""
    compact = re.sub(r"\s+", "", old)
    if short in ("去年同期", "上年同期"):
        today = date.today()
        if compact in ("上月", "上个月", "这个月", "本月"):
            ref = today.replace(day=1) - timedelta(days=1) if compact.startswith("上") else today
            compact = f"{ref.year}年{ref.month}月"
        if compact.startswith(("今年", "去年")):
            year = today.year - int(compact.startswith("去年"))
            compact = f"{year}年" + compact[2:]
        match = re.fullmatch(r"(\d{4})年(.+)", compact)
        if not match:
            raise ValueError("要比较去年同期，请先给出作为基准的具体月份或季度。")
        short = f"{int(match[1]) - 1}年{match[2]}"
    elif re.fullmatch(r"\d{1,2}\s*月|第?[一二三四1-4]季度", short):
        if year := re.match(r"(?:\d{4}年|今年|去年)", compact):
            short = year[0] + short
    return last.replace(old, short) if old else f"{short}，{last}"


def _contextual_question(question, previous):
    """For elliptical follow-ups, reuse only explicitly stated conditions."""
    last = question_after_product_names(previous["scenario"]).strip()
    if replacement := _REPLACE_PRODUCT.fullmatch(question):
        old, new = replacement.groups()
        if old in last and any(re.fullmatch(group, old) and re.fullmatch(group, new) for group in _SCOPE_GROUPS):
            return last.replace(old, new)
    short = _NEXT_TOPIC.sub("", question.strip(), count=1).strip(" ，,？?。")
    short = re.sub(r"(?:的话|的情况)?呢$", "", short).strip()
    if not short:
        return question
    if short in ("去年同期", "上年同期") or re.fullmatch(PERIOD_PATTERN, short):
        return _period_followup(short, last)
    if short in ("付费会员", "付费用户", "付费订阅"):
        previous_fields = previous.get("dimensions") or [last]
        if all(metric_kind(field) in _COUNT_METRICS for field in previous_fields):
            short += "数"
        elif len(set(re.findall(_TIER, last))) == 1:
            return re.sub(_TIER, short, last)
        else:
            raise ValueError("你想比较付费会员的人数、价格，还是会员权限？")
    for group in _SCOPE_GROUPS:
        if re.fullmatch(group, short):
            if re.search(group, last):
                # When two distinct tiers or years are in scope there is no singular referent.
                old = list(dict.fromkeys(re.findall(group, last)))
                if len(old) > 1:
                    raise ValueError("上一轮有多个比较条件。请说明要替换哪一个，以及要沿用的指标。")
                return re.sub(group, lambda _: short, last)
            return f"在{short}的条件下，{last}"
    if _AMBIGUOUS.fullmatch(question.strip()):
        raise ValueError("你想进一步核对上轮的哪个指标？也可以直接问“依据是什么”。")
    # An explicitly new metric replaces the old one. Keep unambiguous limits
    # attached to a short follow-up, but let an explicitly supplied limit win.
    carry = []
    if _NEXT_TOPIC.match(question) or question.rstrip("？?。").endswith("呢"):
        for group in _SCOPE_GROUPS:
            old = list(dict.fromkeys(re.findall(group, last)))
            if len(old) == 1 and not re.search(group, short):
                carry.append(old[0])
    if carry:
        return "、".join(carry) + "条件下，" + short
    return short if _NEXT_TOPIC.match(question) or question.rstrip("？?。").endswith("呢") else question


def _report_message(history):
    return next((m for m in reversed(history) if "snapshot" in m), None)


def _source_link(source):
    url = str(source.get("url", ""))
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    title = re.sub(r"([\\\[\]*_`])", r"\\\1", str(source.get("title") or "查看原文"))
    return f"[{title}]({quote(url, safe=':/?#[]@!$&+,;=%~-._')})"


def _show_evidence(snapshot):
    sources = snapshot["sources"]
    for row in snapshot["report"]["rows"]:
        st.write(f"{row['product']} · {row['dimension']} · {row['status']}")
        st.write(row["claim"])
        source = sources.get(row.get("source_id"))
        if source and row.get("quote"):
            st.text(row["quote"])
            link = _source_link(source)
            if link:
                st.markdown(link)
            st.caption(f"来源 {source.get('id', '')} · 查阅于 {source.get('date', '未知')}")


def _show_report(message, export):
    snapshot = message["snapshot"]
    report = snapshot["report"]
    st.write(report["summary"])
    st.caption("、".join(snapshot["products"]) + f"　·　{snapshot['mode_label']}　·　"
               f"{snapshot.get('elapsed_seconds', 0):.1f} 秒　·　" + usage_line(snapshot))
    if report["rows"]:
        with st.expander("逐项比较与来源"):
            _show_evidence(snapshot)
    if team := report.get("team"):
        st.caption(f"共 {len(team['tasks'])} 个产品任务，最多 {team['workers']} 路并发，"
                   f"{team['reviewed']} 项进入复核，{team['failed']} 项执行异常。")
        with st.expander("按产品查看分工与耗时"):
            st.table([{"产品": t["product"], "状态": t["status"], "耗时（秒）": round(t["elapsed_seconds"], 2),
                       "请求": t["usage"]["requests"], "复核补回": t["recovered"],
                       "已读资料": len(t["opened_ids"])} for t in team["tasks"]])
    with st.expander("研究过程"):
        if snapshot.get("model"):
            st.caption("模型 " + snapshot["model"])
        st.write("实际研究问题")
        st.text(snapshot["scenario"])
        timeline = snapshot.get("progress_timeline") or snapshot.get("stages", [])
        for step in timeline:
            st.text(step)
        recorded = set(snapshot.get("stages", []))
        for entry in report.get("trace", []):
            if entry not in recorded:
                st.text(entry)
        for notice in snapshot.get("notices", []):
            st.caption(notice)
    if export is not None:
        st.download_button("下载本轮报告", export(snapshot), file_name=f"竞品研究-{message['turn']}.md",
                           mime="text/markdown", key=f"chat_download_{message['turn']}")
    if snapshot.get("run_id"):
        from analytics_ui import render_feedback
        render_feedback(snapshot, "chat_" + snapshot["run_id"])


def render_chat(run_research, skills, connectors, markdown_export=None, resolve_intent=None):
    """Render one chat in the current Streamlit session."""
    state = st.session_state
    history = state.setdefault("chat_history", [])
    previous_message = _report_message(history)
    previous = previous_message["snapshot"] if previous_message else None
    if previous:
        st.caption("当前比较　" + "、".join(previous["products"]))
    else:
        st.caption("在问题中写出产品名称和想核对的指标，也可以先填写产品名单。")

    with st.expander("产品名单与工具"):
        manual = product_list(st.text_input("默认产品名单（选填）", key="chat_products",
                              placeholder="用顿号或逗号分开，例如 腾讯视频、爱奇艺",
                              help=f"问题中点名的产品优先。每次可比较 2 至 {MAX_PRODUCTS} 款。"))
        skill_ids = st.multiselect("研究技能（Skill）", options=list(skills), format_func=skills.get,
                                    key="chat_skills", placeholder="选择本轮使用的技能")
        connector_ids = st.multiselect("外部工具（MCP）", options=list(connectors), format_func=connectors.get,
                                        key="chat_connectors", placeholder="选择本轮使用的连接器")
        if not connectors:
            st.caption("当前没有已配置的 MCP 服务。")
    optimize = st.checkbox("发送后先优化问题", key="chat_optimize",
                           help="查看、编辑优化稿或直接用原问题开始研究。")

    for message in history:
        with st.chat_message(message["role"]):
            if "snapshot" in message:
                _show_report(message, markdown_export)
            elif "recall" in message:
                source_message = history[message["recall"]]
                st.write(f"第 {source_message['turn']} 轮的研究结论")
                st.write(source_message["snapshot"]["report"]["summary"])
                _show_evidence(source_message["snapshot"])
                st.caption("沿用本轮已核对的资料 · 新增模型调用 0 次")
            else:
                st.write(message["text"])

    def reply(text):
        history.append({"role": "assistant", "text": text})
        st.rerun()

    def execute(draft, question):
        started = monotonic()
        timeline = []
        intent = draft.get("intent")
        if draft.get("resolve") and resolve_intent is not None:
            context = previous if draft["use_previous"] else None
            with st.spinner("正在核对产品、时间和比较维度…"):
                try:
                    intent = resolve_intent(question, context)
                except (ValueError, RuntimeError, OSError):
                    intent = {"method": "模型解析暂不可用，按原问题继续。"}
        metering = ""
        if intent and intent.get("usage", {}).get("requests"):
            metering = "\n\n" + usage_line({"report": intent})
        if intent and intent.get("clarification"):
            reply(intent["clarification"] + metering)
        try:
            products = validate_products((intent or {}).get("products") or draft["products"])
        except ValueError as exc:
            state["chat_needs_products"] = {"question": question}
            reply(f"{exc} 请回复产品名单，我会沿用刚才的问题。" + metering)
        effective = (intent or {}).get("question") or question
        with st.status("正在研究…", expanded=True) as progress:
            def on_progress(stage):
                entry = f"{monotonic() - started:.1f} 秒 · {stage}"
                timeline.append(entry)
                progress.write(entry)

            try:
                options = {"intent": intent} if intent else {}
                snapshot = run_research(products, effective, skill_ids, connector_ids, on_progress, **options)
            except (OSError, RuntimeError, ValueError) as exc:
                progress.update(label="本轮研究未完成", state="error")
                retry = {"products": products, "question": effective}
                if intent and intent.get("dimensions"):
                    retry["intent"] = {"method": "沿用已解析的研究维度。", "dimensions": intent["dimensions"],
                                       "products": products, "question": effective, "usage": {}, "elapsed_seconds": 0}
                state["chat_retry"] = retry
                reply(f"本轮研究在 {monotonic() - started:.1f} 秒后停止。{exc}" + metering)
            snapshot.setdefault("elapsed_seconds", monotonic() - started)
            snapshot["progress_timeline"] = timeline
            turn = 1 + sum("snapshot" in m for m in history)
            history.append({"role": "assistant", "snapshot": snapshot, "turn": turn, "manual_at_run": manual})
            state.pop("chat_retry", None)
            progress.update(label="研究完成", state="complete")
        st.rerun()

    def prepare(question, products, last, *, replacing_names=False, allow_model=False):
        assisted = allow_model and resolve_intent is not None and needs_intent_resolution(question, last)
        if not assisted:
            try:
                products = validate_products(products)
            except ValueError as exc:
                state["chat_needs_products"] = {"question": question}
                reply(f"{exc} 请回复产品名单，我会沿用刚才的问题。")
        effective = question_after_product_names(question) if replacing_names else question
        if last:
            try:
                effective = _contextual_question(effective, last)
            except ValueError as exc:
                reply(str(exc))
        draft = {"original": question, "question": effective or "主要功能与使用限制", "products": products,
                 "resolve": assisted, "use_previous": last is not None}
        if optimize:
            draft["revision"], draft["explanations"] = question_suggestion(draft["question"], products)
            state["chat_draft"] = draft
            state["chat_draft_text"] = draft["revision"]
            st.rerun()
        execute(draft, draft["question"])

    def finish_draft(action):
        draft = state["chat_draft"]
        if action == "cancel":
            state.pop("chat_draft")
            history.append({"role": "assistant", "text": "已取消这次研究。"})
            return
        value = state["chat_draft_text"].strip() if action == "edit" else draft["question"]
        if not value:
            return
        context = previous if draft["use_previous"] else None
        draft["resolve"] = bool(resolve_intent and not manual and needs_intent_resolution(value, context))
        if named := named_products_in_question(value):
            draft["products"] = named
        state["chat_confirmed"] = (state.pop("chat_draft"), value)

    pending = state.get("chat_needs_products")
    if confirmed := state.pop("chat_confirmed", None):
        execute(*confirmed)
    if draft := state.get("chat_draft"):
        st.write("确认研究问题")
        st.caption("原始提问　" + draft["original"])
        for explanation in draft.get("explanations", []):
            st.caption(explanation)
        if "chat_draft_text" not in state:
            state["chat_draft_text"] = draft["revision"]
        updated = st.text_area("优化稿（可编辑）", key="chat_draft_text", max_chars=2000)
        draft["revision"] = updated
        first, second, third = st.columns(3)
        first.button("使用编辑稿", key="chat_use_edit", type="primary", disabled=not updated.strip(),
                     on_click=finish_draft, args=("edit",))
        second.button("沿用原问题", key="chat_use_original", on_click=finish_draft, args=("original",))
        third.button("取消", key="chat_cancel_draft", on_click=finish_draft, args=("cancel",))
        return

    if pending and manual and st.button("用填写的名单继续", key="chat_continue"):
        state.pop("chat_needs_products")
        prepare(pending["question"], manual, None, replacing_names=True)
    retry = state.get("chat_retry")
    if retry and st.button("重试本轮研究", key="chat_retry_action"):
        execute(retry, retry["question"])

    question = st.chat_input("例如：" + EXAMPLE if not previous else "继续追问，或输入另一组产品…",
                             key="chat_question", max_chars=1000)
    if not question or not question.strip():
        return
    question = question.strip()
    history.append({"role": "user", "text": question})
    with st.chat_message("user"):
        st.write(question)
    state.pop("chat_retry", None)
    state.pop("chat_needs_products", None)
    if _NO_RESEARCH.match(question):
        reply("这里可以比较产品的功能、价格和市场指标。你想研究哪些产品，核对什么问题？")
    reset = bool(_NEW_INTENT.match(question))
    body = _NEW_INTENT.sub("", question, count=1)
    if _RECALL.fullmatch(body) and not reset:
        if not previous:
            reply("先告诉我想比较的产品和问题，研究完成后可以查看每项结论的原文。")
        history.append({"role": "assistant", "recall": next(i for i, m in enumerate(history) if m is previous_message)})
        st.rerun()
    if previous and not pending and not reset:
        try:
            changed = _change_products(body, previous)
        except ValueError as exc:
            reply(str(exc))
        if changed:
            prepare(question_after_product_names(previous["scenario"]), changed, None)
    if pending and (supplied := products_only(body)):
        prepare(pending["question"], supplied, None, replacing_names=True)
    named = named_products_in_question(body)
    if not named and (only := products_only(body)):
        # A first message may contain just two product names without any predicate.
        prepare("主要功能、价格和使用限制", only, None)
    if named:
        products = named
    elif previous and not reset and (not manual or manual == previous_message.get("manual_at_run")):
        products = previous["products"]
    else:
        products = manual
    inherit = previous if previous and not reset and not named and products == previous["products"] else None
    prepare(body, products, inherit, allow_model=not manual)
