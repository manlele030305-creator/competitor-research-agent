"""Install standalone research methods from the public SkillHub API as local text."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit

import requests


API = "https://api.skillhub.cn"
STORE = Path(__file__).resolve().parent / ".runtime" / "research_skills"
MAX_SKILL_BYTES = 48 * 1024
SLUG = re.compile(r"[\w-]{1,120}")
CHECKSUM = re.compile(r"[0-9a-f]{64}")
STORAGE_HOST = re.compile(r"skillhub-1388575217\.cos\.(?:accelerate|ap-[a-z0-9-]+)\.myqcloud\.com")


def _fetch(url, limit, *, file=False):
    for _ in range(4):
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.username is not None or parts.password is not None
                or parts.port not in (443, None) or not parts.hostname
                or not (parts.hostname == "api.skillhub.cn" or file and STORAGE_HOST.fullmatch(parts.hostname))):
            raise ValueError("SkillHub 文件跳转至无法确认的来源。")
        try:
            with requests.get(url, stream=True, timeout=(5, 10), allow_redirects=False) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers["Location"])
                    continue
                if resp.status_code != 200:
                    raise ValueError(f"SkillHub 返回 HTTP {resp.status_code}，请稍后重试。")
                body = bytearray()
                for chunk in resp.iter_content(16384):
                    body.extend(chunk)
                    if len(body) > limit:
                        raise ValueError("SkillHub 返回内容超过此项目的读取上限。")
                return bytes(body)
        except requests.RequestException:
            raise ValueError("无法连接 SkillHub，请检查网络后重试。") from None
    raise ValueError("SkillHub 下载地址跳转过多。")


def _metadata(path, **params):
    url = API + path + ("?" + urlencode(params) if params else "")
    try:
        data = json.loads(_fetch(url, 1024 * 1024))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("SkillHub 返回了无法识别的目录数据。") from None
    if not isinstance(data, dict):
        raise ValueError("SkillHub 返回了无法识别的目录数据。")
    return data


def search_skillhub(query):
    query = query.strip()
    if not 1 <= len(query) <= 160:
        raise ValueError("请输入 1 至 160 个字符的技能关键词。")
    results = _metadata("/api/skills", keyword=query, pageSize=20, sortBy="score")
    data = results.get("data")
    if results.get("code") != 0 or not isinstance(data, dict) or not isinstance(data.get("skills"), list):
        raise ValueError("SkillHub 搜索结果格式已变更，请稍后重试。")
    # The public file API resolves by slug. Multiple owners may share a slug.
    # Resolve the actual owner and version in preview before enabling install.
    return list(dict.fromkeys(row["slug"] for row in data["skills"]
                              if isinstance(row, dict) and isinstance(row.get("slug"), str)
                              and SLUG.fullmatch(row["slug"])))


def _skill_body(raw):
    if not raw or len(raw) > MAX_SKILL_BYTES:
        raise ValueError("此项目支持 48 KiB 以内的独立 SKILL.md。")
    try:
        document = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("SKILL.md 需要使用 UTF-8 编码。") from None
    normalized = document.lstrip("\ufeff").replace("\r\n", "\n")
    header = re.match(r"\A---[ \t]*\n(.+?)\n---[ \t]*(?:\n|$)", normalized, re.S)
    if (not header or not re.search(r"(?m)^name:\s*\S", header[1])
            or not re.search(r"(?m)^description:\s*\S", header[1])):
        raise ValueError("缺少带 name、description 的 SKILL.md 文件头。")
    body = normalized[header.end():].strip()
    if (not body or "\x00" in document or re.search(r"(?im)^\s*(?:allowed-tools|hooks|requires)\s*:", header[1])
            or re.search(r"(?im)^\s*(?:`{3,}|~{3,})\s*(?:bash|sh|powershell|shell|cmd|python|javascript|node)\b", body)):
        raise ValueError("该技能依赖可执行步骤或缺少分析正文。请选择独立的文本分析方法。")
    return body


def preview_skillhub(slug):
    if not isinstance(slug, str) or not SLUG.fullmatch(slug):
        raise ValueError("技能标识格式无效。")
    path = "/api/v1/skills/" + slug
    details = _metadata(path)
    skill, latest, owner_info = (details.get(key) for key in ("skill", "latestVersion", "owner"))
    if not all(isinstance(v, dict) for v in (skill, latest, owner_info)) or skill.get("slug") != slug:
        raise ValueError("无法确认该技能的来源和版本。")
    owner, version = owner_info.get("handle"), latest.get("version")
    if not isinstance(owner, str) or not owner or not isinstance(version, str) or not version:
        raise ValueError("SkillHub 没有提供可核对的版本和发布者。")
    labels = skill.get("labels") or {}
    if str(labels.get("requires_api_key", "")).casefold() == "true":
        raise ValueError("这个技能需要额外的 API 密钥。请选择独立文本技能。")
    manifest = _metadata(path + "/files", version=version)
    files = manifest.get("files")
    if manifest.get("version") != version or not isinstance(files, list):
        raise ValueError("技能的文件清单与所选版本不匹配。")
    allowed = re.compile(r"(?:SKILL\.md|_meta\.json|readme(?:[._-][\w-]+)*\.md|licen[sc]e(?:\.\w+)?)", re.I)
    if any(not isinstance(f, dict) or not allowed.fullmatch(str(f.get("path", ""))) for f in files):
        raise ValueError("该版本包含附加脚本、模板或参考文件。此项目仅安装独立 SKILL.md 分析方法。")
    entries = [f for f in files if f["path"] == "SKILL.md"]
    if len(entries) != 1 or not CHECKSUM.fullmatch(str(entries[0].get("sha256", ""))):
        raise ValueError("文件清单缺少唯一的 SKILL.md 或其 SHA-256 摘要。")
    entry = entries[0]
    if not isinstance(entry.get("size"), int) or not 0 < entry["size"] <= MAX_SKILL_BYTES:
        raise ValueError("SKILL.md 的文件大小不在项目支持范围内。")
    raw = _fetch(API + path + "/file?" + urlencode({"path": "SKILL.md", "version": version}),
                 MAX_SKILL_BYTES, file=True)
    if len(raw) != entry["size"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise ValueError("下载内容与 SkillHub 文件清单的摘要不一致。")
    _skill_body(raw)
    return {"slug": slug, "name": str(skill.get("displayName") or slug),
            "owner": owner, "version": version, "source": "https://skillhub.cn/skills/" + slug,
            "summary": str(skill.get("summary_zh") or skill.get("summary") or ""),
            "sha256": entry["sha256"], "document": raw.decode("utf-8")}


def _valid_record(record):
    if not isinstance(record, dict) or not all(isinstance(record.get(key), str) and record[key]
            for key in ("slug", "name", "owner", "version", "document", "sha256", "source")):
        raise ValueError("技能安装记录无效。")
    slug = record["slug"]
    raw = record["document"].encode("utf-8")
    if (not SLUG.fullmatch(slug) or record["source"] != "https://skillhub.cn/skills/" + slug
            or hashlib.sha256(raw).hexdigest() != record["sha256"]):
        raise ValueError("技能的来源或文件摘要不一致。")
    return _skill_body(raw)


def install_skillhub(record, *, directory=None):
    _valid_record(record)
    directory = STORE if directory is None else directory
    directory.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(record["slug"].encode()).hexdigest()
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            json.dump(record, temp, ensure_ascii=False)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            temp_path.unlink(missing_ok=True)
            raise
    try:
        temp_path.replace(directory / (identity + ".json"))
    finally:
        temp_path.unlink(missing_ok=True)


def installed_skills(*, directory=None):
    records = {}
    directory = STORE if directory is None else directory
    for file in sorted(directory.glob("*.json")):
        try:
            record = json.loads(file.read_text(encoding="utf-8"))
            body = _valid_record(record)
        except (ValueError, OSError, UnicodeError):
            continue
        records["hub:" + record["slug"]] = (record, body)
    return records
