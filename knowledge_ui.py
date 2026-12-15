"""Streamlit views for the local evidence library and weekly subscriptions."""

from datetime import time
import json
import subprocess

import streamlit as st

from knowledge_base import PLATFORMS, all_cards, history
from weekly_subscription import (MODES, WEEKDAYS, WEEKLY, install_scheduler, list_runs, list_tasks,
                                 run_task, save_task, scheduler_status)


def render_knowledge_page():
    st.title("视频平台知识库")
    st.caption("覆盖四款国内视频平台。指标按统计期比较，版本记录取自中国区 App Store。")
    cards = all_cards()
    left, right = st.columns(2)
    product = left.selectbox("产品", ["全部产品", *PLATFORMS, "行业通用"])
    category = right.selectbox("资料类型", ["全部类型", *sorted({r["category"] for r in cards})])
    query = st.text_input("搜索原文或标题", placeholder="例如：月活、会员或算法推荐").strip().casefold()
    shown = [r for r in cards if (product == "全部产品" or r["product"] == product)
             and (category == "全部类型" or r["category"] == category)
             and query in (r["title"] + r["text"] + r["period"] + r.get("release_kind", "")
                           + "".join(r["tags"] + r["verified_terms"])).casefold()]
    st.caption(f"共 {len(shown)} 条资料")
    for r in shown:
        prefix = r.get("release_kind") or r["product"]
        with st.expander(f"{prefix} · {r['title']}"):
            st.caption(f"{r['category']}　｜　适用期间 / 版本：{r['period']}　｜　本地版本 {r['revision']}")
            st.text(r["text"])
            if r["verified_terms"]:
                st.caption("从本版原文提取的检索词：" + "、".join(r["verified_terms"]))
            st.markdown(f"[查看来源原文]({r['url']})")
            st.caption(f"摘录入库 {r['observed'][:10]}" + (f"　｜　最近核验 {r['last_check'][:10]}（UTC）" if r["last_check"] else ""))
            if r["check_ok"] == 0:
                st.warning(r["check_detail"])
            if r["revision"] > 1:
                st.markdown("**历史版本**")
                for version, stamp, old in history(r["id"])[1:]:
                    st.caption(f"v{version} · {old['period']} · 入库 {stamp[:10]}")
                    st.text(old["text"])
    if not shown:
        st.info("没有匹配的资料，可调整筛选条件。")


def _edit(job=None):
    task_id = job["id"] if job else None
    knowledge = task_id == WEEKLY
    with st.form("subscription_form_" + (task_id or "new")):
        instructions = ""
        if knowledge:
            st.caption("核对客户端版本、协议条款、行业规定和爱奇艺季度公告。读取成功后按原文差异保存版本。")
            enrich = st.checkbox("用混元为新资料补充检索词", value=job["mode"] == "hunyuan",
                                 help="每次周更最多调用一次，仅提交待索引的公开摘录。校验通过的词写入检索索引，使用已配置账号的模型额度。")
            name, products, prompt, mode, model = job["name"], [], "", "hunyuan" if enrich else "demo", ""
        else:
            name = st.text_input("任务名称", value=job["name"] if job else "", max_chars=100,
                                 placeholder="例如：长视频平台会员权益周报")
            product_text = st.text_area("比较产品（每行一个）", value="\n".join(json.loads(job["products"])) if job else "腾讯视频\n爱奇艺",
                                        height=82)
            products = product_text.splitlines()
            prompt = st.text_area("每次运行的研究问题", value=job["prompt"] if job else "", max_chars=1000,
                                  placeholder="例如：比较两家平台最近一次 iOS 版本更新，逐项给出处。")
            instructions = st.text_area("助手职责与提示词（选填）", value=job["instructions"] if job else "", max_chars=1600,
                                        placeholder="从产品经理角度核对功能变化，保留发布日期、客户端和原文证据。",
                                        help="模型分析资料时使用这段方法说明。研究问题决定本轮检索哪些资料。")
            mode = st.selectbox("执行方式", list(MODES), format_func=MODES.get,
                                index=list(MODES).index(job["mode"]) if job else 0)
            model = st.text_input("模型名称（选填）", value=job["model"] if job else "",
                                  help="留空使用所选模式的默认模型。云端模式使用当前用户已配置的凭据并可能产生费用。", max_chars=160)
        cols = st.columns(2)
        day = cols[0].selectbox("每周执行日", list(range(7)), format_func=WEEKDAYS.__getitem__,
                                index=job["weekday"] if job else 0)
        clock = cols[1].time_input("本地时间", time.fromisoformat(job["clock"] if job else "09:00"), step=60)
        enabled = st.checkbox("启用订阅", value=bool(job["enabled"]) if job else True)
        if st.form_submit_button("保存设置" if job else "创建订阅"):
            try:
                save_task(name, products, prompt, mode, model, day, clock.strftime("%H:%M"),
                          enabled=enabled, task_id=task_id, instructions=instructions)
            except ValueError as exc:
                st.error(str(exc))
            else:
                st.session_state["subscription_notice"] = "订阅设置已保存。" if job else "研究订阅已创建。"
                st.rerun()


