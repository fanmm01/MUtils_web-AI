"""Compare passage retrieval and verify cited SSE output through the standard API."""

import argparse
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from item5_evaluate import HOLDOUT, IDENTITY_FIELDS, SMOKE, assess, normalized, profile
from live_probe import FIXTURES, ROOT, SEARCH_CASES, api, ask, cli, import_version, request, write

from qa_contracts.retrieval_text import CONTEXTUAL_KEYWORD_PROFILE

LEGACY_PROFILE = "zh-bm25-v1"
MODES = ("keyword", "vector", "fusion", "fusion_rerank")
MUSIC_PARAPHRASES = [
    {
        "id": "K7", "kind": "paraphrase",
        "question": "把两个音的上下位置互换后，原来的和新形成的音程级数加起来是多少？",
        "sources": ["01_乐理基础.md"], "quotes": ["音程转位后度数相加 = 9"],
    },
    {
        "id": "K8", "kind": "paraphrase",
        "question": "让两个相邻的音高速来回切换时，通常先从较高的还是较低的那个音开始？",
        "sources": ["04_转音设计指南.md"], "quotes": ["通常从上方音开始"],
    },
    {
        "id": "K9", "kind": "paraphrase",
        "question": "想写一段 C 大调的老派蓝调摇滚，词典里的怀旧四和弦按先后是哪几个？",
        "sources": ["08_和弦进行词典.md"], "quotes": ["C – Am – F – G"],
    },
]


def prepare(client, env, suite, directory):
    kb_id = cli(client, "kb", "create", "--name", f"Item 6 {suite}")["kb_id"]
    source = request(
        client, "POST", f"/v1/kbs/{kb_id}/sources",
        json={
            "kind": "local_root", "root_id": suite, "display_name": suite,
            "source_id": f"item6_{suite}", "kb_id": kb_id, "revision": "initial",
        },
    )
    snapshot = import_version(client, env, kb_id, source["source_id"], directory)
    assert snapshot["vector"] == "present"
    documents = request(client, "GET", f"/v1/kbs/{kb_id}/documents")
    if isinstance(documents, dict):
        documents = documents["items"]
    revisions = {}
    for row in documents:
        document_id = row["document_id"]
        revision = request(client, "GET", f"/v1/documents/{document_id}")["revision"]
        assert revision["revision_id"] == snapshot["revisions"][document_id]
        revisions[revision["revision_id"]] = revision["relative_path"]
    selection = {
        "mode": "explicit",
        "targets": [{"kb_id": kb_id, "version_id": snapshot["version"]}],
    }
    return snapshot, selection, revisions


def search_cases(client, selection, inference, revisions, mode, index_profile, cases):
    rows = []
    for case in cases:
        start = time.monotonic()
        result = request(
            client, "POST", "/v1/search",
            json={
                "question": case["question"], "selection": selection,
                "inference": inference, "top_k": 3,
            },
        )
        seconds = round(time.monotonic() - start, 3)
        receipt = result["retrieval_receipt"]
        assert receipt["effective_mode"] == mode
        assert receipt["config"]["keyword_profile"] == index_profile
        hits = []
        for hit in result["hits"]:
            assert hit["version_id"] == selection["targets"][0]["version_id"]
            hits.append({
                "file": revisions[hit["revision_id"]], "chunk_id": hit["chunk_id"],
                "locator": hit["locator"], "channels": hit["retrieval_sources"],
                "text": hit["text"],
            })
        ranks = [
            next((rank for rank, hit in enumerate(hits, 1)
                  if hit["file"] in case["sources"]
                  and normalized(quote) in normalized(hit["text"])), None)
            for quote in case["quotes"]
        ]
        rows.append({
            **case, "evidence_ranks": ranks,
            "rank": max(ranks) if all(ranks) else None,
            "file_hit": any(hit["file"] in case["sources"] for hit in hits),
            "seconds": seconds, "receipt": receipt, "hits": hits,
        })
    return rows


def summarize_retrieval(rows):
    count = len(rows)
    return {
        "cases": count,
        "file_top3": sum(row["file_hit"] for row in rows),
        "passage_top1": sum(row["rank"] == 1 for row in rows),
        "passage_top3": sum(row["rank"] is not None for row in rows),
        "mrr_at_3": round(sum(1 / row["rank"] for row in rows if row["rank"]) / count, 3),
        "median_seconds": round(statistics.median(row["seconds"] for row in rows), 3),
    }


def verify_stream(result):
    ready = set()
    deltas = []
    ordered = True
    for event in result["events"]:
        if event["event"] == "citation.ready":
            ready.add(event["chunk_id"])
        if event["event"] == "answer.delta":
            ordered &= bool(event["citation_ids"]) and set(event["citation_ids"]) <= ready
            deltas.append(event)
    terminal = result["events"][-1]
    valid = (
        ordered
        and terminal["event"] == ("answer.completed" if deltas else "answer.refused")
        and "".join(event["text"] for event in deltas) == result["text"]
    )
    return {
        "valid": valid, "delta_count": len(deltas),
        "first_delta_seconds": deltas[0]["seconds"] if deltas else None,
        "last_delta_seconds": deltas[-1]["seconds"] if deltas else None,
        "terminal_seconds": terminal["seconds"],
    }


