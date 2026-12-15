"""Run durable weekly knowledge updates and user-configured research subscriptions."""

import argparse
from contextlib import suppress
from datetime import datetime, time as wall_time, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from uuid import uuid4

from knowledge_base import ROOT, database, refresh_knowledge
from research_scope import validate_products


WEEKLY = "video-weekly"
MODES = {"demo": "规则核验", "hunyuan": "腾讯混元", "live": "云端千问", "local": "本机千问"}
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_thread = None
_lock = threading.Lock()


def next_due(weekday, clock, now=None):
    now = now or datetime.now()
    if weekday not in range(7) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
        raise ValueError("请设置有效的星期和 24 小时时间。")
    day = now.date() + timedelta(days=(weekday-now.weekday()) % 7)
    moment = datetime.combine(day, wall_time.fromisoformat(clock))
    if moment <= now:
        moment += timedelta(days=7)
    return moment.isoformat(timespec="seconds")


def initialize():
    with database() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS subscriptions(
              id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, products TEXT NOT NULL,
              prompt TEXT NOT NULL, mode TEXT NOT NULL, model TEXT NOT NULL, weekday INTEGER NOT NULL,
              clock TEXT NOT NULL, enabled INTEGER NOT NULL, due TEXT NOT NULL,
              owner TEXT DEFAULT '', lease REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS subscription_runs(
              id TEXT PRIMARY KEY, task TEXT NOT NULL, started TEXT NOT NULL, finished TEXT,
              status TEXT NOT NULL, body TEXT NOT NULL);
        """)
        db.execute("BEGIN IMMEDIATE")
        if "instructions" not in {r["name"] for r in db.execute("PRAGMA table_info(subscriptions)")}:
            db.execute("ALTER TABLE subscriptions ADD COLUMN instructions TEXT NOT NULL DEFAULT ''")
        db.execute("""INSERT OR IGNORE INTO subscriptions
            (id,kind,name,products,prompt,mode,model,weekday,clock,enabled,due) VALUES
            (?,'refresh','视频平台知识库周更','[]','','hunyuan','',0,'09:00',1,?)""",
                   (WEEKLY, next_due(0, "09:00")))


def list_tasks():
    initialize()
    with database() as db:
        return [dict(r) for r in db.execute("SELECT * FROM subscriptions ORDER BY kind,id")]


def list_runs(task, limit=12):
    with database() as db:
        return [dict(r) for r in db.execute("SELECT * FROM subscription_runs WHERE task=? ORDER BY started DESC LIMIT ?",
                                             (task, limit))]


def save_task(name, products, prompt, mode, model, weekday, clock, *, task_id=None, enabled=True, instructions=""):
    initialize()
    due = next_due(weekday, clock)
    task_id = task_id or uuid4().hex
    name, prompt, model = name.strip(), prompt.strip(), model.strip()
    if task_id != WEEKLY:
        products = validate_products(products)
        if not name or not prompt or mode not in MODES:
            raise ValueError("请填写任务名称、研究指令并选择模型模式。")
        if len(name) > 100 or len(prompt) > 1000 or len(model) > 160 or len(instructions) > 1600 or "\n" in model:
            raise ValueError("请缩短任务名称、研究指令或模型名称。")
    else:
        if mode not in ("hunyuan", "demo"):
            raise ValueError("请选择可用的资料索引方式。")
        name, products, prompt, model = "视频平台知识库周更", [], "", ""
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT * FROM subscriptions WHERE id=?", (task_id,)).fetchone()
        if old and old["owner"] and old["lease"] > time.time():
            raise ValueError("该任务正在执行，请在完成后修改。")
        if old and old["enabled"] and old["weekday"] == weekday and old["clock"] == clock:
            due = old["due"]
        db.execute("""INSERT OR REPLACE INTO subscriptions
            (id,kind,name,products,prompt,mode,model,weekday,clock,enabled,due,instructions) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (task_id, "refresh" if task_id == WEEKLY else "research", name,
                    json.dumps(products, ensure_ascii=False), prompt, mode, model, weekday, clock, int(enabled), due,
                    instructions.strip()))
    return task_id


def _claim(task_id, force):
    now = datetime.now().isoformat(timespec="seconds")
    token = uuid4().hex
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("SELECT * FROM subscriptions WHERE id=?", (task_id,)).fetchone()
        if not job:
            raise ValueError("未找到该任务。")
        if job["lease"] > time.time() or (not force and (not job["enabled"] or job["due"] > now)):
            return None
        if job["owner"]:
            db.execute("UPDATE subscription_runs SET status='中断',finished=? WHERE id=? AND finished IS NULL",
                       (now, job["owner"]))
        db.execute("UPDATE subscriptions SET owner=?,lease=? WHERE id=?", (token, time.time()+300, task_id))
        db.execute("INSERT INTO subscription_runs VALUES (?,?,?,NULL,'运行中','')", (token, task_id, now))
        return token, dict(job)


def _keep_lease(task_id, token, stop):
    while not stop.wait(45):
        with database() as db:
            db.execute("UPDATE subscriptions SET lease=? WHERE id=? AND owner=?", (time.time()+300, task_id, token))


