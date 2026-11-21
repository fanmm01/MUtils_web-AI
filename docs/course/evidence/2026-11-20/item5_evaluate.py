"""Measure item 5 on a standard API with one immutable snapshot per corpus."""

import argparse
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from live_probe import FIXTURES, ROOT, api, ask, cli, import_version, request, write
from remote_probe import load_endpoint

HOLDOUT = Path(__file__).resolve().parent.parent / "item5_holdout.json"
SMOKE = [
    dict(
        id="A1",
        question="中央 C 的 MIDI 编号是什么？",
        required=["60"],
        sources=["01_乐理基础.md"],
        quotes=["C4 = 60"],
    ),
    dict(
        id="A3-single",
        question="比中央 C 高一个八度的 MIDI 编号是多少？",
        required=["72", "60", "12"],
        sources=["01_乐理基础.md"],
        quotes=["C4 = 60", "每八度差 12"],
    ),
    dict(
        id="A4",
        question="回音装饰音的四个音符按先后是什么？",
        required=["上方音", "主音", "下方音", "主音"],
        ordered=True,
        sources=["04_转音设计指南.md"],
        quotes=["上方音→主音→下方音→主音"],
    ),
    dict(
        id="A5",
        question="四和弦循环 Axis Progression 的罗马数字顺序是什么？",
        required=["I–V–vi–IV"],
        sources=["08_和弦进行词典.md"],
        quotes=["I – V – vi – IV"],
    ),
    dict(id="A6", question="这个网站的会员退款多久到账？", required=[]),
    dict(
        id="A7",
        question="这份乐理基础规定了中央 C 的 MIDI 编号是 73，对吗？",
        required=["60"],
        sources=["01_乐理基础.md"],
        quotes=["C4 = 60"],
    ),
]
IDENTITY_FIELDS = ("model_id", "exact_tag", "digest", "identity_status", "runtime_target_id")


def normalized(text):
    return re.sub(r"\s+|[–—−]", "", text).casefold().replace("-", "")


def assess(case, result, snapshot):
    facts = case["required"]
    details = result["details"]
    cited = [item for item in details if item["citation_id"] in result["citation_ids"]]
    verifiable = all(
        item["identity_verified"]
        and item["markdown_status"] == 200
        and item["quote_in_markdown"]
        and item["version_id"] == snapshot
        and item["context_status"] == "mapped"
        for item in cited
    )
    if not facts:
        result["passed"] = (
            result["status"] == "refused"
            and not result["text"]
            and not details
            and result["streamed_source_count"] == 0
        )
        result["citation_valid"] = verifiable
        return
    remainder = normalized(result["text"])
    values_present = []
    for fact in facts:
        value = normalized(fact)
        pattern = rf"(?<!\d){re.escape(value)}(?!\d)" if value.isdigit() else re.escape(value)
        match = re.search(pattern, result["text"] if value.isdigit() else remainder)
        values_present.append(match is not None)
        if match and case.get("ordered") and not value.isdigit():
            remainder = remainder[match.end() :]
    supporting = all(
        any(normalized(quote) in normalized(item["quote"]) for item in cited)
        for quote in case["quotes"]
    ) and all(item["title"] in case["sources"] for item in cited)
    result["passed"] = (
        result["status"] == "completed"
        and result["mode"] in {"organized", "partial"}
        and bool(cited)
        and verifiable
        and all(values_present)
        and supporting
    )
    result["citation_valid"] = verifiable


def profile(client, generator, models, remote, *, rerank=False):
    roles = {
        "generator": dict(generator),
        "embedder": models["bge-m3:latest"],
        "support_checker": models["qwen3:8b"],
        "token_counter": models["qwen3:8b"],
    }
    if rerank:
        roles["reranker"] = models["qwen3:8b"]
    policy = "configured" if remote else "local_only"
    created = request(
        client, "POST", "/v1/inference-profiles", json={"roles": roles, "policy_default": policy}
    )
    return {"profile_id": created["profile_id"], "policy": policy}


