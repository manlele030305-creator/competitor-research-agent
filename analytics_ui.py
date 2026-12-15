"""Streamlit views for live usage, offline retrieval evaluation and local review."""
from collections import defaultdict
import json
from pathlib import Path
import sqlite3

import streamlit as st

import analytics_store as store


HOLDOUT = Path(__file__).resolve().parent / "evaluation_runs" / "holdout_v1.json"
PUBLISHED = Path(__file__).resolve().parent / "data" / "holdout_results_v1.json"
MODEL_LABELS = {"lexical": "关键词", "hybrid": "混合检索", "rerank": "混合检索后重排"}


def render_feedback(snapshot, key_prefix):
    """Collect one editable rating per run. Store a row number, never its claim or quote."""
    run_id = snapshot.get("run_id")
    if not run_id:
        return
    key = f"{key_prefix}_{run_id}_"
    try:
        saved = store.get_feedback(run_id)
        if not saved:
            return
        with st.expander("评价本轮结果"):
            options = (store.POSITIVE, *store.ISSUES)
            current = saved.get("feedback")
            if current:
                st.caption(f"已记录「{current}」。更改后再次提交可覆盖。")
            rating = st.selectbox("这份报告对你有帮助吗？", options, key=key + "rating",
                                  index=options.index(current) if current in options else 0)
            chosen, consent = 0, False
            if rating != store.POSITIVE:
                labels = ["整份报告"] + [f"{i}. {r['product']}，{r['dimension']}"
                                      for i, r in enumerate(snapshot["report"]["rows"], 1)]
                target = st.selectbox("需要改进的部分", labels, key=key + "scope", index=saved["position"])
                chosen = labels.index(target)
                consent = st.checkbox("同意在本机案例库保留下方问题", key=key + "consent")
                if consent:
                    st.caption("请先检查是否仍包含个人信息或商业机密。最多保留 600 字。")
                    st.text(store.redact_question(snapshot.get("scenario")))
            st.caption("默认只保存反馈类型和对应项序号。未勾选时再次提交会移除之前留存的问题。")
            if st.button("提交反馈", key=key + "submit"):
                store.save_feedback(run_id, rating, position=chosen, consent=consent, question=snapshot.get("scenario"))
                st.success("反馈已记录。" if rating == store.POSITIVE else "已加入看板的案例复核列表。")
    except (OSError, sqlite3.Error, ValueError):
        st.warning("暂时无法保存或读取反馈，报告内容不受影响。")


def _price_editor():
    from research_agent import MODELS
    with st.expander("设置模型单价"):
        tariffs = store.prices()
        model = st.selectbox("计价模型", [MODELS[k] for k in ("hunyuan", "live", "local")], key="cost_model")
        st.caption("填写实际使用地区和套餐的单价。保存后按当前设置重算历史记录，不计算赠送额度、缓存和阶梯优惠。")
        initial = tariffs.get(model, (None, None))
        if model not in tariffs:
            st.caption("尚未保存单价。")
        with st.form("pricing_" + model):
            a, b = st.columns(2)
            incoming = a.number_input("输入单价（元/百万 token）", min_value=0., max_value=1e8,
                                      value=initial[0], format="%.6f", key="cost_in_" + model)
            outgoing = b.number_input("输出单价（元/百万 token）", min_value=0., max_value=1e8,
                                      value=initial[1], format="%.6f", key="cost_out_" + model)
            save = st.form_submit_button("保存单价")
        if save:
            if incoming is None or outgoing is None:
                st.warning("请填写两项单价，免费项可填 0。")
            else:
                store.set_price(model, incoming, outgoing)
                st.success("已保存本机单价。")
        if (model in tariffs or model in store.prices()) and st.button("取消该模型的估价", key="cost_clear"):
            store.clear_price(model)
            st.rerun()


def _duration(value):
    return "—" if value is None else f"{value:.2f} 秒"


def _money(value):
    if value is None:
        return "未估算"
    return "< ¥0.0001" if 0 < value < .0001 else f"¥{value:,.4f}"


