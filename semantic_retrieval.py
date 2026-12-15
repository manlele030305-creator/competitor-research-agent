"""Local, CPU-only BGE retrieval. No automatic downloads or network inference."""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
import sys
from threading import Lock
from time import perf_counter

from setup_retrieval import ARTIFACTS, EMBED, RANK, ROOT, valid

LABELS = {"lexical": "关键词检索", "hybrid": "混合检索", "rerank": "混合检索 + 模型重排"}
# No file-backed cache of user queries or documents.
_LOCK = Lock()
_CURRENT = ContextVar("retrieval", default=None)
_LOCAL = ROOT.parent / "semantic_deps"
if _LOCAL.is_dir() and str(_LOCAL) not in sys.path:
    sys.path.append(str(_LOCAL))


def available():
    choices = ["lexical"]
    if not all(find_spec(pkg) for pkg in ("numpy", "onnxruntime", "tokenizers")):
        return choices
    for mode, name in (("hybrid", EMBED), ("rerank", RANK)):
        for remote, (size, _) in ARTIFACTS[name][1].items():
            path = ROOT / name / Path(remote).name
            if not path.is_file() or path.stat().st_size != size:
                return choices
        choices.append(mode)
    return choices


class Encoder:
    def __init__(self, name):
        import onnxruntime as ort
        import numpy as np
        from tokenizers import Tokenizer

        self.np = np
        self.name = name
        for remote, (size, digest) in ARTIFACTS[name][1].items():
            if not valid(ROOT / name / Path(remote).name, size, digest):
                raise RuntimeError(f"{name} 缺失或校验失败，请重新运行 setup_retrieval.py。")
        tok = Tokenizer.from_file(str(ROOT / name / "tokenizer.json"))
        pad = "[PAD]" if name == EMBED else "<pad>"
        tok.enable_padding(pad_id=tok.token_to_id(pad), pad_token=pad)
        tok.enable_truncation(max_length=384)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 3
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(str(ROOT / name / "model_quantized.onnx"),
                                            sess_options=opts, providers=["CPUExecutionProvider"])
        self.tokenizer = tok
        self.cache = OrderedDict()
        self.lock = Lock()

    def batch(self, texts):
        data = self.tokenizer.encode_batch(texts)
        cols = {"input_ids": "ids", "attention_mask": "attention_mask", "token_type_ids": "type_ids"}
        args = {i.name: self.np.array([getattr(d, cols[i.name]) for d in data], dtype=self.np.int64)
                for i in self.session.get_inputs()}
        values = self.session.run(None, args)[0]
        if self.name == RANK:
            return values[:, 0]
        cls = values[:, 0, :].copy()
        return cls / self.np.maximum(self.np.linalg.norm(cls, axis=1, keepdims=True), 1e-8)

    def similarities(self, query, documents):
        # Key by content, never source ID: a weekly revision can reuse its ID.
        from hashlib import sha256
        keys = [sha256(t.encode("utf-8")).digest() for t in documents]
        with self.lock:
            missing = {k: t for k, t in zip(keys, documents) if k not in self.cache}
            vectors = {k: self.cache[k] for k in keys if k in self.cache}
            for k in vectors:
                self.cache.move_to_end(k)
            todo = list(missing)
            for start in range(0, len(todo), 8):
                batch = todo[start:start + 8]
                for k, vec in zip(batch, self.batch([missing[x] for x in batch])):
                    self.cache[k] = vectors[k] = vec
            while len(self.cache) > 1024:
                self.cache.popitem(last=False)
        q = self.batch(["为这个句子生成表示以用于检索相关文章：" + query])[0]
        return [float(vectors[k] @ q) for k in keys]


@lru_cache(maxsize=2)
def _load(name):
    return Encoder(name)


def ensure_ready(strategy):
    if strategy not in LABELS:
        raise ValueError("未知检索策略。")
    if strategy == "lexical":
        return
    with _LOCK:
        try:
            _load(EMBED)
            if strategy == "rerank":
                _load(RANK)
        except Exception as exc:
            raise RuntimeError("请检查本地推理组件和模型文件，运行 setup_retrieval.py 完成安装。") from exc


@contextmanager
def retrieval_session(strategy):
    """Bind one selection to a request and collect actual searches, including child tasks."""
    if strategy not in LABELS:
        raise ValueError("未知检索策略。")
    info = {"requested": strategy, "calls": 0, "fallback": 0, "search_seconds": 0.0}
    token = _CURRENT.set((info, Lock()))
    try:
        yield info
    finally:
        _CURRENT.reset(token)


def _rank(query, pool, lexical, strategy):
    if strategy == "lexical":
        return lexical[:3]
    ensure_ready(strategy)
    passages = ["\n".join([s["title"], s["text"], " ".join(sorted(s["tags"]))])[:3000] for s in pool]
    sims = _load(EMBED).similarities(query, passages)
    dense = sorted((i for i, sim in enumerate(sims) if sim >= 0.45), key=lambda i: -sims[i])
    # RRF puts BM25 and cosine similarity on comparable scales without summing raw scores.
    by_id = {s["id"]: i for i, s in enumerate(pool)}
    fused = {}
    for branch in ([by_id[s["id"]] for s in lexical[:12]], dense[:12]):
        for n, i in enumerate(branch, 1):
            fused[i] = fused.get(i, 0.0) + 1 / (12 + n)
    candidates = sorted(fused, key=lambda i: -fused[i])[:8]
    if strategy == "rerank" and len(candidates) > 1:
        scores = _load(RANK).batch([(query, passages[i]) for i in candidates])
        candidates = [k for k, _ in sorted(zip(candidates, scores), key=lambda pair: -pair[1])]
    return [pool[i] for i in candidates[:3]]


def select_candidates(query, pool, lexical, strategy=None):
    """Explicit evaluation requests fail closed. Only a UI session can fall back."""
    current = _CURRENT.get()
    if strategy is not None or not current:
        return _rank(query, pool, lexical, strategy or "lexical")
    info, lock = current
    start = perf_counter()
    fallback = 0
    try:
        return _rank(query, pool, lexical, info["requested"])
    except Exception:
        if info["requested"] == "lexical":
            raise
        fallback = 1
        return lexical[:3]
    finally:
        with lock:
            info["calls"] += 1
            info["fallback"] += fallback
            info["search_seconds"] += perf_counter() - start


def describe(info):
    if not info["calls"]:
        return "本轮未执行候选检索。"
    summary = (f"{LABELS[info['requested']]}共检索 {info['calls']} 次，"
               f"各次检索累计 {info['search_seconds']:.2f} 秒。")
    if info["fallback"]:
        summary += f"本地模型不可用，{info['fallback']} 次已改用关键词检索。"
    return summary


def order_catalog(sources, products, query):
    """Prioritize up to three titles per product, retaining every ID for follow-up."""
    if not _CURRENT.get() or _CURRENT.get()[0]["requested"] == "lexical":
        return sources
    from research_tools import search_sources
    top = {}
    for product in products:
        for hit in search_sources(sources, product, query):
            top.setdefault(hit["id"], len(top))
    return sorted(sources, key=lambda s: top.get(s["id"], len(top)))
