"""Local run accounting at UI / subscription boundaries. Never store the credentials."""
import sqlite3
from time import perf_counter

from analytics_store import record_failure, record_run
from semantic_retrieval import describe, retrieval_session


def log_failure(mode, started, channel, strategy):
    try:
        record_failure(mode, perf_counter() - started, channel=channel, strategy=strategy)
    except (OSError, sqlite3.Error):
        pass


def finish(snapshot, stats, channel, strategy):
    snapshot["retrieval"] = dict(stats)
    snapshot["strategy"] = strategy
    snapshot["channel"] = channel
    if stats["calls"]:
        snapshot.setdefault("notices", []).append(describe(stats))
    try:
        record_run(snapshot)
    except (OSError, sqlite3.Error):
        snapshot.pop("run_id", None)
        snapshot.setdefault("notices", []).append("本次统计未能写入本机，报告仍可正常查看。")
    return snapshot


def measured(run, *args, channel, model_mode, strategy, retrieval, **kwargs):
    started = perf_counter()
    try:
        with retrieval_session(retrieval) as stats:
            result = run(*args, **kwargs)
    except (ValueError, OSError, RuntimeError):
        log_failure(model_mode, started, channel, strategy)
        raise
    return finish(result, stats, channel, strategy)
