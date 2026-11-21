"""Evaluate sequential follow-ups against the standard API and real local models."""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from item5_evaluate import IDENTITY_FIELDS, SMOKE, assess
from live_probe import ANSWER_CASES, FIXTURES, ROOT, api, ask, cli, import_version, request, write

HOLDOUT = Path(__file__).resolve().parent.parent / "item4_holdout.json"


def case(case_id, question, value, quote, source):
    return dict(id=case_id, question=question, required=[value], quotes=[quote], sources=[source])


def suites(holdout):
    music = "01_乐理基础.md"
    smoke = [
        SMOKE[0],
        case("A2", ANSWER_CASES[1][1], "12", "每八度差 12", music),
        {**SMOKE[1], "id": "A3", "question": ANSWER_CASES[2][1]},
    ]
    groups = []
    for number, (source, seed, turns) in enumerate(holdout["groups"], start=1):
        groups.append([
            dict(id=f"H{number:02d}-1", question=seed),
            *[
                case(f"H{number:02d}-{index}", question, value, quote, *(override or [source]))
                for index, (question, value, quote, *override) in enumerate(turns, start=2)
            ],
        ])
    for number, (seed, turns) in enumerate(holdout["negative_groups"], start=1):
        groups.append([
            *([dict(id=f"N{number}-1", question=seed)] if seed else []),
            *[
                dict(id=f"N{number}-{index}", question=question, required=[], expected=expected)
                for index, (question, expected) in enumerate(turns, start=2)
            ],
        ])
    assert sum(bool(turn.get("required")) for group in groups for turn in group) == 20
    assert sum(turn.get("required") == [] for group in groups for turn in group) == 4
    return {"smoke": [smoke], "holdout": groups}


def run(args):
    holdout = json.loads(HOLDOUT.read_text(encoding="utf-8"))
    results = dict(
        holdout_sha256=hashlib.sha256(HOLDOUT.read_bytes()).hexdigest(),
        rewriter_enabled=not args.no_rewriter, models={}, snapshots={}, results={}, summary={},
    )
    with tempfile.TemporaryDirectory(prefix="course-item4-") as temporary:
        directory = Path(temporary)
        roots = {suite: directory / suite for suite in ("smoke", "holdout")}
        for root in roots.values():
            root.mkdir()
        for name in FIXTURES:
            shutil.copyfile(ROOT / "初始语料库" / "music" / name, roots["smoke"] / name)
        for name, content in holdout["corpus"].items():
            (roots["holdout"] / name).write_text(content, encoding="utf-8")
        env = {key: value for key, value in os.environ.items() if not key.startswith("QA_")}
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
            QA_SOURCE_ROOTS=json.dumps({suite: str(root) for suite, root in roots.items()}),
            QA_DEBUG_TRACE="local",
            QA_TRACE_LAUNCH_ID="item4-evaluate",
        )
        subprocess.run([sys.executable, "-m", "qa_service.migrate"], cwd=ROOT, env=env, check=True)
        with api(env, "fusion", directory) as client:
            request(client, "POST", "/v1/models/discovery", json={"target_ids": []})
            catalog = request(client, "GET", "/v1/models")["items"]
            models = {
                row["exact_tag"]: {key: row[key] for key in IDENTITY_FIELDS}
                for row in catalog
            }
            results["models"] = models
            local = models["qwen3:8b"]
            roles = dict(generator=local, support_checker=local, token_counter=local,
                         embedder=models["bge-m3:latest"])
            if not args.no_rewriter:
                roles["rewriter"] = local
            profile = request(client, "POST", "/v1/inference-profiles", json={
                "roles": roles, "policy_default": "local_only",
                "rewriter_enabled": not args.no_rewriter,
            })
            for suite, groups in suites(holdout).items():
                if args.suite not in ("all", suite):
                    continue
                kb = cli(client, "kb", "create", "--name", f"Item 4 {suite}")["kb_id"]
                source = request(client, "POST", f"/v1/kbs/{kb}/sources", json={
                    "kind": "local_root", "root_id": suite, "display_name": suite,
                    "source_id": f"item4_{suite}", "kb_id": kb, "revision": "initial",
                })
                snapshot = import_version(client, env, kb, source["source_id"], directory)
                assert snapshot["vector"] == "present", snapshot
                version = snapshot["version"]
                results["snapshots"][suite] = version
                selection = {"mode": "explicit", "targets": [{"kb_id": kb, "version_id": version}]}

                def evaluate(group, *, selection=selection, version=version, suite=suite):
                    session = request(client, "POST", "/v1/sessions", json={
                        "selection": selection,
                        "inference": {"profile_id": profile["profile_id"], "policy": "local_only"},
                    })["session_id"]
                    rows = []
                    for turn in group:
                        row = ask(
                            client, session, turn["id"], turn["question"], turn.get("required")
                        )
                        if "required" in turn:
                            assess(turn, row, version)
                            if turn.get("expected"):
                                clarified = row["refusal"] == "needs_clarification"
                                row["passed"] &= clarified == (turn["expected"] == "clarify")
                            elif row["passed"]:
                                events = [event["event"] for event in row["events"]]
                                row["passed"] &= (
                                    "citation.ready" in events and "answer.delta" in events
                                    and events.index("citation.ready")
                                    < events.index("answer.delta")
                                    and events[-1] == "answer.completed"
                                )
                        with closing(sqlite3.connect(directory / "data" / "qa.sqlite3")) as db:
                            trace = db.execute(
                                "SELECT payload_path FROM answer_traces"
                                " WHERE answer_id = ? AND stage = 'query.rewrite'",
                                (row["answer_id"],),
                            ).fetchone()
                        if trace and trace[0]:
                            payload = (directory / "data" / trace[0]).read_text(encoding="utf-8")
                            record = json.loads(payload)
                            row["rewrite"] = {**record["details"], **record["payload"]}
                        rows.append(row)
                        print(suite, row["id"], row.get("passed", "seed"), row["status"],
                              row["refusal"], row["text"].strip(), flush=True)
                    return rows

                rows = results["results"][suite] = []
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    for group in pool.map(evaluate, groups):
                        rows.extend(group)
                        write(args.output, results)
                positives = [row for row in rows if row["expected"]]
                negatives = [row for row in rows if row["expected"] == []]
                results["summary"][suite] = dict(
                    answerable_passed=sum(row["passed"] for row in positives),
                    answerable_count=len(positives),
                    negative_passed=sum(row["passed"] for row in negatives),
                    negative_count=len(negatives),
                    invalid_citation_cases=sum(not row.get("citation_valid", True) for row in rows),
                )
                write(args.output, results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["smoke", "holdout", "all"], default="all")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--no-rewriter", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    run(args)
