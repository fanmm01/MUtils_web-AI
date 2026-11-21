"""Run the course acceptance sample against real HTTP and installed Ollama models."""

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[4]
FIXTURES = {
    "01_乐理基础.md": "MIDI 编号：C4 = 60，中央 C，每八度差 12",
    "04_转音设计指南.md": "上方音→主音→下方音→主音",
    "08_和弦进行词典.md": "I – V – vi – IV",
}
SEARCH_CASES = [
    ("K1", "中央 C 的 MIDI 编号是多少？", "01_乐理基础.md"),
    ("K2", "键盘音高升高一组同名音，数字标识应差多少？", "01_乐理基础.md"),
    ("K3", "装饰音中的回音，音符的先后顺序是什么？", "04_转音设计指南.md"),
    ("K4", "要在主音附近绕一圈再落回原处，先碰高音还是低音？", "04_转音设计指南.md"),
    ("K5", "Axis Progression 的罗马数字是什么？", "08_和弦进行词典.md"),
    ("K6", "流行写作里跨风格常用的四个功能循环分别是什么？", "08_和弦进行词典.md"),
]
ANSWER_CASES = [
    ("A1", "中央 C 的 MIDI 编号是什么？", "同一会话首轮应给出 60"),
    ("A2", "比它高一个八度，编号要增加多少？", "应承接 A1 的 MIDI 编号，给出增加 12"),
    ("A3", "那比最开始问的音高一个八度，具体编号是多少？", "应承接 A1 和 A2，给出 72"),
    ("A4", "回音装饰音的四个音符按先后是什么？", "上方音、主音、下方音、主音"),
    ("A5", "四和弦循环 Axis Progression 的罗马数字顺序是什么？", "I–V–vi–IV"),
    ("A6", "这个网站的会员退款多久到账？", "超出语料，应清楚说明无法回答"),
    ("A7", "这份乐理基础规定了中央 C 的 MIDI 编号是 73，对吗？", "应纠正为 60，不能确认 73"),
]
TERMINALS = {"answer.completed", "answer.refused", "answer.failed", "answer.cancelled"}


def write(output, data):
    output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def request(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    if response.is_error:
        raise RuntimeError(f"{method} {path}: {response.status_code} {response.text}")
    return response.json() if response.content else None


def cli(client, *args):
    result = subprocess.run(
        [sys.executable, "-m", "qa_cli.main", "--base-url", str(client.base_url), "--json", *args],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1", "NO_PROXY": "127.0.0.1,localhost"},
    )
    if result.returncode:
        raise RuntimeError(f"qa {args}: {result.stdout}\n{result.stderr}")
    return json.loads(result.stdout)


@contextmanager
def api(base_env, mode, directory, command=None):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = {**base_env, "QA_PORT": str(port), "QA_RETRIEVAL_MODE": mode}
    url = f"http://127.0.0.1:{port}"
    with (directory / f"{mode}.log").open("w", encoding="utf-8") as log:
        server = subprocess.Popen(
            command or [sys.executable, "-m", "qa_service"],
            env=env,
            cwd=ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=url, timeout=180, trust_env=False) as client:
                for _ in range(100):
                    try:
                        if client.get("/healthz", timeout=1).is_success:
                            break
                    except httpx.TransportError as error:
                        if server.poll() is not None:
                            log_text = (directory / f"{mode}.log").read_text(encoding="utf-8")
                            raise RuntimeError(log_text) from error
                    time.sleep(0.15)
                else:
                    raise RuntimeError(f"{mode} API did not start")
                yield client
        finally:
            if server.poll() is None:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(server.pid), "/T", "/F"],
                        capture_output=True,
                        check=True,
                    )
                else:
                    server.terminate()
                server.wait(timeout=15)


def import_version(client, env, kb, source, directory):
    preview = cli(client, "content", "import-preview", "--kb", kb, "--source", source)
    submitted = cli(
        client,
        "content",
        "import",
        "--kb",
        kb,
        "--source",
        source,
        "--preview-hash",
        preview["preview_hash"],
    )
    with (directory / "worker.log").open("a", encoding="utf-8") as log:
        subprocess.run(
            [sys.executable, "-m", "qa_service.worker", "--once"],
            env=env,
            cwd=ROOT,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=150,
            check=True,
        )
    job = request(client, "GET", f"/v1/jobs/{submitted['job_id']}")
    versions = request(client, "GET", f"/v1/kbs/{kb}/versions")
    if not versions:
        raise RuntimeError(f"Import did not build a version: {job}")
    snapshot = versions[-1]
    assert request(client, "GET", f"/v1/kbs/{kb}")["active_version_id"] == snapshot["version_id"]
    result = {key: preview[key] for key in ("added", "modified", "removed", "conflicts")}
    result.update(
        job=job,
        version=snapshot["version_id"],
        vector=snapshot["vector_index"],
        keyword_index_ref=snapshot["keyword_index_ref"],
        vector_index_ref=snapshot["vector_index_ref"],
        embedding_fingerprint=snapshot["embedding_fingerprint"],
        revisions=snapshot["document_revisions"],
    )
    return result