def _execute(job):
    if job["kind"] == "refresh":
        from kb_enrichment import refresh_index
        changes = refresh_knowledge()
        failures = sum(v.startswith("失败") for v in changes.values())
        status = "失败" if failures == len(changes) else "部分完成" if failures else "完成"
        changes["retrieval-index"] = refresh_index(job["mode"])
        if status == "完成" and changes["retrieval-index"].startswith("待补索引"):
            status = "部分完成"
        return status, changes
    from workspace_research import run_workspace_research
    from research_metrics import measured
    from semantic_retrieval import available
    options = {"agent_instructions": job["instructions"]} if job.get("instructions") else {}
    snapshot = measured(run_workspace_research, json.loads(job["products"]), job["prompt"],
                        channel="scheduled", model_mode=job["mode"], mode=job["mode"],
                        strategy="demo" if job["mode"] == "demo" else "agent",
                        retrieval="rerank" if "rerank" in available() else "lexical",
                        model=job["model"] or None, **options)
    return "完成", snapshot


def run_task(task_id, *, force=False):
    initialize()
    claimed = _claim(task_id, force)
    if not claimed:
        return None
    token, job = claimed
    stop = threading.Event()
    threading.Thread(target=_keep_lease, args=(task_id, token, stop), daemon=True).start()
    try:
        try:
            status, result = _execute(job)
            body = json.dumps(result, ensure_ascii=False)
        except Exception as exc:
            # Do not persist request objects, authorization headers or provider error bodies.
            from research_agent import ResearchError
            safe = str(exc)[:500] if isinstance(exc, (ValueError, ResearchError)) else type(exc).__name__
            safe = re.sub(r"(?i)(?:sk-|bearer\s+)[A-Za-z0-9_.-]+", "[凭据已隐藏]", safe)
            status, body = "失败", json.dumps({"原因": safe}, ensure_ascii=False)
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            due = next_due(job["weekday"], job["clock"])
            if job["kind"] == "refresh" and status == "失败":
                due = min(due, (datetime.now() + timedelta(hours=1)).isoformat(timespec="seconds"))
            finished = datetime.now().isoformat(timespec="seconds")
            if db.execute("UPDATE subscriptions SET due=?,owner='',lease=0 WHERE id=? AND owner=?",
                          (due, task_id, token)).rowcount:
                db.execute("UPDATE subscription_runs SET finished=?,status=?,body=? WHERE id=?",
                           (finished, status, body, token))
        return status
    finally:
        stop.set()


def run_due():
    now = datetime.now().isoformat(timespec="seconds")
    return {task["id"]: run_task(task["id"]) for task in list_tasks() if task["enabled"] and task["due"] <= now}


def worker():
    while True:
        # Temporary disk contention should not terminate the polling process.
        import sqlite3
        try:
            run_due()
        except (OSError, sqlite3.Error) as exc:
            print(f"订阅调度暂不可用 · {type(exc).__name__}", file=sys.stderr, flush=True)
        time.sleep(60)


def start_app_scheduler():
    if os.environ.get("RESEARCH_DISABLE_SCHEDULER") == "1":
        return
    global _thread
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=worker, daemon=True, name="research-weekly-check")
            _thread.start()


def task_name():
    root_id = hashlib.sha256(str(ROOT).casefold().encode()).hexdigest()[:12]
    return f"ProductResearchWeekly-{root_id}"


def _schtasks(args):
    if sys.platform != "win32":
        raise RuntimeError("本机不是 Windows，可在项目环境中运行 python weekly_subscription.py --worker。")
    return subprocess.run(["schtasks.exe", *args], capture_output=True, timeout=20,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def scheduler_status():
    if sys.platform != "win32":
        return False
    result = _schtasks(["/Query", "/TN", task_name(), "/XML"])
    if result.returncode != 0:
        return False
    # schtasks output encoding varies between Windows versions.
    for encoding in ("utf-16", "utf-8-sig", "mbcs"):
        with suppress(UnicodeError):
            xml = result.stdout.decode(encoding)
            if "weekly_subscription.py" in xml and "--due" in xml and str(ROOT).casefold() in xml.casefold():
                return True
    return False


def install_scheduler():
    if scheduler_status():
        return
    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    command = f'"{windowless if windowless.exists() else python}" "{ROOT / "weekly_subscription.py"}" --due'
    result = _schtasks(["/Create", "/SC", "MINUTE", "/MO", "5", "/TN", task_name(), "/TR", command,
                        "/IT", "/RL", "LIMITED", "/F"])
    if result.returncode or not scheduler_status():
        raise RuntimeError("Windows 未确认计划任务。请在当前用户有注册权限的终端运行 --install，或保持应用运行。")


def main():
    group = (parser := argparse.ArgumentParser()).add_mutually_exclusive_group(required=True)
    for arg in ("due", "worker", "install", "status"):
        group.add_argument("--"+arg, action="store_true")
    group.add_argument("--run", metavar="TASK_ID")
    args = parser.parse_args()
    if args.install:
        install_scheduler()
        print(f"已核验系统计划任务 {task_name()}，每 5 分钟检查一次。")
    elif args.status:
        print("Windows 后台任务已注册" if scheduler_status() else "未确认 Windows 后台任务")
        for job in list_tasks():
            print(job["id"], job["name"], job["due"], "开启" if job["enabled"] else "暂停")
    elif args.worker:
        worker()
    elif args.run:
        print(run_task(args.run, force=True) or "正在运行")
    else:
        print(json.dumps(run_due(), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
