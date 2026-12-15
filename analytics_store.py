"""Local, opt-in case notes and numerical research telemetry. No report bodies."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import math
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4


DB_PATH = Path(__file__).resolve().parent / ".runtime" / "analytics.sqlite3"
CHANNELS = {"chat": "对话", "form": "表单", "scheduled": "订阅"}
STRATEGIES = {"team": "并行协作", "direct": "一次读完", "agent": "按需检索", "demo": "规则演示"}
POSITIVE = "有帮助"
ISSUES = ("产品或问题理解有误", "遗漏关键资料", "引文与结论不符", "时间或统计口径有误", "结论不完整", "等待过久", "其他问题")
FAILURES = ("执行中断", "资料读取失败", "模型调用失败", "任务超时")
RESOLUTIONS = ("待复核", "已补证待复测", "已修正待复测", "复测通过", "确认缺证", "复核无误")
DEFAULT_MODEL = "未调用模型"
UNKNOWN_MODEL = "其他或未知模型"


@contextmanager
def _connect():
    path = Path(os.environ.get("RESEARCH_ANALYTICS_DB") or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=4)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS runs(
                id TEXT PRIMARY KEY, created TEXT, channel TEXT, strategy TEXT, model TEXT,
                elapsed REAL, calls INTEGER, input_tokens INTEGER, output_tokens INTEGER, complete INTEGER,
                items INTEGER, supported INTEGER, failure TEXT,
                feedback TEXT DEFAULT '', position INTEGER DEFAULT 0, question TEXT DEFAULT '',
                review TEXT DEFAULT '待复核')""")
            db.execute("""CREATE TABLE IF NOT EXISTS prices(
                model TEXT PRIMARY KEY, input REAL NOT NULL, output REAL NOT NULL)""")
            yield db


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _seconds(value):
    if type(value) in (float, int) and 0 <= value < 10**9:
        return round(value, 4)


def _model(name):
    from research_agent import MODELS
    if name in MODELS.values():
        return name
    return MODELS.get(name, UNKNOWN_MODEL) if isinstance(name, str) else UNKNOWN_MODEL


def _totals(usage):
    calls = _count(usage.get("requests"))
    incoming = _count(usage.get("prompt_tokens", usage.get("input_tokens")))
    outgoing = _count(usage.get("completion_tokens", usage.get("output_tokens")))
    if calls == 0 and not incoming and not outgoing and not usage.get("unreported_requests"):
        return 0, 0, 0, True
    complete = bool(calls) and None not in (incoming, outgoing) and not usage.get("unreported_requests")
    return calls, incoming, outgoing, complete


