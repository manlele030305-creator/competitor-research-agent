"""Bounded, opt-in per-product agents with a single evidence-gap handoff."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from queue import SimpleQueue
from time import perf_counter

from research_agent import (
    MODELS, _direct_market_report, _inputs, _json, _parse_report, _pending,
    _run_model, _supplied_pending, _usage, requires_research_model,
)
from research_tools import search_sources

MAX_WORKERS = 3
MAX_REVIEW_CARDS = 8
MAX_REVIEW_CHARS = 16000
RESEARCH_ROLE = "你是单品研究员。只核查分配给你的产品，不评价其他产品或选择赢家。"
REVIEW_ROLE = (
    "你是独立复核员。仅复核研究员未能证实的条件。先核对先前已读的材料与新增材料是否冲突，"
    "只引用新增资料中直接回答该条件的连续原文。若不适用或存在冲突，保留待核实。"
)


def _review_material(product, gaps, cards, opened):
    """Schedule a second opinion only on previously unread, relevant evidence."""
    if not gaps or len(opened) >= min(len(cards), MAX_REVIEW_CARDS):
        return [], {}
    excerpts = {"".join(card["text"].split()) for card in opened.values()}
    unseen = [s for s in cards if "".join(s["text"].split()) not in excerpts]
    if not unseen:
        return [], {}
    # Include the earlier reads too, so the reviewer can see counterevidence.
    material = dict(opened)
    eligible = {}
    for dimension in gaps:
        hits = {h["id"] for h in search_sources(cards, product, dimension)}
        for card in unseen:
            if card["id"] in hits:
                material[card["id"]] = card
                eligible.setdefault(dimension, set()).add(card["id"])
    if (not eligible or len(material) > MAX_REVIEW_CARDS
            or len(_json(list(material.values()))) > MAX_REVIEW_CHARS):
        return [], {}
    return list(material.values()), eligible


def _product_task(product, dimensions, scenario, cards, emit, options):
    start = perf_counter()
    usage, opened = _usage(), {}
    task = dict(product=product, reviewed=False, recovered=0, failed=False, usage=usage)

    def finish(rows, status):
        task.update(status=status, opened_ids=list(opened), elapsed_seconds=perf_counter() - start)
        emit(f"{status}，{sum(r['status'] == '有依据' for r in rows)}/{len(rows)} 项有依据。")
        return rows, task

    def consult(fields, evidence, instructions, *, review=False):
        def report_event(event):
            emit(("复核员" if review else "研究员") + " · " + event.removeprefix(product + " · "))

        return _run_model(
            [product], fields, scenario, evidence, baseline=review, supplied=True,
            guidance=instructions + "\n" + options["guidance"], on_progress=report_event,
            mode=options["mode"], model=options["model"], api_key=options["api_key"],
            base_url=options["base_url"], usage=usage, opened=opened,
        )["rows"]

    try:
        if not requires_research_model(dimensions, cards):
            direct = _direct_market_report([product], dimensions, scenario, cards)
            opened.update((s["id"], s) for s in cards)
            report = direct or _supplied_pending([product], dimensions, cards, scenario)
            return finish(report["rows"], "原文核对" if cards else "缺少材料")
        rows = consult(dimensions, cards, RESEARCH_ROLE)
    except Exception:
        # Each worker is an isolation boundary. Avoid exposing raw API errors
        # or retrying a potentially billable operation after a lost response.
        task["failed"] = True
        return finish([_pending(product, d, "该产品研究失败，未自动重试。") for d in dimensions], "研究失败")

    gaps = [r["dimension"] for r in rows if r["status"] == "待核实"]
    if gaps:
        try:
            evidence, eligible = _review_material(product, gaps, cards, opened)
            if eligible:
                task["reviewed"] = True
                task["reviewed_dimensions"] = list(eligible)
                emit("研究员移交复核员，补查" + "、".join(eligible) + "。")
                role = REVIEW_ROLE + " 已读资料编号：" + _json(list(opened))
                reviews = consult(list(eligible), evidence, role, review=True)
                replacements = {
                    r["dimension"]: r for r in reviews
                    if r["status"] == "有依据" and r["source_id"] in eligible[r["dimension"]]
                }
                rows = [replacements.get(r["dimension"], r) for r in rows]
        except Exception:
            task["failed"] = True
            return finish(rows, "复核失败，保留初查结果")
    return finish(rows, "核查完成")


def run_team(products, dimensions, scenario, *, mode, sources, api_key="", base_url="",
             model=None, guidance="", on_progress=None):
    """Coordinate independent conversations, then validate across the entire selection."""
    products, dimensions, scenario, sources = _inputs(products, dimensions, scenario, sources)
    if mode not in MODELS or len(dimensions) > 8:
        raise ValueError("并行研究需要模型，最多可同时核查八项条件。")
    options = dict(mode=mode, model=model or MODELS[mode], guidance=guidance,
                   api_key=api_key, base_url=base_url)
    events, trace, results = SimpleQueue(), [], {}
    workers = min(MAX_WORKERS, len(products))

    def progress(message):
        trace.append(message)
        if on_progress:
            on_progress(message)

    progress(f"主协调员按产品分配 {len(products)} 项任务，最多 {workers} 项并行。")
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="research") as pool:
        for name in products:
            pool_cards = [s for s in sources if s["product"] == name]
            # The caller owns all UI updates. Each worker inherits a separate
            # copy of the selected retrieval strategy and its own model context.
            future = pool.submit(
                copy_context().run, _product_task, name, dimensions, scenario, pool_cards,
                lambda event, p=name: events.put((p, event)), options,
            )
            future.add_done_callback(lambda done, p=name: events.put((p, done)))
        while len(results) < len(products):
            product, event = events.get()
            if isinstance(event, str):
                progress(f"{product} · {event}")
            else:
                results[product] = event.result()

    progress("主协调员核对产品、引用归属、比较口径及未决条件。")
    tasks = [results[p][1] for p in products]
    usage = _usage()
    for task in tasks:
        for key, n in task["usage"].items():
            usage[key] = usage.get(key, 0) + n
    rows = [r for p in products for r in results[p][0]]
    read_ids = {sid for task in tasks for sid in task["opened_ids"]}
    # Recheck with the full product list. A per-product conversation alone
    # cannot detect when a market quote also names another chosen product.
    report = _parse_report(
        _json({"rows": rows}), products, dimensions,
        {s["id"]: s for s in sources if s["id"] in read_ids}, trace, usage,
        supplied_products={s["product"] for s in sources}, scenario=scenario,
    )
    for original, checked in zip(rows, report["rows"]):
        if original["status"] == checked["status"] == "待核实":
            checked["claim"] = original["claim"]
        if original["status"] == "有依据" and checked["status"] == "待核实":
            progress(f"{checked['product']} · {checked['dimension']} 未通过合并核对，已保留为待核实。")
        task = results[checked["product"]][1]
        if checked["status"] == "有依据" and checked["dimension"] in task.get("reviewed_dimensions", []):
            task["recovered"] += 1
    report["team"] = dict(workers=workers, reviewed=sum(t["reviewed"] for t in tasks),
                          failed=sum(t["failed"] for t in tasks), tasks=tasks)
    return report
