"""Run the course demo on loopback using an installed llama.cpp and GGUF model."""

import argparse
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TOOLS = ROOT.parent / ".tools"
DATA = ROOT / "var/course-host"
HOST_HOME = TOOLS / "insight-home"
MODEL_API = "http://127.0.0.1:28580"
QA_API = "http://127.0.0.1:28581"
HOST_URL = "http://127.0.0.1:28582"
ADMIN_URL = "http://127.0.0.1:28583"


def stop(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
        process.wait(timeout=30)
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=30)
    except ProcessLookupError:
        pass


def start(stack, name, command, cwd, env):
    log = DATA / "logs" / f"demo-{name}.log"
    stream = stack.enter_context(log.open("w", encoding="utf-8"))
    process = subprocess.Popen(command, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT,
                               start_new_session=os.name != "nt")
    stack.callback(stop, process)
    return process, log


def wait_for(url, process, log):
    with httpx.Client(trust_env=False, timeout=3) as client:
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"服务提前退出，详见 {log}")
            try:
                if client.get(url).is_success:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.4)
    raise RuntimeError(f"{url} 启动超时，详见 {log}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=Path, default=ROOT.parent / "agent-insight")
    parser.add_argument("--llama-server", type=Path, default=shutil.which("llama-server")
                        or TOOLS / "llama/llama-server.exe")
    parser.add_argument("--model-file", type=Path,
                        default=TOOLS / "qwen2.5-1.5b-instruct-q4_k_m.gguf")
    args = parser.parse_args()
    host = args.host.resolve(strict=True)
    llama = args.llama_server.resolve(strict=True)
    weights = args.model_file.resolve(strict=True)
    next_cli = host / "node_modules/next/dist/bin/next"
    if not next_cli.is_file() or not (ROOT / "WebWidget/dist/qa-widget.iife.js").is_file():
        raise SystemExit("请按项目 README 的首次安装步骤安装宿主依赖并构建 Widget。")
    for port in range(28580, 28584):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError as exc:
                raise SystemExit(f"本机端口 {port} 已占用，请关闭旧的演示实例后重试。") from exc
    (DATA / "logs").mkdir(parents=True, exist_ok=True)
    host_env = {
        **os.environ, "AGENT_INSIGHT_HOME": str(HOST_HOME), "NEXT_TELEMETRY_DISABLED": "1",
        "DATABASE_URL": "file:" + str(HOST_HOME / "data/witty_insight.db"),
    }
    if not (HOST_HOME / "data/witty_insight.db").exists():
        subprocess.run(["node", "scripts/postinstall.js"], cwd=host, env=host_env, check=True)
    key = secrets.token_hex(24)
    qa_env = {
        **os.environ, "PYTHONUTF8": "1", "NO_PROXY": "127.0.0.1,localhost",
        "QA_MODE": "operational",
        "QA_ALLOWED_ORIGINS": f"{HOST_URL},{ADMIN_URL}",
        "QA_EXTERNAL_MODEL_ENDPOINT": MODEL_API, "QA_EXTERNAL_MODEL_TAG": "course-qwen",
        "QA_EXTERNAL_MODEL_API_KEY": key,
        "QA_EXTERNAL_PROVIDERS": "[]",
        "QA_ENABLE_QUERY_REWRITE": "true",
        "QA_RUNTIME_TARGETS": "[]", "QA_RUNTIME_ENDPOINTS": "{}",
        "QA_CHUNK_TARGET_TOKENS": "180", "QA_CHUNK_OVERLAP_TOKENS": "24",
        "QA_RETRIEVAL_MODE": "keyword", "QA_VECTOR_DIMENSION": "",
    }
    with ExitStack() as stack:
        model, log = start(stack, "model", [str(llama), "-m", str(weights), "--host", "127.0.0.1",
                           "--port", "28580", "--alias", "course-qwen", "-c", "8192", "-np", "1",
                           "-t", "8", "--api-key", key], ROOT, os.environ.copy())
        wait_for(MODEL_API + "/health", model, log)
        service, log = start(stack, "qa", [
            sys.executable, "-u", "scripts/run.py", "up", "--no-ollama", "--api-port", "28581",
            "--web-port", "28583", "--data-dir", str(DATA),
        ], ROOT, qa_env)
        wait_for(QA_API + "/healthz", service, log)
        config = subprocess.check_output([
            sys.executable, str(HERE / "prepare.py"), "--api", QA_API, "--host", str(host),
            "--model", "course-qwen",
        ], env=qa_env, encoding="utf-8", cwd=ROOT)
        host_env.update(json.loads(config))
        cmd = ["node", str(next_cli), "dev", "--webpack", "--hostname", "127.0.0.1",
               "--port", "28582"]
        insight, log = start(stack, "host", cmd, host, host_env)
        try:
            wait_for(HOST_URL + "/login", insight, log)
        except RuntimeError:
            if insight.poll() is None or "Retry the same command" not in log.read_text(
                encoding="utf-8", errors="replace"
            ):
                raise
            insight, log = start(stack, "host-retry", cmd, host, host_env)
            wait_for(HOST_URL + "/login", insight, log)
        wait_for(ADMIN_URL, service, DATA / "logs/demo-qa.log")
        print(f"Agent Insight 工作区  {HOST_URL}/login\n知识库管理  {ADMIN_URL}\n"
              f"本次启动日志  {DATA / 'logs'}\n按 Ctrl+C 结束演示。", flush=True)
        while all(p.poll() is None for p in (model, service, insight)):
            time.sleep(1)
        raise RuntimeError(f"演示服务提前退出，请查看 {DATA / 'logs'}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