def record_run(snapshot, *, channel=None, strategy=None, failure=""):
    """Assign an ID once per execution, even across Streamlit reruns of a saved snapshot."""
    run_id = snapshot.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch("[0-9a-f]{32}", run_id):
        run_id = snapshot["run_id"] = uuid4().hex
    report = snapshot.get("report") or {}
    rows = report.get("rows") or []
    calls, incoming, outgoing, complete = _totals(report.get("usage") or {})
    model = DEFAULT_MODEL if calls == 0 else _model(snapshot.get("model"))
    channel = CHANNELS.get(channel or snapshot.get("channel", "chat"), "其他")
    strategy = STRATEGIES.get(strategy or snapshot.get("strategy") or ("team" if report.get("team") else ""), "未分类")
    supported = sum(r.get("status") == "有依据" for r in rows)
    failure = "" if not failure else failure if failure in FAILURES else FAILURES[0]
    with _connect() as db:
        db.execute("""INSERT OR IGNORE INTO runs(id,created,channel,strategy,model,elapsed,
                      calls,input_tokens,output_tokens,complete,items,supported,failure)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (run_id, datetime.now().isoformat(timespec="seconds"), channel, strategy,
                    model, _seconds(snapshot.get("elapsed_seconds")), calls, incoming,
                    outgoing, int(complete), len(rows), supported, failure))
    return run_id


def record_failure(mode, elapsed_seconds, reason="执行中断", usage=None, *, channel="chat", strategy=None):
    """Discard arbitrary provider errors. Their messages may contain URLs or credentials."""
    return record_run({"model": mode, "elapsed_seconds": elapsed_seconds, "report": {"usage": usage}},
                      channel=channel, strategy=strategy, failure=reason or FAILURES[0])


# These filters supplement explicit consent. The UI previews exactly what will be retained.
_PRIVATE = re.compile(
    r"(?i)(?:(?:api[-_ ]?key|password|secret|token|密钥|密码|令牌|authorization)\s*[=:：]?\s*[^\n,，;；。]+"
    r"|(?:sk-|ak-|gh[pousr]_|github_pat_|bearer\s+)[a-z0-9._~+/\-=]+"
    r"|https?://[^\s，。；]+|[\w.+-]+@[\w.-]+\.\w+|(?:\+?\d[ \-]?){8,}\w?"
    r"|[a-z0-9_+/.\-]{24,})")


def redact_question(text):
    return _PRIVATE.sub("[已隐藏]", " ".join(str(text or "").split()))[:600]


def save_feedback(run_id, feedback, *, position=0, question="", consent=False):
    if feedback not in (POSITIVE, *ISSUES):
        raise ValueError("请选择反馈类型。")
    with _connect() as db:
        current = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not current or _count(position) is None or position > current["items"]:
            raise ValueError("未找到本轮研究或所选结论。")
        question = redact_question(question) if consent and feedback != POSITIVE else ""
        review = current["review"] if (current["feedback"], current["position"]) == (feedback, position) else RESOLUTIONS[0]
        db.execute("UPDATE runs SET feedback=?, position=?, question=?, review=? WHERE id=?",
                   (feedback, position, question, review, run_id))


def get_feedback(run_id):
    with _connect() as db:
        row = db.execute("SELECT feedback,position,question FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else {}


def review_case(run_id, resolution, *, remove_question=False):
    if resolution not in RESOLUTIONS:
        raise ValueError("未知的复核状态。")
    with _connect() as db:
        db.execute("""UPDATE runs SET review=?, question=CASE WHEN ? THEN '' ELSE question END
                      WHERE id=? AND (failure<>'' OR items>supported OR feedback NOT IN ('',?))""",
                   (resolution, int(remove_question), run_id, POSITIVE))


def case_reason(row):
    reasons = []
    if row["failure"]:
        reasons.append(row["failure"])
    if row["items"] > row["supported"]:
        reasons.append(f'{row["items"] - row["supported"]} 项待核实')
    if row["feedback"] in ISSUES:
        reasons.append(row["feedback"])
    return "，".join(reasons)


def set_price(model, incoming, outgoing):
    if _model(model) != model or model == UNKNOWN_MODEL:
        raise ValueError("请选择已识别的模型。")
    if not all(type(n) in (float, int) and 0 <= n <= 10**8 for n in (incoming, outgoing)):
        raise ValueError("请输入有效的非负单价。")
    with _connect() as db:
        db.execute("INSERT OR REPLACE INTO prices VALUES(?,?,?)", (model, incoming, outgoing))


def clear_price(model):
    with _connect() as db:
        db.execute("DELETE FROM prices WHERE model=?", (model,))


def prices():
    with _connect() as db:
        return {r["model"]: (r["input"], r["output"]) for r in db.execute("SELECT * FROM prices")}


def runs(days=None):
    """Return newest first. Reprice using current user settings, never impute unreported usage."""
    start = (datetime.now().date() - timedelta(days=days - 1)).isoformat() if days else ""
    tariffs = prices()
    with _connect() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM runs WHERE created>=? ORDER BY rowid DESC", (start,))]
    for row in rows:
        row["estimate"] = None
        if row["model"] in tariffs and row["complete"] and row["calls"]:
            a, b = tariffs[row["model"]]
            row["estimate"] = (a * row["input_tokens"] + b * row["output_tokens"]) / 1_000_000
    return rows


def summary(rows):
    seconds = sorted(r["elapsed"] for r in rows if r["elapsed"] is not None and not r["failure"])
    estimates = [r["estimate"] for r in rows if r["estimate"] is not None]
    return dict(
        count=len(rows), failures=sum(bool(r["failure"]) for r in rows),
        mean_seconds=sum(seconds) / len(seconds) if seconds else None,
        p95_seconds=seconds[math.ceil(len(seconds) * .95) - 1] if seconds else None,
        measured=len(seconds),
        calls=sum(r["calls"] or 0 for r in rows),
        incomplete=sum(not r["complete"] for r in rows),
        input_tokens=sum(r["input_tokens"] or 0 for r in rows),
        output_tokens=sum(r["output_tokens"] or 0 for r in rows),
        items=sum(r["items"] for r in rows), supported=sum(r["supported"] for r in rows),
        feedback=sum(bool(r["feedback"]) for r in rows), positive=sum(r["feedback"] == POSITIVE for r in rows),
        priced=len(estimates), model_runs=sum(bool(r["calls"]) for r in rows),
        estimate=sum(estimates) if estimates else None)