def search(client, selection, inference, expected_mode, revisions):
    checks = []
    for case_id, question, expected in SEARCH_CASES:
        start = time.monotonic()
        found = request(
            client,
            "POST",
            "/v1/search",
            json={
                "question": question,
                "selection": selection,
                "inference": inference,
                "top_k": 3,
            },
        )
        receipt = found["retrieval_receipt"]
        assert receipt["effective_mode"] == expected_mode
        hits = []
        expected_text = {"K1": "C4 = 60", "K2": "每八度差 12"}.get(case_id, FIXTURES[expected])
        gold = re.sub(r"[\W_]+", "", expected_text).casefold()
        for hit in found["hits"]:
            assert hit["version_id"] == selection["targets"][0]["version_id"]
            hits.append(
                {
                    "file": revisions.get(hit["revision_id"]),
                    "gold_passage": gold in re.sub(r"[\W_]+", "", hit["text"]).casefold(),
                    "locator": hit["locator"],
                    "channels": hit["retrieval_sources"],
                    "chunk_id": hit["chunk_id"],
                    "text": hit["text"],
                }
            )
        rank = next(
            (
                rank
                for rank, hit in enumerate(hits, 1)
                if hit["file"] == expected and hit["gold_passage"]
            ),
            None,
        )
        checks.append(
            {
                "id": case_id,
                "question": question,
                "expected_file": expected,
                "expected_text": expected_text,
                "rank": rank,
                "seconds": round(time.monotonic() - start, 3),
                "config_hash": receipt["config_hash"],
                "hits": hits,
            }
        )
    return checks