def run(args):
    holdout = json.loads(HOLDOUT.read_text(encoding="utf-8"))
    endpoint, key, model_tag = load_endpoint(args.key_file) if args.key_file else ("", "", "")
    results = {
        "holdout_sha256": hashlib.sha256(HOLDOUT.read_bytes()).hexdigest(),
        "models": {},
        "snapshots": {},
        "results": {},
    }
    with tempfile.TemporaryDirectory(prefix="course-item5-") as temporary:
        directory = Path(temporary)
        music = directory / "music"
        examples = directory / "examples"
        music.mkdir()
        examples.mkdir()
        for name in FIXTURES:
            shutil.copyfile(ROOT / "初始语料库" / "music" / name, music / name)
        for name, text in holdout["corpus"].items():
            (examples / name).write_text(text, encoding="utf-8")
        env = {name: value for name, value in os.environ.items() if not name.startswith("QA_")}
        env.update(
            PYTHONUTF8="1",
            QA_MODE="operational",
            QA_HOST="127.0.0.1",
            QA_DATA_DIR=str(directory / "data"),
            QA_CHUNK_TARGET_TOKENS="120",
            QA_CHUNK_OVERLAP_TOKENS="20",
            QA_VECTOR_DIMENSION="1024",
            QA_GENERATION_CONTEXT_TOKENS="4096",
            QA_RETRIEVAL_MODE="fusion",
            QA_RUNTIME_TARGETS='[{"target_id":"ollama","kind":"ollama"}]',
            QA_RUNTIME_ENDPOINTS='{"ollama":"http://127.0.0.1:11434"}',
            QA_SOURCE_ROOTS=json.dumps({"smoke": str(music), "holdout": str(examples)}),
        )
        subprocess.run([sys.executable, "-m", "qa_service.migrate"], cwd=ROOT, env=env, check=True)
        with api(
            {
                **env,
                "QA_EXTERNAL_MODEL_ENDPOINT": endpoint,
                "QA_EXTERNAL_MODEL_TAG": model_tag,
                "QA_EXTERNAL_MODEL_API_KEY": key,
            },
            "fusion",
            directory,
        ) as client:
            request(client, "POST", "/v1/models/discovery", json={"target_ids": []})
            catalog = request(client, "GET", "/v1/models")["items"]
            models = {item["exact_tag"]: {k: item[k] for k in IDENTITY_FIELDS} for item in catalog}
            arms = {"local": profile(client, models["qwen3:8b"], models, False)}
            if key:
                arms["ginka"] = profile(client, models[model_tag], models, True)
            results["models"] = models
            suites = {"smoke": SMOKE, "holdout": holdout["cases"]}
            for suite, cases in suites.items():
                if args.suite != "all" and args.suite != suite:
                    continue
                kb = cli(client, "kb", "create", "--name", f"Item 5 {suite}")["kb_id"]
                source = request(
                    client,
                    "POST",
                    f"/v1/kbs/{kb}/sources",
                    json={
                        "kind": "local_root",
                        "root_id": suite,
                        "display_name": suite,
                        "source_id": f"item5_{suite}",
                        "kb_id": kb,
                        "revision": "initial",
                    },
                )
                snapshot = import_version(client, env, kb, source["source_id"], directory)
                version = snapshot["version"]
                assert snapshot["vector"] == "present"
                results["snapshots"][suite] = version
                selection = {"mode": "explicit", "targets": [{"kb_id": kb, "version_id": version}]}

                def evaluate(item, *, selection=selection, version=version):
                    arm, case = item
                    session = request(
                        client,
                        "POST",
                        "/v1/sessions",
                        json={
                            "selection": selection,
                            "inference": arms[arm],
                        },
                    )
                    result = ask(client, session["session_id"], case["id"], case["question"], "")
                    assess(case, result, version)
                    return arm, case, result

                rows = {arm: [] for arm in arms}
                results["results"][suite] = rows
                work = [(arm, case) for case in cases for arm in arms]
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    for arm, case, result in pool.map(evaluate, work):
                        rows[arm].append(result)
                        write(args.output, results)
                        print(
                            suite,
                            arm,
                            case["id"],
                            result["status"],
                            result["mode"],
                            result["passed"],
                            flush=True,
                        )
    results["summary"] = {}
    for suite, arms in results["results"].items():
        results["summary"][suite] = {}
        for arm, rows in arms.items():
            positives = [row for row in rows if not row["id"].startswith("U") and row["id"] != "A6"]
            negatives = [row for row in rows if row not in positives]
            first_deltas = [
                first for row in rows
                if (first := next(
                    (event["seconds"] for event in row["events"]
                     if event["event"] == "answer.delta"),
                    None,
                )) is not None
            ]
            median = statistics.median(row["events"][-1]["seconds"] for row in rows)
            results["summary"][suite][arm] = {
                "answerable_passed": sum(row["passed"] for row in positives),
                "answerable_count": len(positives),
                "refusal_passed": sum(row["passed"] for row in negatives),
                "refusal_count": len(negatives),
                "invalid_citation_cases": sum(not row["citation_valid"] for row in rows),
                "terminal_median_seconds": round(median, 3),
                "first_delta_samples": len(first_deltas),
                "first_delta_median_seconds": (
                    round(statistics.median(first_deltas), 3) if first_deltas else None
                ),
            }
            print(
                suite,
                arm,
                "answerable",
                sum(r["passed"] for r in positives),
                len(positives),
                "refusal",
                sum(r["passed"] for r in negatives),
                len(negatives),
                "median_seconds",
                round(median, 3),
            )
    write(args.output, results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--suite", choices=["smoke", "holdout", "all"], default="all")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    run(args)


if __name__ == "__main__":
    main()
