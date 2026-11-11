"""A2 R4 arm collection: four service-level retrieval modes on ONE snapshot.

Each arm is a separate service instance started with its own
``QA_RETRIEVAL_MODE``; the corpus, manifest, cases, qrels and the immutable
``version_id`` are identical. A1's server computes the receipt; A2 records what
was actually served and refuses to write an arm whose observable facts
contradict it.

Run with ``--out artifacts/evaluation/arms``. No network, no model download:
the embedder/generator transports are the deterministic fakes A1 uses in its
own integration tests.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from qa_infrastructure.sqlite import SQLiteStore  # noqa: E402
from qa_service.app import create_app  # noqa: E402
from qa_service.models import build_model_runtime  # noqa: E402
from qa_service.settings import (  # noqa: E402
    ChunkingSettings,
    Settings,
    VectorSettings,
)

MODES = ("keyword", "vector", "fusion", "fusion_rerank")
DIMENSION = 8
EMBED_DIGEST = "sha256:" + "a" * 64
GENERATE_DIGEST = "sha256:" + "b" * 64


class FakeTransport:
    """Deterministic local transport: no Ollama, no downloads."""

    def __init__(self) -> None:
        self.get_responses: dict[str, object] = {
            "http://127.0.0.1:11434/api/version": {"version": "0.17.5"},
            "http://127.0.0.1:11434/api/tags": {
                "models": [
                    {"name": "bge-m3:latest", "digest": EMBED_DIGEST},
                    {"name": "qwen3:8b", "digest": GENERATE_DIGEST},
                ]
            },
        }
        self.post_calls: list[tuple[str, dict]] = []

    async def get(self, url: str):
        from qa_contracts.errors import ProviderUnavailable

        if url not in self.get_responses:
            raise ProviderUnavailable("unrecorded fake request")
        return self.get_responses[url]

    async def post_json(self, url: str, body: dict):
        self.post_calls.append((url, dict(body)))
        if url.endswith("/api/embed"):
            import hashlib
            import math

            vectors = []
            for text in body.get("input", []):
                digest = hashlib.sha256(text.encode("utf-8")).digest()
                raw = [digest[index] / 255.0 + 0.01 for index in range(DIMENSION)]
                norm = math.sqrt(sum(value * value for value in raw))
                vectors.append([value / norm for value in raw])
            return {"embeddings": vectors}
        return {"details": {"family": "bert"}, "license": "MIT", "digest": EMBED_DIGEST}

    async def _stream(self, url: str, body: dict):
        yield {"response": "", "done": True}

    def stream_json(self, url: str, body: dict):
        return self._stream(url, body)


def _settings(data_dir: Path, mode: str) -> Settings:
    return Settings(
        mode="operational",
        data_dir=data_dir,
        retrieval_mode=mode,
        runtime_targets=[{"target_id": "ollama-local", "kind": "ollama", "display_name": "local"}],
        runtime_endpoints={"ollama-local": "http://127.0.0.1:11434"},
        chunking=ChunkingSettings(target_tokens=120, overlap_tokens=20),
        vector=VectorSettings(dimension=DIMENSION, profile_key="bge-m3-v1"),
    )


#: Multiple documents so each mode can actually observe different chunks. The
#: keyword arm matches on literal terms; the vector arm matches on the fake
#: embedder's direction, which is derived from the whole chunk text.
DOCUMENTS: tuple[tuple[str, str], ...] = (
    ("安装", "安装步骤：运行安装程序。安装完成后重启服务。"),
    ("备份", "升级前请先备份配置文件，备份目录位于安装目录的 backup 子目录。"),
    ("回滚", "若升级失败，可使用 rollback 命令恢复到上一个已发布的版本。"),
    ("权限", "管理员账户才能执行发布与回滚，普通成员只能检索。"),
    ("日志", "服务日志位于 logs 目录，排查问题时请先在日志中搜索错误码。"),
    ("配额", "单个知识库的存储配额由管理员在配置文件中设定。"),
    ("导出", "知识库内容可按版本导出为归档包，导出不会修改任何活动版本。"),
    ("索引", "索引重建耗时与文档数量成正比，建议在低峰期执行。"),
)

#: One question per document; each is answerable only from its own chunk, so the
#: four modes cannot all return the identical single hit set.
QUESTIONS: tuple[tuple[str, str, str], ...] = (
    ("q_install", "安装步骤是什么", "安装"),
    ("q_backup", "升级前要备份什么", "备份"),
    ("q_rollback", "升级失败怎么回滚", "回滚"),
    ("q_permission", "谁可以执行发布和回滚", "权限"),
    ("q_log", "排查问题先看哪里", "日志"),
)


def _publish(client: TestClient) -> dict:
    """Build and publish ONE snapshot; every arm pins this same version."""
    profile = client.post(
        "/v1/inference-profiles",
        json={
            "roles": {
                "embedder": {
                    "model_id": "ollama-local:bge-m3:latest",
                    "exact_tag": "bge-m3:latest",
                    "digest": EMBED_DIGEST,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                },
                "reranker": {
                    "model_id": "ollama-local:bge-m3:latest",
                    "exact_tag": "bge-m3:latest",
                    "digest": EMBED_DIGEST,
                    "identity_status": "resolved",
                    "runtime_target_id": "ollama-local",
                },
            },
            "policy_default": "local_only",
        },
    )
    assert profile.status_code == 201, profile.text
    kb = client.post(
        "/v1/kbs",
        json={
            "name": "运维手册",
            "description": "安装、备份、回滚、权限与日志",
            "domain_tags": ["安装", "备份", "回滚", "权限", "日志"],
            "routing_examples": [question for _, question, _ in QUESTIONS],
        },
    ).json()
    for title, text in DOCUMENTS:
        doc = client.post(
            f"/v1/kbs/{kb['kb_id']}/documents",
            json={"kb_id": kb["kb_id"], "title": title, "text": text},
        )
        assert doc.status_code in {200, 201, 202}, doc.text
    versions = client.get(f"/v1/kbs/{kb['kb_id']}/versions").json()
    assert versions, "no snapshot was built"
    version = versions[-1]
    published = client.post(
        f"/v1/versions/{version['version_id']}/publish",
        json={"expected_active_version_id": version["version_id"]},
    )
    assert published.status_code == 200, published.text
    body = published.json()
    assert body["vector_index"] == "present", (
        "arm collection needs one vector-backed snapshot so vector arms are real"
    )
    return body


def _search(client: TestClient, question: str, kb_id: str, version_id: str) -> dict:
    """Explicit selection: the arm under test is the retriever, not the router."""
    response = client.post(
        "/v1/search",
        json={
            "question": question,
            "top_k": 10,
            "selection": {
                "mode": "explicit",
                "targets": [{"kb_id": kb_id, "version_id": version_id}],
            },
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@contextmanager
def _instance(data_dir: Path, mode: str) -> Iterator[TestClient]:
    """One isolated service process share: same DB directory, one mode."""
    app = create_app(_settings(data_dir, mode))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/v1/kbs").status_code == 200
        service = build_model_runtime(app.state.container)
        assert service is not None
        service.swap_transport(FakeTransport())
        client.post("/v1/models/discovery", json={"target_ids": ["ollama-local"]})
        yield client


def build_shared_snapshot(data_dir: Path) -> dict:
    """Build and publish the ONE snapshot every arm must pin."""
    data_dir.mkdir(parents=True, exist_ok=True)
    asyncio.run(SQLiteStore(data_dir / "qa.sqlite3").migrate("head"))
    with _instance(data_dir, "auto") as client:
        return _publish(client)


def run_arm(mode: str, data_dir: Path, *, version_id: str) -> dict:
    """Run one arm against the shared, already-published snapshot.

    Every question is asked on the same instance, so one receipt covers them all.
    """
    with _instance(data_dir, mode) as client:
        snapshot = client.get(f"/v1/versions/{version_id}").json()
        kb_id = snapshot["kb_id"]
        searches = {
            case_id: {
                "question": question,
                "document": document,
                "search": _search(client, question, kb_id, version_id),
            }
            for case_id, question, document in QUESTIONS
        }
        receipts = {
            case_id: row["search"].get("retrieval_receipt") for case_id, row in searches.items()
        }
    return {
        "mode": mode,
        "snapshot": snapshot,
        "searches": searches,
        "receipts": receipts,
    }


def collect(root: Path) -> dict:
    data_dir = root / "shared"
    snapshot = build_shared_snapshot(data_dir)
    arms = {mode: run_arm(mode, data_dir, version_id=snapshot["version_id"]) for mode in MODES}
    return {
        "source": "fake_transport",
        "not_quality_evidence": True,
        "evidence_note": (
            "deterministic fake embedder/generator; proves protocol and receipt"
            " wiring only, never model quality or retrieval effectiveness"
        ),
        "snapshot": snapshot,
        "arms": arms,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect the four R4 arms")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    payload = collect(args.out)
    (args.out / "arms.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    snapshot_id = payload["snapshot"]["version_id"]
    print(f"shared snapshot: {snapshot_id}")
    for mode, arm in payload["arms"].items():
        modes = {row.get("effective_mode") for row in arm["receipts"].values() if row}
        chunk_sets = [
            tuple(sorted(hit["chunk_id"] for hit in row["search"].get("hits") or []))
            for row in arm["searches"].values()
        ]
        print(f"{mode}: receipts={sorted(modes)} chunks_per_question={chunk_sets}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