def run(args):
    holdout = json.loads(HOLDOUT.read_text(encoding="utf-8"))
    retrieval = {
        "music": [
            {
                "id": key, "question": question, "sources": [source],
                "kind": "direct" if i % 2 == 0 else "paraphrase",
                "quotes": [{"K1": "C4 = 60", "K2": "每八度差 12"}.get(key, FIXTURES[source])],
            }
            for i, (key, question, source) in enumerate(SEARCH_CASES)
        ] + MUSIC_PARAPHRASES,
        "holdout": [row for row in holdout["cases"] if row["required"]],
    }
    answers = {"music": SMOKE, "holdout": holdout["cases"]}
    with httpx.Client(base_url="http://127.0.0.1:11434", trust_env=False) as ollama:
        version = request(ollama, "GET", "/api/version")["version"]
    with tempfile.TemporaryDirectory(prefix="course-item6-") as temporary:
        directory = Path(temporary)
        music, examples = directory / "music", directory / "holdout"
        music.mkdir()
        examples.mkdir()
        for name in FIXTURES:
            shutil.copyfile(ROOT / "初始语料库" / "music" / name, music / name)
        for name, text in holdout["corpus"].items():
            (examples / name).write_text(text, encoding="utf-8")
        env = {name: value for name, value in os.environ.items() if not name.startswith("QA_")}
        env.update(
            PYTHONUTF8="1", QA_MODE="operational", QA_HOST="127.0.0.1",
            QA_CHUNK_TARGET_TOKENS="120", QA_CHUNK_OVERLAP_TOKENS="20",
            QA_VECTOR_DIMENSION="1024", QA_GENERATION_CONTEXT_TOKENS="4096",
            QA_RUNTIME_TARGETS='[{"target_id":"ollama","kind":"ollama"}]',
            QA_RUNTIME_ENDPOINTS='{"ollama":"http://127.0.0.1:11434"}',
            QA_SOURCE_ROOTS=json.dumps({"music": str(music), "holdout": str(examples)}),
        )
        evidence = {
            "python": sys.version.split()[0], "ollama": version,
            "settings": {
                "chunk_target": 120, "chunk_overlap": 20, "dimension": 1024, "context": 4096,
            },
            "corpus_sha256": {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in [*sorted(music.iterdir()), *sorted(examples.iterdir())]
            },
            "retrieval": {}, "answers": {},
        }
        for number, index_profile in enumerate((LEGACY_PROFILE, CONTEXTUAL_KEYWORD_PROFILE), 1):
            env.update(QA_DATA_DIR=str(directory / f"v{number}"), QA_KEYWORD_PROFILE=index_profile)
            subprocess.run(
                [sys.executable, "-m", "qa_service.migrate"], cwd=ROOT, env=env, check=True,
            )
            run_data = {"snapshots": {}, "modes": {}}
            evidence["retrieval"][index_profile] = run_data
            with api(env, "fusion", directory) as client:
                request(client, "POST", "/v1/models/discovery", json={"target_ids": ["ollama"]})
                catalog = request(client, "GET", "/v1/models")["items"]
                models = {
                    item["exact_tag"]: {key: item[key] for key in IDENTITY_FIELDS}
                    for item in catalog
                }
                evidence["models"] = models
                inference = profile(client, models["qwen3:8b"], models, False, rerank=True)
                prepared = {
                    suite: prepare(client, env, suite, directory) for suite in retrieval
                }
                for suite, (snapshot, _, _) in prepared.items():
                    run_data["snapshots"][suite] = snapshot
            # Serve legacy snapshots with the current settings to verify pinned reads.
            current_env = {**env, "QA_KEYWORD_PROFILE": CONTEXTUAL_KEYWORD_PROFILE}
            for mode in MODES:
                with api(current_env, mode, directory) as client:
                    groups = {}
                    for suite, (_, selection, revisions) in prepared.items():
                        rows = search_cases(
                            client, selection, inference, revisions, mode, index_profile,
                            retrieval[suite],
                        )
                        groups[suite] = {"cases": rows, "summary": summarize_retrieval(rows)}
                    run_data["modes"][mode] = groups
                    write(args.output, evidence)
                    summaries = {suite: group["summary"] for suite, group in groups.items()}
                    print(index_profile, mode, summaries, flush=True)
            if args.retrieval_only or index_profile == LEGACY_PROFILE:
                continue
            with api(current_env, "auto", directory) as client:
                answer_inference = profile(client, models["qwen3:8b"], models, False)
                for suite, cases in answers.items():
                    snapshot, selection, _ = prepared[suite]

                    def evaluate(
                        case, *, selection=selection, version=snapshot["version"],
                        inference=answer_inference,
                    ):
                        session = request(
                            client, "POST", "/v1/sessions",
                            json={"selection": selection, "inference": inference},
                        )
                        result = ask(
                            client, session["session_id"], case["id"], case["question"], "",
                        )
                        assess(case, result, version)
                        result["stream"] = verify_stream(result)
                        return result

                    evidence["answers"][suite] = []
                    with ThreadPoolExecutor(max_workers=args.workers) as workers:
                        for result in workers.map(evaluate, cases):
                            evidence["answers"][suite].append(result)
                            write(args.output, evidence)
                            print(
                                suite, result["id"], result["passed"], result["stream"],
                                flush=True,
                            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--retrieval-only", action="store_true")
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    run(args)


if __name__ == "__main__":
    main()