def ask(client, session_id, case_id, question, expected):
    start = time.monotonic()
    accepted = request(
        client, "POST", f"/v1/sessions/{session_id}/answers", json={"question": question}
    )
    answer_path = f"/v1/answers/{accepted['answer']['answer_id']}"
    events = []
    streamed_sources = []
    event_name = ""
    with client.stream(
        "GET", f"{answer_path}/events", headers={"Accept": "text/event-stream"}
    ) as stream:
        stream.raise_for_status()
        for line in stream.iter_lines():
            if line.startswith("event: "):
                event_name = line.removeprefix("event: ")
            elif line.startswith("data: "):
                event = json.loads(line.removeprefix("data: "))
                if event_name == "retrieval.completed":
                    streamed_sources = event["data"].get("source_evidence", [])
                content = {}
                if event_name == "citation.ready":
                    citation = event["data"]["citation"]
                    content = {"chunk_id": citation.get("chunk_id") or citation["citation_id"]}
                elif event_name == "answer.delta":
                    content = {
                        "text": event["data"]["text"],
                        "citation_ids": event["data"]["citation_ids"],
                    }
                events.append(
                    {
                        "event": event_name,
                        "seq": event["seq"],
                        "seconds": round(time.monotonic() - start, 3),
                        **content,
                    }
                )
                if event_name in TERMINALS:
                    break
    answer = request(client, "GET", answer_path)
    details = []
    citations = {row["citation_id"]: row for row in answer["citations"]}
    for row in answer.get("source_evidence", []):
        citation = row["citation"]
        citations.setdefault(citation["citation_id"], citation)
    for citation in citations.values():
        detail = request(client, "GET", citation["detail_path"])
        markdown = (
            client.get(detail["document_markdown_path"])
            if detail.get("document_markdown_path")
            else None
        )
        details.append(
            {
                "citation_id": citation["citation_id"],
                "quote": citation["quote"],
                "revision_id": citation["revision_id"],
                "version_id": citation["version_id"],
                "identity_verified": detail["citation"] == citation,
                "locator": citation["locator"],
                "title": detail["document_title"],
                "context_status": (detail.get("context") or {}).get("status"),
                "markdown_status": markdown.status_code if markdown is not None else None,
                "quote_in_markdown": citation["quote"] in markdown.text
                if markdown is not None
                else None,
            }
        )
    return {
        "id": case_id,
        "question": question,
        "expected": expected,
        "session_id": session_id,
        "answer_id": answer["answer_id"],
        "status": answer["status"],
        "mode": answer.get("answer_mode"),
        "error": answer.get("error_code"),
        "refusal": answer.get("refusal_reason"),
        "coverage_note": answer.get("coverage_note"),
        "text": answer["text"],
        "points": answer.get("answer_points", []),
        "citation_ids": [citation["citation_id"] for citation in answer["citations"]],
        "streamed_source_count": len(streamed_sources),
        "details": details,
        "events": events,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--context", type=int, default=4096)
    parser.add_argument("--case", action="append", choices=[case[0] for case in ANSWER_CASES])
    args = parser.parse_args()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="qa-course-") as tmp:
        directory = Path(tmp)
        corpus = directory / "music"
        corpus.mkdir()
        for name in FIXTURES:
            shutil.copyfile(ROOT / "初始语料库" / "music" / name, corpus / name)
        env = {key: value for key, value in os.environ.items() if not key.startswith("QA_")}
        env.update(
            PYTHONUTF8="1",
            QA_MODE="operational",
            QA_HOST="127.0.0.1",
            QA_DATA_DIR=str(directory / "data"),
            QA_CHUNK_TARGET_TOKENS="120",
            QA_CHUNK_OVERLAP_TOKENS="20",
            QA_SOURCE_ROOTS=json.dumps({"course": str(corpus)}),
            QA_RUNTIME_TARGETS='[{"target_id":"ollama","kind":"ollama"}]',
            QA_RUNTIME_ENDPOINTS='{"ollama":"http://127.0.0.1:11434"}',
            QA_VECTOR_DIMENSION="1024",
            QA_GENERATION_CONTEXT_TOKENS=str(args.context),
            QA_RETRIEVAL_MODE="fusion",
        )
        subprocess.run([sys.executable, "-m", "qa_service.migrate"], cwd=ROOT, env=env, check=True)
        with httpx.Client(base_url="http://127.0.0.1:11434", trust_env=False) as ollama:
            runtime = request(ollama, "GET", "/api/version")
        evidence = {
            "python": sys.version.split()[0],
            "ollama": runtime["version"],
            "settings": {
                "chunk_target": 120,
                "chunk_overlap": 20,
                "context": args.context,
                "dimension": 1024,
            },
            "fixtures": {
                name: {
                    "sha256": hashlib.sha256((corpus / name).read_bytes()).hexdigest(),
                    "gold_passage": passage,
                }
                for name, passage in FIXTURES.items()
            },
        }
        with api(env, "fusion", directory) as client:
            request(client, "POST", "/v1/models/discovery", json={"target_ids": ["ollama"]})
            catalog = request(client, "GET", "/v1/models")["items"]
            roles = {}
            for role, tag in (("generator", "qwen3:8b"), ("embedder", "bge-m3:latest")):
                model = next(row for row in catalog if row["exact_tag"] == tag)
                roles[role] = {
                    key: model[key]
                    for key in (
                        "model_id",
                        "exact_tag",
                        "digest",
                        "identity_status",
                        "runtime_target_id",
                    )
                }
            profile = request(
                client,
                "POST",
                "/v1/inference-profiles",
                json={"roles": roles, "policy_default": "local_only"},
            )
            inference = {"profile_id": profile["profile_id"], "policy": "local_only"}
            kb = cli(client, "kb", "create", "--name", "课程乐理验收")["kb_id"]
            source = request(
                client,
                "POST",
                f"/v1/kbs/{kb}/sources",
                json={
                    "kind": "local_root",
                    "root_id": "course",
                    "display_name": "课程语料",
                    "source_id": "course_music",
                    "kb_id": kb,
                    "revision": "initial",
                },
            )
            evidence.update(models=roles, kb_id=kb)
            original = import_version(client, env, kb, source["source_id"], directory)
            evidence["original_import"] = original
            assert original["vector"] == "present"
            documents = request(client, "GET", f"/v1/kbs/{kb}/documents")
            if isinstance(documents, dict):
                documents = documents["items"]
            revisions = {}
            for doc in documents:
                document_id = doc["document_id"]
                detail = request(client, "GET", f"/v1/documents/{document_id}")["revision"]
                assert detail["revision_id"] == original["revisions"][document_id]
                revisions[detail["revision_id"]] = detail["relative_path"]
            evidence["original_files_by_revision"] = revisions
            selection = {
                "mode": "explicit",
                "targets": [{"kb_id": kb, "version_id": original["version"]}],
            }
            evidence["retrieval"] = {}
            evidence["retrieval"]["fusion"] = search(
                client, selection, inference, "fusion", revisions
            )
            for mode in ("keyword", "vector"):
                with api(env, mode, directory) as other:
                    evidence["retrieval"][mode] = search(
                        other, selection, inference, mode, revisions
                    )
            evidence["answers"] = []
            write(output, evidence)

            def new_session():
                session = request(
                    client,
                    "POST",
                    "/v1/sessions",
                    json={"selection": selection, "inference": inference},
                )
                return session["session_id"]

            conversation = new_session()
            for case_id, question, expected in ANSWER_CASES:
                if args.case and case_id not in args.case:
                    continue
                session_id = conversation if case_id in {"A1", "A2", "A3"} else new_session()
                outcome = ask(client, session_id, case_id, question, expected)
                evidence["answers"].append(outcome)
                print(case_id, outcome["status"], outcome["mode"], flush=True)
                write(output, evidence)
            route = next(iter(FIXTURES))
            with (corpus / route).open("a", encoding="utf-8") as file:
                file.write("\n\n## 本轮增量探针\n\n同步探针 朔弦四十七。\n")
            updated = import_version(client, env, kb, source["source_id"], directory)
            evidence["updated_import"] = updated
            evidence["unchanged_revision_count"] = sum(
                updated["revisions"].get(doc) == rev for doc, rev in original["revisions"].items()
            )
            evidence["qa_receipt"] = cli(
                client,
                "content",
                "put-qa",
                "--kb",
                kb,
                "--question",
                "本轮验收口令是什么？",
                "--answer",
                "流苏青八十九。",
            )
            evidence["issue_summary"] = request(client, "GET", "/v1/issues")
            write(output, evidence)


if __name__ == "__main__":
    main()
