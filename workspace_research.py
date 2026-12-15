"""Shared execution path for interactive research and scheduled questions."""

from datetime import datetime
from time import perf_counter

from cloud_settings import get_api_key, get_base_url
from knowledge_base import knowledge_cards
from research_agent import MODELS, requires_research_model, run_baseline, run_research
from research_intake import prepare_research_sources
from research_question import plan_question
from research_scope import validate_products
from research_tools import load_sources
from workbench_tools import connector_sources, skill_guidance, skill_labels


def run_workspace_research(products, question, skill_ids=(), connector_ids=(), on_progress=None, *,
                           mode="hunyuan", model=None, api_key="", base_url="", direct=False,
                           agent_instructions="", intent=None, team=False):
    started = perf_counter()
    stages = []

    def progress(message):
        stages.append(message)
        if on_progress:
            on_progress(message)

    products = validate_products(products)
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        raise ValueError("请输入 1 至 2000 字的研究问题。")
    if mode not in {*MODELS, "demo"}:
        raise ValueError("请选择可用的研究模式。")
    intent = intent or {}
    if intent.get("method"):
        progress(intent["method"])
    if intent.get("products") == products and intent.get("question") == question and intent.get("dimensions"):
        dimensions = intent["dimensions"]
        notices = list(intent.get("notices", []))
    else:
        dimensions, notices = plan_question(question, products)
    if not 1 <= len(dimensions) <= 8:
        raise ValueError("一次最多核对 8 个比较维度。")
    progress("核对问题涉及的产品与指标：" + "、".join(dimensions))
    guidance = skill_guidance(skill_ids) if skill_ids else ""
    if guidance:
        names = skill_labels()
        progress("采用研究技能：" + "、".join(names[key] for key in skill_ids if key in names))
    if agent_instructions:
        guidance = "\n\n".join(filter(None, (guidance, "本任务的研究职责与方法：" + agent_instructions)))
        progress("已载入专用研究助手的职责与方法。")
    seeds = [s for s in load_sources() if s["product"] in products]
    for product in products:
        seeds.extend(knowledge_cards(product, dimensions, question))
    progress(f"已读取本地资料，取得 {len(seeds)} 张候选证据卡。")
    if connector_ids:
        progress("正在调用所选 MCP 连接器。")
        extra, messages = connector_sources(connector_ids, products, question)
        seeds.extend(extra)
        notices.extend(messages)
        for message in messages:
            progress(message)
    seeds = list({s["id"]: s for s in seeds}.values())
    progress("正在核对现有证据并查找缺少的公开资料。")
    cards, source_notes = prepare_research_sources(
        products, {}, dimensions, seeds, scenario=question, allow_empty=True,
    )
    notices.extend(source_notes)
    progress(f"取证结束，本轮取得 {len(cards)} 张资料卡。")
    use_model = mode != "demo" and requires_research_model(dimensions, cards)
    if use_model:
        if mode in ("live", "hunyuan") and not api_key:
            api_key = get_api_key("hunyuan" if mode == "hunyuan" else "dashscope")
            if not api_key:
                raise ValueError("本次需要模型核对原文，请在侧栏选择模型并配置密钥，或选择规则演示。")
        if mode == "live" and not base_url:
            base_url = get_base_url()
    model = model or MODELS.get(mode)
    analyze = run_baseline if direct and mode != "demo" else run_research
    if team and not direct and mode != "demo":
        from agent_team import run_team
        analyze = run_team
    result = analyze(products, dimensions, question, mode=mode, model=model, sources=cards,
                     api_key=api_key, base_url=base_url, guidance=guidance, on_progress=progress)
    model_used = model if result["usage"].get("requests") else None
    planning_usage = intent.get("usage", {})
    if planning_usage.get("requests"):
        model_used = model_used or intent.get("model") or model
        for key, value in planning_usage.items():
            result["usage"][key] = result["usage"].get(key, 0) + value
    count = sum(row["status"] == "有依据" for row in result["rows"])
    progress(f"已核对 {len(result['rows'])} 项结论，{count} 项附原文依据。")
    return {
        "report": result, "products": products, "dimensions": dimensions, "scenario": question,
        "sources": {s["id"]: s for s in cards}, "notices": notices, "source_mode": "按产品名称查找",
        "model": model_used, "mode_label": model_used or "规则与原文核对",
        "elapsed_seconds": perf_counter() - started + intent.get("elapsed_seconds", 0),
        "planning_usage": planning_usage, "stages": stages,
        "created": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %z"),
    }
