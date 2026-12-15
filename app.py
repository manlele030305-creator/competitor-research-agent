"""Local Streamlit interface for the evidence-based product comparison."""

import re
import sys
from datetime import datetime
from functools import partial
from time import perf_counter

import streamlit as st

from cloud_settings import TOKENHUB_BASE_URL, get_api_key, get_base_url
from research_agent import (
    BASE_URL_PATTERN, DEFAULT_MODEL, HUNYUAN_MODEL, LOCAL_MODEL,
    ResearchError, get_local_models, requires_research_model, run_baseline, run_research,
)
from research_intake import prepare_research_sources
from research_question import named_products_in_question, plan_question, question_after_product_names
from research_scope import MAX_PRODUCTS, validate_products
from research_tools import load_sources
from research_metrics import finish, log_failure, measured
from semantic_retrieval import LABELS, available, retrieval_session


DEFAULT_DIMENSIONS = ["回听原话", "导出逐字稿", "免费额度"]
DEFAULT_SCENARIO = "我每周做三次用户访谈，想回听受访者的原话，导出逐字稿用于整理，并核实免费版的限制。"
DEMO = "规则演示"
LOCAL = "本机千问"
LIVE = "云端千问"
HUNYUAN = "腾讯混元（TokenHub）"
AGENT = "按需检索（Agent）"
DIRECT = "一次读完资料"
ANY_PRODUCTS = "按产品名称查找"
LIBRARY = "已有资料库"


def split_dimensions(value):
    return [item.strip() for item in re.split(r"[,，、\n]", value) if item.strip()]


def migrate_question_form(state, name_keys):
    # Changed widget labels create new Streamlit IDs. Copy user input before rendering.
    products = [state.get(key, "") for key in name_keys]
    question = state.get("web_scenario", "")
    if question in ("选择长期记录个人笔记的工具，逐项核实两款产品的功能与限制。",
                    "比较两款产品公开提供的功能与使用限制。"):
        question = ""
    if products == ["Obsidian", "Joplin"] and not any(
        state.get(f"tool_urls_{i}_{name.casefold()}", "").strip() for i, name in enumerate(products)
    ):
        products = ["", ""]
    state["web_scenario"] = question
    for index, (key, product) in enumerate(zip(name_keys, products)):
        state[key] = product
        url_key = f"tool_urls_{index}_{product.strip().casefold()}"
        entered_urls = state.get(url_key)
        if entered_urls:
            state[url_key] = entered_urls
    for key in ("web_example_pair", "web_dimensions", "web_metric_choice",
                "preview_metric_choice", "prepared_sources"):
        state.pop(key, None)


def remove_web_product(index):
    state = st.session_state
    count = state["web_product_count"]
    for slot in range(index, count - 1):
        state[f"tool_name_{slot}"] = state[f"tool_name_{slot + 1}"]
    state.pop(f"tool_name_{count - 1}", None)
    state["web_product_count"] = count - 1