def _show_run(run):
    st.caption(f"{run['started'].replace('T', ' ')}　｜　{run['status']}")
    if not run["body"]:
        return
    body = json.loads(run["body"])
    if "report" not in body:
        if "原因" not in body:
            checks = {k: v for k, v in body.items() if k != "retrieval-index"}
            changed = [k for k, v in checks.items() if v in ("更新", "新增")]
            failed = [k for k, v in checks.items() if v.startswith("失败")]
            st.write(f"检查 {len(checks)} 个来源，新增或更新 {len(changed)} 个，核验失败 {len(failed)} 个。")
            if changed:
                st.write("有变化的来源：" + "、".join(_source_name(k) for k in changed))
            if failed:
                st.warning("本轮未能重新核验：" + "、".join(_source_name(k) for k in failed))
        for key, value in body.items():
            st.text(f"{_source_name(key)}　{value}")
        return
    report = body["report"]
    st.write(report.get("question_answer") or report.get("summary", ""))
    for item in report.get("rows", []):
        st.text(f"{item['product']} · {item['dimension']} · {item['status']}\n{item['claim']}")
        src = body.get("sources", {}).get(item.get("source_id"))
        if src:
            st.caption(item.get("quote", ""))
            st.markdown(f"[{src['id']} · 查看原文]({src['url']})")
    st.download_button("下载完整记录", run["body"], file_name=f"订阅报告-{run['started'][:10]}.json",
                       mime="application/json", key="download_"+run["id"])


def _source_name(label):
    from knowledge_base import APPS
    if label.startswith("K-IOS-"):
        return APPS.get(int(label.split("-")[-1]), label) + " · iOS 更新"
    return {"retrieval-index": "知识库检索索引", "K-CAC-ALGORITHM":"算法推荐规定", "K-TENCENT-FEATURES":"腾讯视频 · 服务协议",
            "K-IQIYI-ACCOUNT":"爱奇艺 · 账号权益", "K-YOUKU-DEVICE":"优酷视频 · 设备限制",
            "K-MANGO-VIP":"芒果TV · 会员权益", "IQIYI-IR":"爱奇艺 · 季度公告",
            "IQIYI-SEC":"爱奇艺 · SEC 年度合并收入"}.get(label,label)


def render_subscription_page():
    st.title("定时研究助手与订阅")
    st.caption("每周更新知识库，也可以为自己的比较问题选择模型并保存研究报告。")
    if msg := st.session_state.pop("subscription_notice", ""):
        st.success(msg)
    try:
        installed = scheduler_status()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        installed = False
    if installed:
        st.caption("Windows 后台任务已注册。当前用户登录、电脑开机时，每五分钟检查一次；错过的任务会在恢复后补跑。")
    else:
        st.info("应用运行期间每分钟检查到期任务。关闭应用后可使用 Windows 后台调度，或单独运行 python weekly_subscription.py --worker。")
        if st.button("注册 Windows 后台调度"):
            try:
                install_scheduler()
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                st.error(str(exc))
            else:
                st.rerun()
    with st.expander("创建研究订阅"):
        _edit()
    for job in list_tasks():
        with st.expander(job["name"], expanded=job["id"] == WEEKLY):
            if job["id"] == WEEKLY:
                st.caption("混元索引 · 有新原文时每轮最多调用一次" if job["mode"] == "hunyuan" else "本地原文标签 · 模型调用已关闭")
            st.caption(f"{WEEKDAYS[job['weekday']]} {job['clock']}　｜　" +
                       (f"下次 {job['due'].replace('T',' ')}" if job["enabled"] else "已暂停"))
            if st.button("立即运行", key="run_"+job["id"]):
                with st.spinner("正在执行并保存本次记录…"):
                    outcome = run_task(job["id"], force=True)
                st.info(outcome or "该任务正在执行。")
            if st.checkbox("编辑任务", key="edit_"+job["id"]):
                _edit(job)
            runs = list_runs(job["id"])
            if runs:
                run = st.selectbox("运行记录", runs, format_func=lambda r: f"{r['started']} · {r['status']}",
                                   key="history_"+job["id"])
                _show_run(run)
