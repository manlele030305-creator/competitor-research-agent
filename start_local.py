"""Launch the research app with the project-local Ollama service on Windows."""

import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime"
MODEL = "qwen3:4b"


def installed_models():
    connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=3)
    try:
        connection.request("GET", "/api/tags")
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("11434 端口未返回 Ollama 模型清单，请检查占用该端口的程序。")
        return {item["name"] for item in json.loads(response.read())["models"]}
    except ConnectionRefusedError:
        return None
    finally:
        connection.close()


def main():
    models = installed_models()
    process = None
    try:
        if models is None:
            portable = RUNTIME / "ollama" / "ollama.exe"
            executable = str(portable) if portable.is_file() else shutil.which("ollama")
            if not executable:
                raise RuntimeError("未找到本地 Ollama。请检查项目中的 .runtime/ollama 或已安装的 Ollama。")
            env = os.environ.copy()
            env.update(OLLAMA_HOST="127.0.0.1:11434", OLLAMA_NO_CLOUD="1", OLLAMA_CONTEXT_LENGTH="8192", OLLAMA_NUM_PARALLEL="1")
            if (RUNTIME / "models").is_dir():
                env["OLLAMA_MODELS"] = str(RUNTIME / "models")
            RUNTIME.mkdir(exist_ok=True)
            with (RUNTIME / "ollama.log").open("ab") as log:
                process = subprocess.Popen([executable, "serve"], env=env, stdout=log, stderr=subprocess.STDOUT,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for _ in range(80):
                models = installed_models()
                if models is not None:
                    break
                if process.poll() is not None:
                    break
                time.sleep(.25)
            if models is None:
                raise RuntimeError("本地模型服务未启动，详情见 .runtime/ollama.log。")
        if MODEL not in models:
            raise RuntimeError(f"本地模型服务尚未载入 {MODEL} 的模型清单，请检查使用的模型目录。")
        print(f"已连接本地 {MODEL}。关闭应用时可在这个窗口按 Ctrl+C。", flush=True)
        return subprocess.call([sys.executable, "-m", "streamlit", "run", str(ROOT / "app.py"),
                                "--server.address=127.0.0.1", "--browser.gatherUsageStats=false",
                                "--", "--local"], cwd=ROOT)
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=15)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"启动失败。{exc}", file=sys.stderr)
        raise SystemExit(1)