def web_research_inputs():
    state = st.session_state
    if "web_example_pair" in state:
        migrate_question_form(state, ("tool_name_0", "tool_name_1"))

    count = state.get("web_product_count", 2)
    current = tuple(state.get(f"tool_name_{i}", "").strip() for i in range(count))
    question = state.get("web_scenario", "").strip()
    previous = state.get("question_inputs")
    if previous and current != previous[0] and question == previous[1]:
        if named_products_in_question(question):
            state["web_scenario"] = question_after_product_names(question)
        elif len(current) == len(previous[0]) and all(previous[0]):
            # A pronoun in an old question referred to the previous selection.
            state["web_scenario"] = ""
    question = st.text_area(
        "想比较什么？", key="web_scenario", max_chars=1000,
        placeholder="例如：比较 Notion、飞书文档和语雀，五人团队用免费版哪款更合适？",
        help=f"可以在问题里写出产品名称，也可以手动填写。每次可比较 2 至 {MAX_PRODUCTS} 款。",
    ).strip()
    named = named_products_in_question(question)
    if 2 <= len(named) <= MAX_PRODUCTS and (not previous or question != previous[1]):
        state["web_product_count"] = len(named)
        for i, name in enumerate(named):
            state[f"tool_name_{i}"] = name
    count = st.columns(3)[0].number_input(
        "比较产品数量", min_value=2, max_value=MAX_PRODUCTS, step=1, key="web_product_count",
    )
    labels = [f"第{n}款产品" for n in "一二三四五六七八"[:count]]
    products = []
    for index, label in enumerate(labels):
        if index % 2 == 0:
            columns = st.columns(2)
        column = columns[index % 2]
        products.append(column.text_input(label, key=f"tool_name_{index}", max_chars=120).strip())
        if count > 2:
            column.button(f"移除{label}", key=f"remove_product_{index}", on_click=remove_web_product, args=(index,))

    # Move existing links with their product when an edit changes row positions.
    if previous and tuple(products) != previous[0]:
        old_urls = {p.casefold(): state.get(f"tool_urls_{i}_{p.casefold()}", "")
                    for i, p in enumerate(previous[0]) if p}
        for index, product in enumerate(products):
            state[f"tool_urls_{index}_{product.casefold()}"] = old_urls.get(product.casefold(), "")
    state["question_inputs"] = (tuple(products), question)
    urls = {}
    with st.expander("补充资料链接（选填）"):
        for index, product in enumerate(products):
            if index % 2 == 0:
                columns = st.columns(2)
            label = product or labels[index]
            entered = columns[index % 2].text_area(
                f"{label}的资料链接", key=f"tool_urls_{index}_{product.casefold()}",
                placeholder="每行一个官网页面或公开报告网址，最多 4 个", height=70,
            )
            urls[product] = list(dict.fromkeys(url.strip() for url in entered.splitlines() if url.strip()))
    return question, products, urls


def show_source_preview(products, cards, notices):
    for notice in notices:
        st.caption(notice)
    for product in products:
        pages = {}
        for card in cards:
            if card["product"] == product:
                pages.setdefault(card["url"], []).append(card)
        if pages:
            st.write(f"**{product}**")
        for url, page_cards in pages.items():
            first = page_cards[0]
            st.link_button(first["title"], url)
            st.caption(f"查阅于 {first['date']}　·　{len(page_cards)} 张证据卡")
            excerpts = [card["text"] for card in page_cards if card.get("source_kind") == "market_report"]
            for excerpt in dict.fromkeys(excerpts or [first["text"]]):
                st.text(excerpt)


def markdown_report(snapshot):
    report = snapshot["report"]
    lines = [
        "# 竞品研究报告", "",
        f"产品：{'、'.join(snapshot['products'])}",
        f"模式：{snapshot['mode_label']}　生成时间：{snapshot['created']}",
        "", "## 研究场景", "", snapshot["scenario"], "",
        "## 研究结果", "", report["summary"],
    ]
    for row in report["rows"]:
        lines.extend([
            "", f"### {row['product']} · {row['dimension']}", "",
            f"**{row['status']}**　{row['claim']}",
        ])
        source = snapshot["sources"].get(row.get("source_id"))
        if source and row.get("quote"):
            lines.extend([
                "", "> " + row["quote"].replace("\n", "\n> "), "",
                f"资料 {source['id']} · [{source['title']}]({source['url']})（查阅于 {source['date']}）",
            ])
    if snapshot.get("source_mode") == ANY_PRODUCTS:
        lines.extend(["", "## 本次查阅的页面", ""])
        for product in snapshot["products"]:
            pages = {s["url"]: s for s in snapshot["sources"].values() if s["product"] == product}
            lines.extend(f"- {product} · [{s['title']}]({s['url']})（查阅于 {s['date']}）" for s in pages.values())
            if not pages:
                lines.append(f"- {product} · 未取得可用资料")
        lines.extend(snapshot.get("notices", []))
    return "\n".join(lines) + "\n"


