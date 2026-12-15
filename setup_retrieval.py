"""Explicit, checksum-verified installation of two CPU inference models."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import tempfile
import time

import requests

ROOT = Path(__file__).resolve().parent / ".runtime" / "retrieval"
EMBED, RANK = "bge-small-zh-v1.5", "bge-reranker-base"
# Each artifact is pinned to its upstream commit and a SHA-256 digest.
ARTIFACTS = {
    EMBED: ("75c43b069aac4d136ba6bc1122f995fedcfd2781", {
        "tokenizer.json": (439125, "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"),
        "onnx/model_quantized.onnx": (24010842, "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc"),
    }),
    RANK: ("280bcc27a84e0b898c251e06fddb25171bd9b101", {
        "tokenizer.json": (17098079, "48564c5c7d3fa64d85d95e65414a542385f88b0f128fd8d4163fd7a57f2be05c"),
        "onnx/model_quantized.onnx": (279301077, "dd98f3e67837d23210a6b7550c08cced4f61845b940ac45be3565840a10f3244"),
    }),
}


def valid(path, size, digest):
    if not path.is_file() or path.stat().st_size != size:
        return False
    hasher = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest() == digest


def install(name):
    commit, files = ARTIFACTS[name]
    for remote, (size, digest) in files.items():
        target = ROOT / name / Path(remote).name
        if valid(target, size, digest):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/Xenova/{name}/resolve/{commit}/{remote}"
        print(f"正在下载 {name} {target.name} ({size:,} bytes)", flush=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            path = Path(tmp) / "download"
            for attempt in range(3):
                try:
                    with requests.get(url, stream=True, timeout=(12, 60)) as r, path.open("wb") as out:
                        r.raise_for_status()
                        for chunk in r.iter_content(256 * 1024):
                            if out.write(chunk) and out.tell() > size:
                                raise ValueError("文件过大")
                    if not valid(path, size, digest):
                        raise ValueError("下载不完整或校验值不符")
                    path.replace(target)
                    break
                except (requests.RequestException, ValueError) as exc:
                    if attempt == 2:
                        raise RuntimeError(f"{name} 下载或校验失败，请检查网络后重试。") from None
                    time.sleep(2 ** attempt)
    print(f"{name} 已通过完整性检查。", flush=True)


if __name__ == "__main__":
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(install, ARTIFACTS))
