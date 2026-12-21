"""Install the widget in a local Agent Insight checkout and index its public guide."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

from qa_client.client import Client, QAError
from qa_client.files import upload_directory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
GUIDE = "qa.md"
TAG = "mutils-agent-insight-demo"


def install_widget(host: Path) -> None:
    bundle = ROOT / "WebWidget/dist/qa-widget.iife.js"
    if not bundle.is_file():
        raise SystemExit("请先在问答仓库执行 npm run build")
    if json.loads((host / "package.json").read_text("utf-8"))["name"] != "agent-insight":
        raise SystemExit("--host 必须指向 Agent Insight 源码目录")
    checkout = subprocess.run(
        ["git", "-C", str(host), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
    )
    root = Path(checkout.stdout.strip()).resolve() if checkout.returncode == 0 else host.resolve()
    apply = ["git", "-C", str(root), "apply"]
    if host.resolve() != root:
        apply.append("--directory=" + host.resolve().relative_to(root).as_posix())
    patch = str(HERE / "widget.patch")
    installed = subprocess.run([*apply, "--reverse", "--check", patch], capture_output=True)
    if installed.returncode:
        subprocess.run([*apply, "--check", patch], check=True)
        subprocess.run([*apply, patch], check=True)
    dest = host / "public/mutils-qa/qa-widget.iife.js"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(bundle, dest)


def _validate_api_url(raw: str) -> str:
    value = raw.strip()
    url = urlsplit(value)
    try:
        _ = url.port
    except ValueError as exc:
        raise SystemExit(f"--api 端口无效：{raw}") from exc
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or re.search(r"[\s\\]", value)
    ):
        raise SystemExit(f"--api 必须是不含凭证、查询参数或片段的 HTTP/HTTPS 地址：{raw}")
    return value.rstrip("/")


def configure_profile(client: Client, model: str) -> str:
    runtime = "openai-compatible"
    client.discover_runtimes([runtime])
    cursor = None
    while True:
        page = client.list_models(runtime_target_id=runtime, cursor=cursor)
        identity = next((item for item in page["items"] if item["exact_tag"] == model), None)
        cursor = page.get("next_cursor")
        if identity or not cursor:
            break
    if identity is None:
        raise SystemExit(f"服务端未发现模型 {model}，请检查 QA_EXTERNAL_MODEL_* 配置。")
    ref = {key: identity[key] for key in ("model_id", "exact_tag", "runtime_target_id")}
    profile_id = "insight-docs-" + hashlib.sha256(ref["model_id"].encode()).hexdigest()[:16]
    try:
        existing = client.get_profile(profile_id)
    except QAError as exc:
        if exc.status != 404:
            raise
        client.put_profile({
            "profile_id": profile_id, "policy_default": "configured", "rewriter_enabled": True,
            "roles": {"generator": ref, "rewriter": ref},
        })
    else:
        if existing["policy_default"] != "configured" or any(
            existing["roles"].get(role, {}).get("model_id") != ref["model_id"]
            for role in ("generator", "rewriter")
        ):
            raise SystemExit("同名推理配置已被修改，请通过 --profile 选择要使用的配置。")
    return profile_id


def prepare_guide(client: Client, host: Path) -> dict:
    cursor = None
    while True:
        page = client.list_kbs(cursor=cursor)
        kb = next((item for item in page["items"] if TAG in item["domain_tags"]), None)
        cursor = page.get("next_cursor")
        if kb or not cursor:
            break
    if kb is None:
        kb = client.create_kb({
            "name": "Agent Insight 平台文档", "domain_tags": [TAG],
            "description": "来自宿主源码的官方中文常见问题",
        })
    kb_id = kb["kb_id"]
    source = f"src_{kb_id}_guide"
    if not any(s["source_id"] == source for s in client.list_sources(kb_id)):
        client.create_source(kb_id, {
            "source_id": source, "kb_id": kb_id, "kind": "upload", "revision": "r1",
            "display_name": "Agent Insight · docs/zh/how-to/platform",
        })
    result = upload_directory(
        client, host / "docs/zh/how-to/platform", {"relative_paths": [GUIDE]},
        source_id=source, kb_id=kb_id,
    )
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        job = client.get_job(result["job_id"])
        if job["state"] == "succeeded":
            kb = client.get_kb(kb_id)
            if not kb.get("active_version_id"):
                raise RuntimeError("导入完成，但知识库尚无活动版本")
            return kb
        if job["state"] in {"cancelled", "failed", "outcome_unknown"}:
            raise RuntimeError(f"导入任务 {job['job_id']} 结束于 {job['state']}")
        time.sleep(0.5)
    raise RuntimeError(f"等待导入超时，请检查 worker 与任务 {result['job_id']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=Path, default=ROOT.parent / "agent-insight")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--model", help="已在问答服务端配置的 OpenAI 兼容模型标签")
    group.add_argument("--profile", help="直接使用已有的推理配置，包括本地 Ollama 配置")
    args = parser.parse_args()
    host = args.host.resolve(strict=True)
    api = _validate_api_url(args.api)
    install_widget(host)
    client = Client(api)
    try:
        profile = args.profile or configure_profile(client, args.model)
        policy = client.get_profile(profile)["policy_default"]
        kb = prepare_guide(client, host)
    finally:
        client.close()
    print(json.dumps({
        "NEXT_PUBLIC_QA_API_BASE": api,
        "NEXT_PUBLIC_QA_KB_ID": kb["kb_id"],
        "NEXT_PUBLIC_QA_PROFILE": profile,
        "NEXT_PUBLIC_QA_POLICY": policy,
    }, indent=2))


if __name__ == "__main__":
    main()