def show_report(snapshot):
    report = snapshot["report"]
    products = snapshot["products"]
    rows = {(r["product"], r["dimension"]): r for r in report["rows"]}
    st.divider()
    st.header("比较结果")
    st.write(report["summary"])
    st.caption(f"{' 与 '.join(products)}　·　{snapshot['mode_label']}　·　{snapshot['created']}")
    cited_reports = {}
    for row in report["rows"]:
        source = snapshot["sources"].get(row.get("source_id"))
        if source and source.get("source_kind") == "market_report":
            cited_reports[source["url"]] = source["title"].rsplit(" · ", 1)[-1]
    for url, title in cited_reports.items():
        st.link_button(f"统计来源 · {title}", url)

    comparison = []
    visible_dimensions = []
    dimension_heading = "维度"
    while dimension_heading in products:
        dimension_heading = "比较" + dimension_heading
    for dimension in snapshot["dimensions"]:
        if (snapshot["source_mode"] == ANY_PRODUCTS
                and not any(rows[(p, dimension)]["status"] == "有依据" for p in products)):
            continue
        item = {dimension_heading: dimension}
        for product in products:
            row = rows[(product, dimension)]
            item[product] = f"{row['status']} · {row['claim']}"
        comparison.append(item)
        visible_dimensions.append(dimension)
    if comparison:
        if len(products) > max(3, len(visible_dimensions)):
            product_heading = "产品"
            while product_heading in visible_dimensions:
                product_heading = "比较" + product_heading
            comparison = [
                {product_heading: p, **{item[dimension_heading]: item[p] for item in comparison}}
                for p in products
            ]
        st.dataframe(comparison, hide_index=True, use_container_width=True)
    st.download_button(
        "下载 Markdown 报告", markdown_report(snapshot),
        file_name="竞品研究报告.md", mime="text/markdown",
    )

    if visible_dimensions:
        st.subheader("核对证据")
    for dimension in visible_dimensions:
        with st.expander(dimension):
            for product in products:
                row = rows[(product, dimension)]
                source = snapshot["sources"].get(row.get("source_id"))
                st.write(f"**{product}**　{row['status']}")
                st.write(row["claim"])
                if source and row.get("quote"):
                    st.text(row["quote"])
                    st.link_button(source["title"], source["url"])
                    st.caption(f"资料编号 {source['id']}　·　查阅于 {source['date']}")

    if snapshot["source_mode"] == ANY_PRODUCTS:
        with st.expander("本次查阅的资料"):
            show_source_preview(products, snapshot["sources"].values(), snapshot["notices"])

    with st.expander("工具调用与用量"):
        for step in report["trace"]:
            st.text(step)
        active_model = snapshot.get("model", DEFAULT_MODEL if snapshot.get("live") else None)
        if active_model:
            usage = report.get("usage") or {}
            if usage:
                count_in = usage.get("prompt_tokens", usage.get("input_tokens", 0))
                count_out = usage.get("completion_tokens", usage.get("output_tokens", 0))
                st.caption(f"模型 {active_model}　·　请求 {usage.get('requests', 0)} 次　·　输入 {count_in} tokens　·　输出 {count_out} tokens")
            else:
                st.caption("本次接口未返回用量。")
        else:
            st.caption("本次模型调用次数为 0。")


def local_model_status():
    try:
        installed = get_local_models()
    except ResearchError as exc:
        return str(exc)
    return "" if LOCAL_MODEL in installed else f"Ollama 已启动，尚未找到模型 {LOCAL_MODEL}。"


