import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from qa_contracts.knowledge import SearchScope
from qa_contracts.models import EmbeddingProfile, ModelIdentity
from qa_contracts.operations import FeedbackSource, Issue
from qa_contracts.ports import VectorIndexBatch, VectorIndexRow
from qa_infrastructure.indexes import DenseIndex
from qa_infrastructure.repositories import SQLiteFeedbackRepository
from qa_infrastructure.sqlite import SQLiteStore
from qa_service.app import create_app
from qa_service.settings import load_settings


@pytest.mark.asyncio
async def test_dense_cache_ranks_exact_scores_and_recovers_bad_sidecar(tmp_path):
    pytest.importorskip("numpy")
    identity = ModelIdentity(
        model_id="embedding", exact_tag="embedding:v1", runtime_target_id="test",
        identity_status="resolved", digest="sha256:" + "1" * 64,
    )
    profile = EmbeddingProfile(
        profile_key="p", model_id=identity.model_id, identity=identity,
        digest=identity.digest, dimension=2, normalized=False,
    )
    reference = DenseIndex(tmp_path, numpy_enabled=False)
    ref = await reference.build(VectorIndexBatch(
        kb_id="kb", version_id="v", profile=profile,
        rows=[
            VectorIndexRow(
                kb_id="kb", version_id="v", revision_id=f"r{index}",
                chunk_id=f"c{index}", content_hash=f"hash-{index}", vector=[score, 1.0],
            )
            for index, score in enumerate([1, 1.000000001, 1.000000001, 0.2, 1, -1])
        ],
    ))
    scope = SearchScope(
        kb_id="kb", version_id="v", keyword_profile="k", index_ref="b",
        embedding_profile="p", embedding_fingerprint=profile, vector_index_ref=ref,
    )
    query = [1.0, 0.0]
    expected = reference.cosine_search(query, scope, 2)
    assert [item[2] for item in expected] == ["c1", "c2"]
    accelerated = DenseIndex(tmp_path, disk_cache=True)
    assert accelerated.cosine_search(query, scope, 2) == expected
    cache = next(tmp_path.glob("*.npy"))
    cache.write_bytes(b"corrupt")
    assert DenseIndex(tmp_path, disk_cache=True).cosine_search(query, scope, 2) == expected
    assert cache.read_bytes().startswith(b"\x93NUMPY")
    with pytest.raises(ValueError, match="dimension"):
        accelerated.cosine_search([float("nan"), 0.0], scope, 2)


def test_document_chunks_are_pinned_and_issue_totals_ignore_page_size(tmp_path):
    store = SQLiteStore(tmp_path / "qa.sqlite3")

    async def seed():
        await store.migrate("head")
        await store.open()
        repository = SQLiteFeedbackRepository(store)
        await repository.create_issue(Issue(
            issue_id="first", answer_id="answer1", question="Q1", revision=0,
            reason="no_evidence", source=FeedbackSource.REFUSED_ANSWER,
        ))
        await repository.create_issue(Issue(
            issue_id="second", answer_id="answer2", question="Q2", revision=0,
            reason="no_evidence", source=FeedbackSource.REFUSED_ANSWER,
        ))
        await repository.create_issue(Issue(
            issue_id="third", answer_id="answer3", question="Q3", revision=0,
        ))
        await store.close()

    asyncio.run(seed())
    settings = load_settings({
        "QA_MODE": "operational", "QA_DATA_DIR": str(tmp_path),
        "QA_CHUNK_TARGET_TOKENS": "24", "QA_CHUNK_OVERLAP_TOKENS": "4",
    })
    with TestClient(create_app(settings)) as client:
        issues = client.get("/v1/issues", params={
            "limit": 1, "refusal_reason": "no_evidence", "include_stats": "true",
        })
        assert len(issues.json()) == 1
        assert issues.headers["x-next-cursor"] == "first"
        stats = json.loads(issues.headers["x-issue-stats"])
        assert stats == {
            "total": 2, "refusal_reasons": {"no_evidence": 2}, "sources": {"refused_answer": 2},
        }
        kb = client.post("/v1/kbs", json={"name": "Example"}).json()["kb_id"]
        receipt = client.post(f"/v1/kbs/{kb}/documents", json={
            "kb_id": kb, "title": "Handbook", "text": "original current source " * 30,
        })
        assert receipt.is_success, receipt.text
        document = receipt.json()["document_id"]
        revision = client.get(f"/v1/documents/{document}").json()["revision"]["revision_id"]
        response = client.get(
            f"/v1/documents/{document}/chunks", params={"revision_id": revision, "limit": 1},
        )
        first = response.json()
        assert first["next_cursor"] == "1"
        assert first["items"][0]["revision_id"] == revision
        assert "original" in first["items"][0]["text"]
        update = client.patch(f"/v1/documents/{document}", json={
            "kb_id": kb, "title": "Handbook", "expected_revision_id": revision,
            "text": "updated body",
        })
        assert update.is_success, update.text
        page = client.get(f"/v1/documents/{document}/chunks", params={
            "revision_id": revision, "limit": 1, "cursor": first["next_cursor"],
        }).json()
        assert page["items"][0]["revision_id"] == revision
        assert "updated" not in page["items"][0]["text"]