def _usage(rows):
    if not rows:
        st.info("当前范围内暂无研究记录。完成一次研究后即可查看耗时和模型用量。")
        return
    stats = store.summary(rows)
    a, b, c, d = st.columns(4)
    a.metric("研究次数", stats["count"])
    b.metric("平均耗时", _duration(stats["mean_seconds"]))
    c.metric("P95 耗时", _duration(stats["p95_seconds"]))
    d.metric("已估算部分", _money(stats["estimate"]))
    st.caption(f"中断 {stats['failures']} 次。耗时统计覆盖 {stats['measured']} 次已计时的完成任务。"
               f"有调用记录的 {stats['model_runs']} 轮中，{stats['priced']} 轮具备完整用量且已设置单价。估算金额仅供参考。")
    a, b, c, d = st.columns(4)
    a.metric("已报告输入 token", f"{stats['input_tokens']:,}")
    b.metric("已报告输出 token", f"{stats['output_tokens']:,}")
    c.metric("有依据的比较项", f"{stats['supported']} / {stats['items']}")
    d.metric("有帮助的反馈", f"{stats['positive']} / {stats['feedback']}")
    st.caption(f"记录到 {stats['calls']} 次模型请求，{stats['incomplete']} 轮用量不完整。有依据只表示有引文，不能代替答案准确率。")
    by_day = defaultdict(list)
    by_mode = defaultdict(list)
    for r in rows:
        by_day[r["created"][:10]].append(r)
        by_mode[(r["model"], r["strategy"])].append(r)
    import pandas as pd
    st.subheader("每天的模型用量")
    daily = [{"日期": day, "输入": sum(r["input_tokens"] or 0 for r in group),
              "输出": sum(r["output_tokens"] or 0 for r in group)} for day, group in sorted(by_day.items())]
    st.bar_chart(pd.DataFrame(daily).set_index("日期"), height=210)
    st.subheader("按模型和研究方式查看")
    table = []
    for (model, mode), group in by_mode.items():
        s = store.summary(group)
        table.append({"模型": model, "研究方式": mode, "次数": s["count"], "中断": s["failures"],
                      "平均耗时": _duration(s["mean_seconds"]), "输入": s["input_tokens"], "输出": s["output_tokens"],
                      "估算轮数": s["priced"], "估算金额": _money(s["estimate"])})
    st.dataframe(table, hide_index=True, use_container_width=True)
    st.caption("不同任务的难度和资料量可能不同，历史平均耗时不宜直接当作提速实验。")
    export = [{k: v for k, v in r.items() if k != "question"} for r in rows]
    st.download_button("导出脱敏运行记录", json.dumps(export, ensure_ascii=False, indent=2),
                       file_name="research-runs.json", mime="application/json")


def _review(rows):
    cases = [r for r in rows if store.case_reason(r)]
    st.caption("自动收录执行中断、缺少依据的报告和负面反馈。待核实可能是正确处理，复核前不计为回答错误。")
    if not cases:
        st.info("当前范围内没有待复核或已处理的案例。")
        return
    selected = st.selectbox("复核进度", ["全部", *store.RESOLUTIONS], key="review_filter")
    cases = [r for r in cases if selected == "全部" or r["review"] == selected]
    if not cases:
        st.info("没有符合该状态的记录。")
        return
    st.caption(f"共 {len(cases)} 条，状态变更用于人工复核，不会自动训练模型。")
    def label(idx):
        r = cases[idx]
        return f"{r['created'].replace('T', ' ')}　{r['model']}　{store.case_reason(r)}　{r['id'][:6]}"
    idx = st.selectbox("选择案例", range(len(cases)), format_func=label, key="review_id")
    case = cases[idx]
    st.write(f"复核状态为「{case['review']}」，研究入口为{case['channel']}，"
             f"共 {case['items']} 项，{case['supported']} 项有依据。")
    if case["position"]:
        st.write(f"用户反馈指向第 {case['position']} 项。")
    if case["question"]:
        st.text(case["question"])
    else:
        st.caption("本轮没有保留提问。")
    with st.form("resolve_" + case["id"]):
        resolution = st.selectbox("更新复核状态", store.RESOLUTIONS, index=store.RESOLUTIONS.index(case["review"]),
                                  key="resolution_" + case["id"])
        remove = case["question"] and st.checkbox("移除已保存的提问")
        if st.form_submit_button("保存复核结果"):
            store.review_case(case["id"], resolution, remove_question=bool(remove))
            st.rerun()
    include = any(r["question"] for r in cases) and st.checkbox("导出时附上已获同意留存的提问")
    export = [{k: v for k, v in r.items() if k != "question" or include} for r in cases]
    st.download_button("导出筛选后的案例", json.dumps(export, ensure_ascii=False, indent=2),
                       file_name="review-cases.json", mime="application/json")