def main():
    st.set_page_config(page_title="竞品研究助手", layout="wide")
    from weekly_subscription import start_app_scheduler
    start_app_scheduler()
    page = st.sidebar.radio("工作台", ["研究对话", "知识库", "订阅任务", "工具中心", "评测与成本", "表单研究"],
                            key="workspace_page")
    if page == "评测与成本":
        from analytics_ui import render_dashboard
        render_dashboard()
        return
    if page not in ("知识库", "订阅任务"):
        st.title("竞品研究助手" if page == "研究对话" else page)
    if page == "知识库":
        from knowledge_ui import render_knowledge_page
        render_knowledge_page()
        return
    if page == "订阅任务":
        from knowledge_ui import render_subscription_page
        render_subscription_page()
        return
    if page == "工具中心":
        from workbench_tools import render_tool_center
        render_tool_center()
        return
    source_mode = (st.radio("研究范围", [ANY_PRODUCTS, LIBRARY], horizontal=True, key="source_mode")
                   if page == "表单研究" else ANY_PRODUCTS)
    custom = source_mode == ANY_PRODUCTS
    library_error = ""
    try:
        sources = load_sources()
    except ValueError as exc:
        library_error = f"资料库校验失败。{exc}"
        sources = []
    except (OSError, KeyError):
        library_error = "资料库读取失败。请检查 data/sources.json 后刷新页面。"
        sources = []
    if library_error and not custom:
        st.error(library_error)
        return
    names = list(dict.fromkeys(source["product"] for source in sources))
    available_dimensions = list(dict.fromkeys([
        *DEFAULT_DIMENSIONS, *(tag for source in sources for tag in source["tags"]),
    ]))
    if not custom and len(names) < 2:
        st.error("资料库需要至少两款产品，请在 data/sources.json 补充资料。")
        return
    known_pair = ["飞书妙记", "腾讯会议"]
    initial = known_pair if all(name in names for name in known_pair) else names[:2]
    with st.sidebar:
        st.header("研究设置")
        modes = [HUNYUAN, LIVE, LOCAL, DEMO]
        selected_mode = st.radio(
            "运行模式", modes, index=modes.index(LOCAL) if "--local" in sys.argv[1:] else 0,
            key="research_mode",
        )
        cloud = selected_mode in (HUNYUAN, LIVE)
        local = selected_mode == LOCAL
        mode = {HUNYUAN: "hunyuan", LIVE: "live", LOCAL: "local", DEMO: "demo"}[selected_mode]
        model = {HUNYUAN: HUNYUAN_MODEL, LIVE: DEFAULT_MODEL, LOCAL: LOCAL_MODEL, DEMO: None}[selected_mode]
        base_url = ""
        api_key = ""
        entered_key = ""
        version = st.session_state.get("key_widget_version", 0)
        if local:
            st.caption(f"{LOCAL_MODEL} 在本机 Ollama 中分析研究场景和资料。")
            if custom:
                st.caption("需要新资料时，查找和读取网页会访问外部网站。")
            else:
                local_status = local_model_status()
                if local_status:
                    st.warning(local_status)
                    st.caption("如需启动项目自带的 Ollama，请在项目目录运行 python start_local.py。")
                    st.button("重新检测本机模型")
                else:
                    st.caption("本机 Ollama 已就绪。")
        elif cloud:
            if selected_mode == HUNYUAN:
                provider = "腾讯 TokenHub"
                saved_key = get_api_key("hunyuan")
                base_url = TOKENHUB_BASE_URL
                key_setup = "设置 TOKENHUB_API_KEY，或在 Windows 运行 python cloud_settings.py --provider hunyuan"
            else:
                provider = "百炼"
                saved_key = get_api_key()
                key_setup = "配置 DASHSCOPE_API_KEY 环境变量"
                base_url = st.text_input(
                    "北京地域 Base URL",
                    value=get_base_url(),
                    help="可从百炼北京地域的业务空间复制兼容接口地址。",
                ).strip().rstrip("/")
            st.caption(f"{provider} 将使用 {model} 处理研究场景和选中的资料。")
            entered_key = st.text_input(
                f"{provider} API Key", type="password", key=f"credential_{mode}_{version}",
                placeholder="已配置密钥，留空即可使用" if saved_key else "输入本次请求的密钥",
                help=f"留空时使用已为{provider}配置的环境变量或当前 Windows 用户凭据。",
                autocomplete="off",
            )
            api_key = entered_key.strip() or saved_key
        else:
            st.caption("按固定规则检索证据，不调用大模型。")
        strategy = AGENT
        if selected_mode != DEMO:
            strategy = st.radio("怎样使用资料", [AGENT, DIRECT], horizontal=True,
                                help="按需检索允许模型搜索、打开原文并补查。一次读完会把所选产品的资料卡一起交给同一个模型。")
        if not custom:
            with st.expander(f"资料库（{len(sources)} 张证据卡）"):
                for source in sources:
                    st.markdown(f"**{source['id']}** · [{source['title']}]({source['url']})")
                    st.caption(f"{source['product']} · {source['date']} · {source['text']}")

    retrieval, team = "lexical", False
    if strategy == AGENT:
        choices = available()
        default = "rerank" if "rerank" in choices else "lexical"
        retrieval = st.sidebar.selectbox("资料检索方式", choices, index=choices.index(default),
                                         format_func=LABELS.get, key="retrieval_strategy",
                                         help="按产品查找资料。混合检索结合关键词与本地语义向量，重排模型再逐项评估相关性。")
        if retrieval == "rerank":
            st.sidebar.caption("本地模型对最多 8 条候选重排，返回前 3 条。首次加载会稍慢。")
        elif "rerank" not in choices:
            st.sidebar.caption("安装本地检索模型后可开启语义检索与重排。安装步骤见项目说明。")
        if page == "研究对话" and mode != "demo":
            team = st.sidebar.checkbox("多 Agent 并行研究", key="team_research",
                                       help="每款产品独立查证，最多 3 路并发。漏读相关资料时，每款产品最多额外复核一次。")
            if team:
                st.sidebar.caption("独立研究与复核可能增加模型请求和费用。")
    plan = "demo" if mode == "demo" else "direct" if strategy == DIRECT else "team" if team else "agent"
    if page == "研究对话":
        from chat_workspace import render_chat
        from intent_planner import resolve_intent
        from workbench_tools import connector_labels, skill_labels
        from workspace_research import run_workspace_research
        options = dict(mode=mode, model=model, api_key=api_key, base_url=base_url)
        execute = partial(run_workspace_research, **options, direct=strategy == DIRECT, **({"team": True} if team else {}))
        run = partial(measured, execute, channel="chat", model_mode=mode, strategy=plan, retrieval=retrieval)
        resolver = None
        if mode != "demo" and (api_key or local):
            if st.sidebar.checkbox("复杂问题用模型辅助解析", value=True,
                                   help="遇到复杂表述时，先用所选模型提取产品和维度。最多增加一次模型调用，计入本轮用量。"):
                resolver = partial(resolve_intent, **options)
        render_chat(run, skill_labels(), connector_labels(), markdown_export=markdown_report,
                    resolve_intent=resolver)
        return

    urls_by_product = {}
    question_notes = []
    if custom:
        scenario, products, urls_by_product = web_research_inputs()
        dimensions, question_notes = plan_question(scenario, products) if scenario else ([], [])
        if len(dimensions) > 1:
            st.caption("本次比较维度：" + "、".join(dimensions))
        submitted = st.button("开始研究", type="primary")
    else:
        with st.form(f"research_{source_mode}", border=False):
            products = st.multiselect("比较产品（选两款）", names, default=initial, max_selections=2)
            scenario = st.text_area("使用场景", DEFAULT_SCENARIO, max_chars=1000)
            dimensions = st.multiselect("比较维度", available_dimensions, default=DEFAULT_DIMENSIONS)
            extra = st.text_input("添加比较维度（选填）", placeholder="多个维度用逗号分隔，如离线编辑、说话人标签", max_chars=160)
            dimensions = dimensions + split_dimensions(extra)
            submitted = st.form_submit_button("开始研究", type="primary")

    dimensions = list(dict.fromkeys(dimensions))
    urls_in_order = tuple(tuple(urls_by_product.get(product, [])) for product in products)
    selection = (source_mode, tuple(products), urls_in_order, tuple(dimensions), scenario.strip(),
                 mode, strategy, base_url, retrieval)
    if st.session_state.get("latest", {}).get("selection") != selection:
        st.session_state.pop("latest", None)
    if submitted:
        st.session_state.pop("latest", None)
        error = ""
        try:
            validate_products(products)
        except ValueError as exc:
            error = str(exc) if any(products) else "请在问题或产品栏中填写至少两款产品。"
        if custom and len(named_products_in_question(scenario)) > MAX_PRODUCTS:
            error = f"问题中列出的产品超过 {MAX_PRODUCTS} 款，请缩短名单后再研究。"
        if not error and (not dimensions or not scenario.strip()):
            error = "请写下想比较的问题。" if custom else "请填写使用场景和至少一个比较维度。"
        elif len(dimensions) > 8:
            error = "每份报告最多比较 8 个维度。"
        if not error:
            started = perf_counter()
            try:
                if custom:
                    with st.spinner(f"正在查找 {len(products)} 款产品的资料…"):
                        cards, notices = prepare_research_sources(
                            products, urls_by_product, dimensions, sources, scenario=scenario,
                            allow_empty=True,
                        )
                    notices = [*question_notes, *notices]
                else:
                    cards = [source for source in sources if source["product"] in products]
                    notices = []
                needs_model = selected_mode != DEMO and (not custom or requires_research_model(dimensions, cards))
                if needs_model:
                    if local:
                        error = local_model_status() if custom else local_status
                    elif selected_mode == LIVE and not BASE_URL_PATTERN.fullmatch(base_url):
                        error = "请填写百炼北京地域的 HTTPS 兼容接口地址，以 /compatible-mode/v1 结尾。"
                    elif cloud and not api_key:
                        error = f"请在侧栏输入{provider} API Key，或{key_setup}。"
                if not error:
                    with st.spinner("正在查证资料并整理对比报告…"), retrieval_session(retrieval) as stats:
                        research = run_baseline if strategy == DIRECT else run_research
                        report = research(
                            products, dimensions, scenario.strip(), mode=mode,
                            api_key=api_key, base_url=base_url, model=model,
                            **({"sources": cards} if custom else {}),
                        )
                    mode_label = f"{selected_mode} · {model} · {strategy}" if model else DEMO
                    st.session_state["latest"] = {
                        "report": report, "sources": {s["id"]: s for s in cards}, "notices": notices,
                        "source_mode": source_mode, "selection": selection,
                        "products": products, "dimensions": dimensions, "scenario": scenario.strip(),
                        "model": model if needs_model else None,
                        "mode_label": mode_label if needs_model or selected_mode == DEMO else "未调用模型",
                        "created": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %z"),
                        "elapsed_seconds": perf_counter() - started,
                    }
                    finish(st.session_state["latest"], stats, "form", plan)
            except (RuntimeError, ValueError, OSError) as exc:
                log_failure(mode, started, "form", plan)
                error = str(exc)
                if api_key:
                    error = error.replace(api_key, "[已隐藏]")
                error = "本次研究未完成。" + error
        st.session_state["research_error"] = (selection, error)
        if cloud and entered_key:
            st.session_state["key_widget_version"] = version + 1
            st.rerun()
    previous_error = st.session_state.get("research_error")
    if isinstance(previous_error, tuple) and previous_error[0] == selection and previous_error[1]:
        st.error(previous_error[1])
    latest = st.session_state.get("latest", {})
    if latest.get("selection") == selection:
        show_report(latest)
        if latest.get("run_id"):
            from analytics_ui import render_feedback
            render_feedback(latest, "form_" + latest["run_id"])


if __name__ == "__main__":
    main()
