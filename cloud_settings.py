"""Cloud providers and per-user credential storage for the research assistant."""

import argparse
import getpass
import os
import sys


TARGET = "AIProductResearchAgent/DashScope/cn-beijing"
BEIJING_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
TOKENHUB_BASE_URL = "https://tokenhub.tencentmaas.com/v1"
CREDENTIALS = {
    "hunyuan": ("腾讯混元 TokenHub", "TOKENHUB_API_KEY", "AIProductResearchAgent/TokenHub/cn-guangzhou"),
    "dashscope": ("阿里云百炼", "DASHSCOPE_API_KEY", TARGET),
}


def get_base_url():
    return os.getenv("DASHSCOPE_BASE_URL", "").strip().rstrip("/") or BEIJING_BASE_URL


def _saved_key(provider="dashscope"):
    if sys.platform != "win32":
        return ""
    try:
        import pywintypes
        import win32cred
    except ImportError:
        return ""
    try:
        entry = win32cred.CredRead(CREDENTIALS[provider][2], win32cred.CRED_TYPE_GENERIC)
    except pywintypes.error:
        # No credential or no active Windows credential session.
        return ""
    blob = entry["CredentialBlob"]
    return blob.decode("utf-16-le") if isinstance(blob, bytes) else blob


def get_api_key(provider="dashscope"):
    return os.getenv(CREDENTIALS[provider][1], "").strip() or _saved_key(provider)


def save_key(provider, value):
    import win32cred

    name, _, target = CREDENTIALS[provider]
    if not value.startswith("sk-") or len(value) < 20 or not value.isascii() or any(c.isspace() for c in value):
        raise ValueError("输入的 API Key 格式有误。")
    win32cred.CredWrite(
        {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": target,
            "UserName": name,
            "CredentialBlob": value,
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        }, 0,
    )
    if _saved_key(provider) != value:
        raise RuntimeError("Windows 凭据读取验证失败。")


def configure_key(provider=None):
    if not sys.stdin.isatty():
        raise SystemExit("请在交互式终端中运行此命令，以便隐藏输入。")
    if provider is None:
        choice = input("选择要更新的密钥：1 腾讯混元 TokenHub（默认），2 阿里云百炼：").strip()
        if choice not in {"", "1", "2"}:
            raise SystemExit("请输入 1 或 2。")
        provider = "dashscope" if choice == "2" else "hunyuan"
    value = getpass.getpass(f"{CREDENTIALS[provider][0]} API Key（输入隐藏，回车保存）：").strip()
    try:
        save_key(provider, value)
    except (ValueError, RuntimeError, OSError) as exc:
        raise SystemExit(str(exc)) from None
    print("已保存在当前 Windows 用户凭据库，并验证可读取。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="将选定供应商的 API Key 保存到当前用户的 Windows 凭据库")
    parser.add_argument("--provider", choices=CREDENTIALS)
    configure_key(parser.parse_args().provider)
