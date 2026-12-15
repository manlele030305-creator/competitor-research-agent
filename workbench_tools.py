"""Research-workbench Skill and MCP selections, and the Streamlit tool center."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from catalog_mcp import CONNECTORS, PROTOCOL
from research_tools import validate_sources
from skillhub_client import install_skillhub, installed_skills, preview_skillhub, search_skillhub


BUILTINS = {
    "video_audience": (
        "视频平台 · 用户规模",
        "比较 DAU、MAU 和付费会员数时，先确认用户问的是哪一种指标。按平台、指标、观测月份、"
        "地区、统计机构记录证据。同口径同周期才计算差距，单位统一至万人或亿人。"
        "用财报或有统计方法的行业报告支持数值。单月 MAU 无法推出付费人数或增长趋势。",
    ),
    "video_membership": (
        "视频平台 · 会员权益",
        "逐平台记录会员等级、支持终端、登录设备上限和同时播放上限。核对网页或手机开通的权益能否用于电视。"
        "比较价格时标明首月、续费、单次购买或活动价，记录来源日期。涉及旧会员时核对历史订购条件。"
        "对照用户的观看场景，指出哪个权益决定选择，并附条款原文。",
    ),
    "retail_service": (
        "电商平台 · 交易与售后",
        "对齐 SKU、地区、店铺类型与活动日期后比较公开售价。核实券后价门槛、配送费和退货条件。"
        "区分自营与第三方，写明品类例外、运费承担方、起算日与期限。缺少同款商品记录时保留待核实。",
    ),
}


def skill_labels():
    labels = {key: value[0] for key, value in BUILTINS.items()}
    for key, (record, _) in installed_skills().items():
        labels[key] = f"{record['name']} · {record['owner']} · v{record['version']}"
    return labels


def connector_labels():
    return {key: value[0] for key, value in CONNECTORS.items()}


def skill_guidance(ids):
    chosen = list(dict.fromkeys(ids or []))
    available = dict(BUILTINS)
    if any(key.startswith("hub:") for key in chosen):
        for key, (record, body) in installed_skills().items():
            available[key] = (f"{record['name']}（SkillHub · {record['owner']} · {record['version']}）", body)
    return "\n\n".join(f"【{available[key][0]}】\n{available[key][1]}" for key in chosen if key in available)


def _call_mcp(tool, products, question):
    server = Path(__file__).with_name("catalog_mcp.py").resolve()
    with subprocess.Popen([sys.executable, "-B", str(server)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        with ThreadPoolExecutor(max_workers=1) as reader:
            def send(method, params=None, request_id=None):
                message = {"jsonrpc": "2.0", "method": method}
                if params is not None:
                    message["params"] = params
                if request_id is not None:
                    message["id"] = request_id
                proc.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
                proc.stdin.flush()
                if request_id is None:
                    return
                line = reader.submit(proc.stdout.readline).result(timeout=8)
                if not line:
                    raise ValueError("MCP 服务提前结束。")
                reply = json.loads(line)
                if reply.get("jsonrpc") != "2.0" or reply.get("id") != request_id or "result" not in reply:
                    raise ValueError("MCP 服务未接受这次查询。")
                return reply["result"]

            try:
                session = send("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                               "clientInfo": {"name": "research-workbench", "version": "1.0"}}, 1)
                if session.get("protocolVersion") != PROTOCOL or "tools" not in session.get("capabilities", {}):
                    raise ValueError("MCP 服务的协议版本或工具能力不匹配。")
                send("notifications/initialized")
                catalog = send("tools/list", request_id=2)
                if tool not in {entry["name"] for entry in catalog["tools"]}:
                    raise ValueError("MCP 服务未提供所选工具。")
                result = send("tools/call", {"name": tool, "arguments": {
                    "products": list(products), "question": question}}, 3)
                if result.get("isError"):
                    raise ValueError("MCP 工具查询失败。")
                return validate_sources(json.loads(result["content"][0]["text"]), products=products)
            finally:
                # Release a blocked pipe read on timeout before joining its thread.
                proc.stdin.close()
                if proc.poll() is None:
                    proc.kill()
                proc.wait()


def connector_sources(ids, products, question):
    cards, notices = [], []
    for key in dict.fromkeys(ids or []):
        if key not in CONNECTORS:
            notices.append(f"MCP 工具 {key} 不可用。")
            continue
        name = CONNECTORS[key][0]
        try:
            matches = _call_mcp(key, products, question)
        except (ValueError, KeyError, OSError, IndexError, TypeError) as error:
            notices.append(f"MCP「{name}」调用失败（{str(error) or '读取超时'}）。")
            continue
        cards.extend(matches)
        notices.append(f"MCP 已调用「{name}」，从本地官方资料摘录中检索到 {len(matches)} 条。")
    return cards, notices


def render_tool_center():
    import streamlit as st

    st.caption("在研究对话中选择本次使用的技能和 MCP 工具。")
    skills, connectors = st.tabs(["分析技能", "MCP 工具"])
    with skills:
        st.subheader("已安装技能")
        for name, body in BUILTINS.values():
            with st.expander(name):
                st.write(body)
        for record, body in installed_skills().values():
            with st.expander(f"{record['name']} · {record['owner']} · v{record['version']}"):
                st.text(body)
                st.link_button("在 SkillHub 查看", record["source"])
        st.subheader("从 SkillHub 安装")
        st.caption("输入关键词查找公开技能。项目支持独立的 UTF-8 SKILL.md 方法说明，单个文件上限为 48 KiB。")
        with st.form("hub_search"):
            query = st.text_input("技能关键词", placeholder="例如 competitive-analysis", max_chars=160)
            search = st.form_submit_button("搜索 SkillHub")
        if search:
            st.session_state.pop("hub_preview", None)
            st.session_state.pop("hub_choice", None)
            try:
                st.session_state["hub_results"] = search_skillhub(query)
                if not st.session_state["hub_results"]:
                    st.info("没有匹配到技能，可以更换关键词。")
            except ValueError as error:
                st.session_state["hub_results"] = []
                st.error(str(error))
        results = st.session_state.get("hub_results", [])
        if results:
            slug = st.selectbox("匹配的技能标识", results, key="hub_choice")
            if st.button("查看版本与正文"):
                st.session_state.pop("hub_preview", None)
                try:
                    st.session_state["hub_preview"] = preview_skillhub(slug)
                except ValueError as error:
                    st.error(str(error))
            record = st.session_state.get("hub_preview") or {}
            if record.get("slug") == slug:
                st.write(record["name"])
                st.caption(f"发布者 {record['owner']} · 版本 {record['version']} · SHA-256 {record['sha256']}")
                st.link_button("查看技能来源", record["source"])
                with st.expander("已校验的 SKILL.md"):
                    st.text(record["document"])
                if st.button("安装此版本到项目", key="hub_install", type="primary"):
                    try:
                        install_skillhub(record)
                        st.session_state["hub_receipt"] = record["name"]
                        st.rerun()
                    except (OSError, ValueError) as error:
                        st.error(f"安装失败：{error}")
        if name := st.session_state.pop("hub_receipt", None):
            st.success(f"已安装「{name}」。返回研究对话即可选择。")
    with connectors:
        st.subheader("只读资料查询")
        st.caption("连接项目自带的 MCP 服务，通过标准输入输出检索带原文链接和核验日期的本地快照。")
        for key, (name, description, platforms) in CONNECTORS.items():
            with st.expander(name):
                st.write(description)
                st.caption("核验于 2026-12-06 · 本地快照")
                sample = "无理由退货的运费由谁承担？" if key == "ecommerce_rules" else "各会员等级的登录设备上限是多少？"
                if st.button("试查资料", key=f"mcp_preview_{key}"):
                    found, notes = connector_sources([key], sorted(platforms), sample)
                    for notice in notes:
                        st.write(notice)
                    for card in found:
                        st.write(card["text"])
                        st.link_button(card["title"], card["url"])