def _offline():
    st.caption("模拟问题使用冻结的公开资料，单独评测检索。检索耗时不含模型加载，可能复用进程内缓存。")
    result_file = HOLDOUT if HOLDOUT.is_file() else PUBLISHED
    if not result_file.is_file():
        st.info("暂无结果。运行 evaluate_holdout.py 生成独立评测记录后再查看。")
        return
    try:
        data = json.loads(result_file.read_text(encoding="utf-8"))
        if result_file == PUBLISHED:
            st.caption("当前显示随项目发布的离线评测结果。本地重新评测后会优先显示本机结果。")
        strategies = data["strategies"]
        groups = list(next(iter(strategies.values()))["by_industry"])
        group = st.selectbox("评测范围", ["全部行业", "候选池超过 3 张", *groups], key="eval_range")
        table, bars = [], []
        for name, result in strategies.items():
            if group == "全部行业":
                m = result["overall"]
            elif group == "候选池超过 3 张":
                m = result["pool_gt3"]
            else:
                m = result["by_industry"][group]
            label = MODEL_LABELS.get(name, name)
            table.append({"方案": label, "首条命中": f"{m['hit1']}/{m['answerable']}",
                          "命中证据": f"{m['recalled']}/{m['targets']}",
                          "Recall@3": f"{m['recall_at_3']:.1%}", "MRR@3": round(m["mrr_at_3"], 3),
                          "平均毫秒": round(m["mean_ms"], 2), "P95 毫秒": round(m["p95_ms"], 2),
                          "缺证题仍有候选": f"{m['missing_with_candidates']}/{m['insufficient']}"})
            bars.append({"方案": label, "Recall@3": m["recall_at_3"], "Hit@1": m["hit_at_1"], "MRR@3": m["mrr_at_3"]})
        st.write(f"完整题集共 {data['total']} 题，其中 {data['answerable']} 题可答，"
                 f"{data['insufficient']} 题缺证。记录生成于 {data['created_at']}。")
        import pandas as pd
        st.bar_chart(pd.DataFrame(bars).set_index("方案"), y=["Recall@3", "Hit@1", "MRR@3"], stack=False, height=260)
        st.dataframe(table, hide_index=True, use_container_width=True)
        st.caption("Recall@3 统计前三条候选覆盖的参考证据比例。Hit@1 衡量首条命中率。"
                   "MRR@3 为前三条中首份相关证据排名倒数的平均值。三项均不含缺证题。缺证题检出候选并不意味着模型给出了错误答案。")
        st.download_button("下载独立评测明细", json.dumps(data, ensure_ascii=False, indent=2),
                           file_name="holdout_v1.json", mime="application/json")
    except (OSError, ValueError, TypeError, KeyError, StopIteration):
        st.warning("当前评测文件不完整，请重新运行离线评测。")


def render_dashboard():
    st.title("评测与成本")
    st.caption("统计库和反馈只保存在本机，默认不保存研究问题、报告正文和引文。")
    usage, review, offline = st.tabs(["运行与费用", "案例复核", "独立评测"])
    try:
        with usage:
            _price_editor()
            a, b = st.columns(2)
            periods = {"近 7 天": 7, "近 30 天": 30, "全部时间": None}
            period = a.selectbox("运行范围", list(periods), index=1, key="usage_period")
            source = b.selectbox("研究入口", ["全部", *store.CHANNELS.values()], key="usage_channel")
            rows = [r for r in store.runs(periods[period]) if source == "全部" or r["channel"] == source]
            _usage(rows)
        with review:
            st.caption(f"沿用运行范围和入口筛选，当前为{period}，{source}。")
            _review(rows)
    except (sqlite3.Error, OSError):
        st.warning("无法访问本机统计库。研究功能和离线评测仍可使用。")
    with offline:
        _offline()

