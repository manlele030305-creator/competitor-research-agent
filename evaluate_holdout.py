"""Reproducible product-scoped retrieval benchmark on the frozen v1 holdout."""

import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
from itertools import permutations
import json
from math import ceil
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
RESULT = ROOT / "evaluation_runs" / "holdout_v1.json"
DATASET_SHA256 = "f6d7c99c298c6c3935682e88833b629db264664224887a42e9e395c2d33c2736"
STRATEGIES = ("lexical", "hybrid", "rerank")
APPS = {458318329: "腾讯视频", 393765873: "爱奇艺", 336141475: "优酷视频", 629774477: "芒果TV"}


def fingerprint(value):
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def release_card(record):
    app = record["trackId"]
    product = APPS[app]
    return dict(id=f"K-IOS-{app}", product=product, title=f"{product} iOS {record['version']} 更新说明",
                text=record["releaseNotes"], tags=["版本更新", "更新日志"],
                date=record["currentVersionReleaseDate"][:10],
                url=f"https://apps.apple.com/cn/app/id{app}")


def load_holdout(folder=DATA):
    suite = json.loads((folder / "holdout_v1.json").read_text(encoding="utf-8"))
    if fingerprint(suite) != DATASET_SHA256:
        raise ValueError("冻结题集已变更，请恢复 v1 或单独建立新版本。")
    corpus = []
    for name, expected in suite["files"].items():
        data = json.loads((folder / name).read_text(encoding="utf-8"))
        if fingerprint(data) != expected:
            raise ValueError(f"{name} 与冻结资料的指纹不一致。")
        if name == "video_releases.json":
            data = [release_card(record) for record in data]
        corpus.extend(data)

    cases = suite["cases"]
    products = {case["product"] for case in cases}
    corpus = [c for c in corpus if c["product"] in products]
    by_id = {c["id"]: c["product"] for c in corpus}
    if len(by_id) != len(corpus) or set(by_id.values()) != products:
        raise ValueError("语料编号重复或缺少对应产品。")
    if len({c["id"] for c in cases}) != len(cases):
        raise ValueError("题目编号重复。")
    for c in cases:
        ids = c["evidence"]
        if len(set(ids)) != len(ids) or any(by_id.get(key) != c["product"] for key in ids):
            raise ValueError(f"参考证据编号或归属错误，题号 {c['id']}。")
    return corpus, cases


def measure(search, corpus, case, strategy, allowed_ids):
    start = perf_counter()
    hits = search(corpus, case["product"], case["query"], strategy=strategy)
    elapsed = (perf_counter() - start) * 1000
    ids = [h["id"] for h in hits]
    if len(ids) > 3 or len(set(ids)) != len(ids) or not set(ids).issubset(allowed_ids):
        raise ValueError(f"{case['id']} 检索结果超过 3 条、重复或引用了其他产品。")
    gold = set(case["evidence"])
    rank = next((i for i, key in enumerate(ids, start=1) if key in gold), None)
    return {k: case[k] for k in ("id", "industry", "product", "query", "evidence")} | {
        "retrieved": ids, "recalled": len(set(ids) & gold), "first_rank": rank,
        "pool_size": len(allowed_ids), "elapsed_ms": round(elapsed, 4),
    }


def metrics(rows):
    """Top-3 micro recall counts evidence items. Hit@1 and MRR count answerable queries."""
    answerable = [r for r in rows if r["evidence"]]
    insufficient = [r for r in rows if not r["evidence"]]
    recalled = sum(r["recalled"] for r in answerable)
    targets = sum(len(r["evidence"]) for r in answerable)
    hit1 = sum(r["first_rank"] == 1 for r in answerable)
    reciprocal = sum(1 / r["first_rank"] for r in answerable if r["first_rank"])
    times = sorted(r["elapsed_ms"] for r in rows)
    n = len(answerable)
    return {
        "total": len(rows), "answerable": n, "insufficient": len(insufficient),
        "hit1": hit1, "hit_at_1": round(hit1 / n, 6) if n else None,
        "mrr_at_3": round(reciprocal / n, 6) if n else None,
        "recalled": recalled, "targets": targets,
        "recall_at_3": round(recalled / targets, 6) if targets else None,
        "complete_at_3": sum(r["recalled"] == len(r["evidence"]) for r in answerable),
        "missing_with_candidates": sum(bool(r["retrieved"]) for r in insufficient),
        "mean_ms": round(sum(times) / len(times), 4) if times else None,
        "p95_ms": times[ceil(0.95 * len(times)) - 1] if times else None,
    }


def benchmark(search, corpus, cases):
    products = {c["product"] for c in cases}
    pools = {p: {d["id"] for d in corpus if d["product"] == p} for p in products}
    industries = sorted({c["industry"] for c in cases})
    runs = {s: [] for s in STRATEGIES}
    # Rotate order evenly across questions to avoid always priming a shared cache for one strategy.
    orders = tuple(permutations(STRATEGIES))
    for index, case in enumerate(cases):
        for strategy in orders[index % len(orders)]:
            runs[strategy].append(measure(search, corpus, case, strategy, pools[case["product"]]))
    n = sum(bool(c["evidence"]) for c in cases)
    result = {
        "schema_version": 1, "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "dataset_sha256": DATASET_SHA256,
        "source_sha256": fingerprint(corpus), "source_count": len(corpus),
        "pool_sizes": dict(sorted(Counter(c["product"] for c in corpus).items())),
        "total": len(cases), "answerable": n, "insufficient": len(cases) - n,
        "scope": "按产品检索的独立模拟问题，复用已有公开资料。未评测最终回答、生成质量或拒答准确率。",
        "protocol": [
            "每个问题按三种策略分别检索一次，轮换各策略的执行顺序。模型加载时间不计入检索耗时，同一进程可能复用缓存。",
            "Recall@3 按可答题全部参考证据计数。Hit@1 和 MRR@3 按可答题计数，首个命中排在第 k 位记 1/k，未命中记 0。",
            "complete_at_3 是前三条覆盖全部所需证据的可答题数。小候选池易造成高召回，pool_gt3 仅计算同产品资料超过三条的题目。",
            "缺证题仅记录有无返回候选。候选相关并不表示证据足以作答。可查阅 data/holdout_v1.json 的参考结论逐项复核。",
            "平均耗时和 P95 包含可答和缺证题，单位毫秒。P95 取升序第 ceil(0.95 × 题数) 项。",
        ],
        "strategies": {},
    }
    for strategy, rows in runs.items():
        result["strategies"][strategy] = {
            "overall": metrics(rows),
            "by_industry": {name: metrics([r for r in rows if r["industry"] == name]) for name in industries},
            "pool_gt3": metrics([r for r in rows if r["pool_size"] > 3]),
            "cases": rows,
        }
    return result


def main():
    parser = argparse.ArgumentParser(description="复测原始问句在固定公开材料上的检索效果，最终回答需另行验证。")
    parser.add_argument("--check-data", action="store_true", help="只核对题集和语料，不加载模型或写入结果")
    args = parser.parse_args()
    corpus, cases = load_holdout()
    print(f"核对通过，共 {len(cases)} 道问题，{len(corpus)} 条资料。")
    if args.check_data:
        return
    from semantic_retrieval import ensure_ready
    from research_tools import search_sources
    ensure_ready("rerank")
    result = benchmark(search_sources, corpus, cases)
    RESULT.parent.mkdir(exist_ok=True, parents=True)
    RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for key, run in result["strategies"].items():
        print(key, run["overall"])
    print(RESULT)


if __name__ == "__main__":
    main()
