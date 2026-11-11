"""Config, HTTP adapter and orchestration branches for the evaluator."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from Evaluation.dataset import Case
from Evaluation.evaluate import (
    Config,
    HTTPAdapter,
    RecordedAdapter,
    _pinned,
    _recall_failure,
    _selection,
    evaluate,
)

from qa_contracts.answers import (
    Answer,
    AnswerTerminal,
    AskResponse,
    Citation,
    CitationDetail,
    Hit,
    SearchResult,
)
from qa_contracts.evaluation import FailureCategory
from qa_contracts.knowledge import Locator, LocatorKind, Snapshot, SnapshotState
from qa_contracts.models import (
    ExecutionLocation,
    InferenceBinding,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_contracts.selection import (
    PinnedKBTarget,
    ResolvedScope,
    SelectionResult,
    SelectionStatus,
)

LOC = Locator(kind=LocatorKind.MARKDOWN_LINES, start_line=1, end_line=2)
DIGEST = "sha256:" + "a" * 64
LOC_JSON = {"kind": "markdown_lines", "start_line": 1, "end_line": 2}


def _cfg(tmp_path: Path, **changes: object) -> Config:
    data: dict[str, object] = {
        "manifest": tmp_path / "manifest.json",
        "cases": tmp_path / "cases.jsonl",
        "qrels": tmp_path / "qrels.json",
        "split": "smoke",
        "published_versions": {"kb1": "v1"},
        "mode": "keyword",
        "outdir": tmp_path / "out",
        "report_id": "r1",
        "recording": tmp_path / "recording.json",
    }
    if "base_url" in changes:
        data["recording"] = None
    data.update(changes)
    return Config.model_validate(data)


def _case(**changes: object) -> Case:
    data: dict[str, object] = {
        "case_id": "c1",
        "question": "如何安装？",
        "answerable": True,
        "required_kbs": ["kb1"],
        "candidate_kbs": ["kb1"],
        "conversation_group": "s1",
        "source_documents": ["doc1"],
        "split": "smoke",
        "language": "zh",
        "difficulty": "normal",
        "expected_selection": "resolved",
    }
    data.update(changes)
    return Case.model_validate(data)


def _snapshot(**changes: object) -> Snapshot:
    data: dict[str, object] = {
        "version_id": "v1",
        "kb_id": "kb1",
        "state": SnapshotState.PUBLISHED,
        "keyword_profile": "bm25",
        "keyword_index_ref": "ref",
        "document_revisions": {"doc1": "r1"},
    }
    data.update(changes)
    return Snapshot.model_validate(data)


# --- Config invariants -----------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"recording": None}, "set exactly one of base_url"),
        ({"policy": "configured"}, "only local_only"),
        (
            {"selection_mode": "oracle", "mode": "fusion"},
            "oracle comparison currently supports keyword",
        ),
        ({"base_url": "http://127.0.0.1:1"}, "requires corpus_root and an inference profile"),
        (
            {"base_url": "http://127.0.0.1:1", "corpus_root": Path("c")},
            "requires corpus_root and an inference profile",
        ),
        (
            {"corpus_root": Path("c")},
            "recorded fixtures must not be given a live corpus root",
        ),
    ],
)
def test_config_invariants(tmp_path: Path, changes: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _cfg(tmp_path, **changes)


def test_selection_supports_auto_and_oracle(tmp_path: Path) -> None:
    case = _case()
    auto = _selection(case, _cfg(tmp_path, selection_mode="auto"))
    assert auto == {"mode": "auto", "candidate_kb_ids": ["kb1"]}
    oracle = _selection(case, _cfg(tmp_path, selection_mode="oracle"))
    assert oracle["targets"] == [{"kb_id": "kb1", "version_id": "v1"}]
    unanswerable = _case(
        answerable=False, required_kbs=[], source_documents=[], expected_selection="no_match"
    )
    with pytest.raises(ValueError, match="only defined for answerable"):
        _selection(unanswerable, _cfg(tmp_path, selection_mode="oracle"))


def test_pinned_requires_unique_candidate_versions() -> None:
    target = PinnedKBTarget(kb_id="kb1", version_id="v1")
    assert _pinned([target], {"kb1": "v1"}, ["kb1"])
    assert not _pinned([target], {"kb1": "v2"}, ["kb1"])
    assert not _pinned([target], {"kb1": "v1"}, ["kb2"])


def test_recall_failure_names_the_stage() -> None:
    assert _recall_failure("keyword") is FailureCategory.KEYWORD_RECALL
    assert _recall_failure("vector") is FailureCategory.VECTOR_RECALL
    assert _recall_failure("fusion") is FailureCategory.FUSION
    assert _recall_failure("fusion_rerank") is FailureCategory.RERANK
    assert _recall_failure("other") is FailureCategory.NONE


# --- HTTP adapter (fake transport) ----------------------------------------


def _handler(responses: dict[str, object], calls: list[tuple[str, str]]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        key = f"{request.method} {request.url.path}"
        calls.append((key, request.content.decode("utf-8")))
        payload = responses.get(key)
        if payload is None:
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "x"}})
        if isinstance(payload, httpx.Response):
            return payload
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handle)


def _live_cfg(tmp_path: Path, **changes: object) -> Config:
    return _cfg(
        tmp_path,
        base_url="http://127.0.0.1:9",
        corpus_root=tmp_path,
        profile_id="p",
        **changes,
    )


def _adapter(tmp_path: Path, responses: dict[str, object], calls: list[tuple[str, str]]):
    adapter = HTTPAdapter(_live_cfg(tmp_path), "cred")
    adapter.client = httpx.Client(
        base_url="http://127.0.0.1:9", transport=_handler(responses, calls)
    )
    return adapter


def _search_payload() -> dict[str, object]:
    target = {"kb_id": "kb1", "version_id": "v1"}
    return SearchResult(
        selection_result=SelectionResult(
            status=SelectionStatus.RESOLVED, mode="auto", targets=[PinnedKBTarget(**target)]
        ),
        resolved_scope=ResolvedScope(
            scope_id="s", targets=[PinnedKBTarget(**target)], resolved_at=datetime.now(UTC)
        ),
        hits=[
            Hit(
                kb_id="kb1",
                version_id="v1",
                revision_id="r1",
                chunk_id="chunk1",
                content_hash="hash1",
                text="t",
                score=1.0,
                locator=LOC,
            )
        ],
    ).model_dump(mode="json")


def _answer_payload() -> dict[str, object]:
    target = {"kb_id": "kb1", "version_id": "v1"}
    scope = ResolvedScope(
        scope_id="s", targets=[PinnedKBTarget(**target)], resolved_at=datetime.now(UTC)
    )
    identity = ModelIdentity(
        model_id="m",
        exact_tag="m:1",
        digest=DIGEST,
        identity_status="resolved",
        runtime_target_id="rt",
    )
    binding = InferenceBinding(
        binding_id="b",
        profile_revision="p1",
        policy=InferencePolicy.LOCAL_ONLY,
        roles=[
            RoleBinding(
                role=role,
                policy=InferencePolicy.LOCAL_ONLY,
                identity=identity,
                location=ExecutionLocation.LOCAL,
                runtime_target_id="rt",
            )
            for role in (ModelRole.GENERATOR, ModelRole.SUPPORT_CHECKER)
        ],
    )
    citation = Citation(
        citation_id="cite1",
        chunk_id="chunk1",
        kb_id="kb1",
        version_id="v1",
        revision_id="r1",
        revision_digest=DIGEST,
        quote="t",
        locator=LOC,
        content_hash="hash1",
        detail_path="/v1/answers/a1/citations/cite1",
    )
    answer = Answer(
        answer_id="a1",
        session_id="s1",
        question="如何安装？",
        status=AnswerTerminal.COMPLETED,
        text="答",
        resolved_scope=scope,
        binding=binding,
        citations=[citation],
        completed_at=datetime.now(UTC),
    )
    return AskResponse(answer=answer).model_dump(mode="json")


def test_http_adapter_rejects_bad_credentials_and_modes(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="explicit server and credential"):
        HTTPAdapter(_live_cfg(tmp_path), "")
    with pytest.raises(ValueError, match="keyword\\+fusion only"):
        HTTPAdapter(_live_cfg(tmp_path, mode="vector"), "c")
    with pytest.raises(ValueError, match="local HTTP endpoints"):
        HTTPAdapter(_live_cfg(tmp_path).model_copy(update={"base_url": "https://example.com"}), "c")
    with pytest.raises(ValueError, match="local HTTP endpoints"):
        HTTPAdapter(
            _live_cfg(tmp_path).model_copy(update={"base_url": "http://192.168.1.5:9"}), "c"
        )


def test_http_adapter_round_trips_a_recorded_flow(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    adapter = _adapter(
        tmp_path,
        {
            "POST /v1/search": _search_payload(),
            "POST /v1/ask": _answer_payload(),
            "GET /v1/answers/a1/citations/cite1": {
                "citation": _answer_payload()["answer"]["citations"][0],
                "kb_name": "K",
                "document_title": "D",
            },
            "GET /v1/versions/v1": _snapshot().model_dump(mode="json"),
            "GET /v1/inference-profiles/p": {"profile_id": "p", "revision": "rev1"},
        },
        calls,
    )
    case = _case()
    search, _ = adapter.search(case, _cfg(tmp_path))
    assert search.hits[0].chunk_id == "chunk1"
    answer, _ = adapter.answer(case, _cfg(tmp_path))
    assert answer.status == AnswerTerminal.COMPLETED
    assert adapter.citation("a1", "cite1").kb_name == "K"
    assert adapter.snapshot("v1").kb_id == "kb1"
    assert adapter.profile_revision("p") == "rev1"
    adapter.close()


def test_http_adapter_raises_on_error_responses(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    adapter = _adapter(tmp_path, {}, calls)
    with pytest.raises(httpx.HTTPStatusError):
        adapter.search(_case(), _cfg(tmp_path))
    with pytest.raises(httpx.HTTPStatusError):
        adapter.answer(_case(), _cfg(tmp_path))


def test_http_adapter_polls_a_pending_handle(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    handle = {
        "handle": {
            "answer_id": "a1",
            "session_id": "s1",
            "status": "pending",
            "poll_url": "/v1/answers/a1",
            "events_url": "/v1/answers/a1/events",
        }
    }
    answers = iter(
        [
            {"answer_id": "a1", "session_id": "s1", "question": "q", "status": "pending"},
            _answer_payload()["answer"],
        ]
    )
    adapter = _adapter(tmp_path, {}, calls)
    adapter.client = httpx.Client(
        base_url="http://127.0.0.1:9",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=handle if request.url.path == "/v1/ask" else next(answers),
            )
        ),
    )
    adapter.client.close()
    adapter.client = httpx.Client(
        base_url="http://127.0.0.1:9",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json=handle if request.url.path == "/v1/ask" else next(answers)
            )
        ),
    )
    answer, _ = adapter.answer(_case(), _cfg(tmp_path))
    assert answer.status == AnswerTerminal.COMPLETED


def test_http_adapter_rejects_an_unanswered_handle(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, {}, [])
    handle = {
        "handle": {
            "answer_id": "a1",
            "session_id": "s1",
            "status": "pending",
            "poll_url": "/v1/answers/a1",
            "events_url": "/v1/answers/a1/events",
        }
    }
    pending = {"answer_id": "a1", "session_id": "s1", "question": "q", "status": "pending"}
    adapter.client = httpx.Client(
        base_url="http://127.0.0.1:9",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json=handle if request.url.path == "/v1/ask" else pending
            )
        ),
    )
    monkeypatch_sleep = __import__("unittest.mock", fromlist=["patch"]).patch(
        "Evaluation.evaluate.time.sleep"
    )
    with monkeypatch_sleep:
        with pytest.raises(RuntimeError, match="durable terminal state"):
            adapter.answer(_case(), _live_cfg(tmp_path))


def test_http_adapter_rejects_an_empty_response(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, {"POST /v1/ask": {"answer": None}}, [])
    with pytest.raises(RuntimeError, match="durable terminal state"):
        adapter.answer(_case(), _cfg(tmp_path))


def test_recorded_adapter_profile_revision_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "rec.json"
    path.write_text(json.dumps({"snapshots": {}, "cases": {}}), encoding="utf-8")
    assert RecordedAdapter(path).profile_revision("p") is None


# --- evaluate() orchestration ---------------------------------------------


def _dataset_files(tmp_path: Path, *, split: str = "smoke") -> None:
    manifest = {
        "corpus_id": "c",
        "license_approved": True,
        "documents": [
            {
                "document_key": "doc1",
                "kb_id": "kb1",
                "path": "docs/manual.md",
                "sha256": "a" * 64,
                "format": "md",
                "version_id": "v1",
                "license": "test",
                "group": "g1",
            }
        ],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "cases.jsonl").write_text(
        json.dumps(_case(split=split).model_dump(mode="json"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    qrels = [
        {
            "case_id": "c1",
            "kb_id": "kb1",
            "version_id": "v1",
            "revision_id": "r1",
            "chunk_id": "chunk1",
            "locator": LOC_JSON,
            "document_key": "doc1",
        }
    ]
    (tmp_path / "qrels.json").write_text(json.dumps(qrels), encoding="utf-8")


class _BaseStub:
    def __init__(self, *, search=None, answer=None, snapshot=None, revision=None) -> None:
        self._search = search if search is not None else _search_payload()
        self._answer = answer if answer is not None else _answer_payload()
        self._snapshot = snapshot if snapshot is not None else _snapshot()
        self._revision = revision

    def search(self, case: Case, config: Config):
        return SearchResult.model_validate(self._search), 1.0

    def answer(self, case: Case, config: Config):
        return Answer.model_validate(self._answer["answer"]), 1.0

    def citation(self, answer_id: str, citation_id: str):
        raise KeyError("recorded adapter path")

    def snapshot(self, version_id: str):
        return self._snapshot

    def profile_revision(self, profile_id: str):
        return self._revision


class _Stub(_BaseStub):
    """Recorded-mode double: not an HTTPAdapter, so no live claims are possible."""


class _LiveHTTPStub(_BaseStub, HTTPAdapter):
    """Live-mode double typed as an HTTPAdapter (the live gate checks isinstance)."""

    def __init__(self, **kwargs: object) -> None:
        self.client = httpx.Client(base_url="http://127.0.0.1:9")
        _BaseStub.__init__(self, **kwargs)

    def close(self) -> None:
        self.client.close()


def test_evaluate_rejects_adapter_kind_mismatches(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    config = _cfg(tmp_path)
    recording = tmp_path / "recording.json"
    recording.write_text(json.dumps({"snapshots": {}, "cases": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="live evaluation requires an HTTP adapter"):
        evaluate(config, RecordedAdapter(recording), live=True)
    with pytest.raises(ValueError, match="HTTP results cannot be marked"):
        evaluate(_live_cfg(tmp_path), HTTPAdapter(_live_cfg(tmp_path), "c"), live=False)


def test_evaluate_requires_live_server_and_root(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    config = _live_cfg(tmp_path).model_copy(update={"corpus_root": None})
    with pytest.raises(ValueError, match="explicit server and authorized corpus root"):
        evaluate(config, _LiveHTTPStub(), live=True)
    unknown = _live_cfg(tmp_path).model_copy(update={"base_url": None})
    with pytest.raises(ValueError, match="explicit server and authorized corpus root"):
        evaluate(unknown, _LiveHTTPStub(), live=True)


def test_evaluate_requires_a_recording(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    config = _cfg(tmp_path).model_copy(update={"recording": None})
    with pytest.raises(ValueError, match="recorded evaluation requires a recording"):
        evaluate(config, _Stub(), live=False)


def test_evaluate_rejects_a_pinned_version_missing_from_the_manifest(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    config = _cfg(tmp_path, published_versions={"kb1": "v2"})
    with pytest.raises(ValueError, match="pinned version is not the version labeled"):
        evaluate(config, _Stub(), live=False)


def test_evaluate_rejects_qrels_that_label_an_unpinned_version(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    second = dict(manifest["documents"][0])
    second.update({"document_key": "doc2", "path": "docs/other.md", "version_id": "v2"})
    manifest["documents"].append(second)
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    cases = [
        _case(split="smoke").model_dump(mode="json"),
        _case(case_id="c2", conversation_group="s2", source_documents=["doc2"]).model_dump(
            mode="json"
        ),
    ]
    (tmp_path / "cases.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n",
        encoding="utf-8",
    )
    qrels = json.loads((tmp_path / "qrels.json").read_text(encoding="utf-8"))
    qrels.append({**qrels[0], "case_id": "c2", "version_id": "v2", "document_key": "doc2"})
    (tmp_path / "qrels.json").write_text(json.dumps(qrels), encoding="utf-8")
    with pytest.raises(ValueError, match="qrels label a version that is not pinned"):
        evaluate(_cfg(tmp_path), _Stub(), live=False)


def test_evaluate_rejects_an_empty_split(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    with pytest.raises(ValueError, match="requested split is empty"):
        evaluate(_cfg(tmp_path, split="holdout"), _Stub(), live=False)


def test_evaluate_rejects_oracle_with_unanswerable_cases(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    cases = [
        _case(split="smoke").model_dump(mode="json"),
        _case(
            case_id="c2",
            answerable=False,
            required_kbs=[],
            source_documents=[],
            expected_selection="no_match",
            conversation_group="s2",
        ).model_dump(mode="json"),
    ]
    (tmp_path / "cases.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n", encoding="utf-8"
    )
    qrels = json.loads((tmp_path / "qrels.json").read_text(encoding="utf-8"))
    (tmp_path / "qrels.json").write_text(json.dumps(qrels), encoding="utf-8")
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="only defined for answerable cases"):
        evaluate(_cfg(tmp_path, selection_mode="oracle"), _Stub(), live=False)


def test_evaluate_rejects_a_candidate_kb_without_a_pinned_version(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    cases = [_case(candidate_kbs=["kb1", "kb2"]).model_dump(mode="json")]
    (tmp_path / "cases.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="missing pinned version for a candidate KB"):
        evaluate(_cfg(tmp_path), _Stub(), live=False)


def test_evaluate_rejects_a_draft_recorded_snapshot(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    draft = _snapshot().model_copy(update={"state": SnapshotState.DRAFT})
    with pytest.raises(ValueError, match="published snapshot identity"):
        evaluate(_cfg(tmp_path), _Stub(snapshot=draft), live=False)


def test_evaluate_rejects_a_vector_backed_recording(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    vector = Snapshot(
        version_id="v1",
        kb_id="kb1",
        state=SnapshotState.PUBLISHED,
        keyword_profile="bm25",
        keyword_index_ref="ref",
        document_revisions={"doc1": "r1"},
        vector_index="present",
        vector_index_ref="vref",
        embedding_fingerprint={
            "profile_key": "e",
            "model_id": "m",
            "dimension": 4,
            "identity": {
                "model_id": "m",
                "exact_tag": "m:1",
                "digest": "sha256:" + "b" * 64,
                "identity_status": "resolved",
            },
            "digest": "sha256:" + "b" * 64,
        },
    )
    with pytest.raises(ValueError, match="vector-backed snapshot"):
        evaluate(_cfg(tmp_path), _Stub(snapshot=vector), live=False)


def test_evaluate_skips_cases_beyond_the_budget(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    report, extras = evaluate(_cfg(tmp_path, max_cases=0), _Stub(), live=False)
    assert len(report.cases) == 1
    assert report.skipped == []
    assert extras["evaluation_source"] == "recorded_fixture_not_quality_evidence"


def test_evaluate_caps_execution_and_records_skips(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    cases = [
        _case(split="smoke").model_dump(mode="json"),
        _case(
            case_id="c2",
            answerable=False,
            required_kbs=[],
            source_documents=[],
            expected_selection="no_match",
            conversation_group="s2",
        ).model_dump(mode="json"),
    ]
    (tmp_path / "cases.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n", encoding="utf-8"
    )
    report, _ = evaluate(_cfg(tmp_path, max_cases=1), _Stub(), live=False)
    assert [case.case_id for case in report.cases] == ["c1"]
    assert [item.case_id for item in report.skipped] == ["c2"]
    assert report.skipped[0].blocked_by == "budget"


def test_evaluate_records_adapter_failures_without_hiding_them(tmp_path: Path) -> None:
    _dataset_files(tmp_path)

    class Boom(_Stub):
        def search(self, case: Case, config: Config):
            raise ValueError("boom")

    report, extras = evaluate(_cfg(tmp_path), Boom(), live=False)
    assert report.cases[0].failure_category is FailureCategory.RUNTIME
    assert "request failed: ValueError" in report.cases[0].notes
    assert extras["evaluation_source"] == "recorded_fixture_not_quality_evidence"


def test_evaluate_live_requires_licensed_corpus_and_snapshots(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    manifest["license_approved"] = True
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    config = _cfg(
        tmp_path,
        base_url="http://127.0.0.1:9",
        recording=None,
        corpus_root=tmp_path,
        profile_id="p",
    )
    # No corpus file exists, so hash verification fails before any request.
    with pytest.raises(FileNotFoundError):
        evaluate(config, _LiveHTTPStub(revision="rev1"), live=True)


def test_evaluate_live_requires_the_snapshot_to_be_published(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "manual.md").write_text("hello", encoding="utf-8")
    import hashlib

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    manifest["documents"][0]["sha256"] = hashlib.sha256(b"hello").hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    config = _cfg(
        tmp_path,
        base_url="http://127.0.0.1:9",
        recording=None,
        corpus_root=tmp_path,
        profile_id="p",
    )
    draft = _snapshot().model_copy(update={"state": SnapshotState.DRAFT})
    with pytest.raises(ValueError, match="actual published snapshots"):
        evaluate(config, _LiveHTTPStub(snapshot=draft, revision="rev1"), live=True)


def test_evaluate_live_keyword_accepts_a_vector_backed_snapshot(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "manual.md").write_text("hello", encoding="utf-8")
    import hashlib

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    manifest["documents"][0]["sha256"] = hashlib.sha256(b"hello").hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    config = _cfg(
        tmp_path,
        base_url="http://127.0.0.1:9",
        recording=None,
        corpus_root=tmp_path,
        profile_id="p",
    )
    # Review E1: the snapshot shape is one variable, the serving mode another.
    # A keyword-labelled arm may run on a vector-backed snapshot; the run stays
    # ``unverified`` in provenance because the server exposes no mode.
    vector = _snapshot().model_copy(update={"vector_index": "present", "vector_index_ref": "vref"})
    report, extras = evaluate(config, _LiveHTTPStub(snapshot=vector, revision="rev1"), live=True)
    assert extras["run_provenance"]["mode_verification"] == "unverified"
    assert report.scope.mode == "keyword"


def test_evaluate_live_fusion_requires_vector_backing(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "manual.md").write_text("hello", encoding="utf-8")
    import hashlib

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    manifest["documents"][0]["sha256"] = hashlib.sha256(b"hello").hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    config = _cfg(
        tmp_path,
        base_url="http://127.0.0.1:9",
        recording=None,
        corpus_root=tmp_path,
        profile_id="p",
        mode="fusion",
    )
    with pytest.raises(ValueError, match="fusion mode needs a vector-backed snapshot"):
        evaluate(config, _LiveHTTPStub(revision="rev1"), live=True)


def test_evaluate_live_rejects_unresolvable_profile(tmp_path: Path) -> None:
    _dataset_files(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "manual.md").write_text("hello", encoding="utf-8")
    import hashlib

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    manifest["documents"][0]["sha256"] = hashlib.sha256(b"hello").hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    config = _cfg(
        tmp_path,
        base_url="http://127.0.0.1:9",
        recording=None,
        corpus_root=tmp_path,
        profile_id="p",
    )
    with pytest.raises(ValueError, match="no resolvable revision"):
        evaluate(config, _LiveHTTPStub(revision=None), live=True)


class _LiveStub(_LiveHTTPStub):
    """Live adapter double: real corpus/snapshot checks, no network."""

    def citation(self, answer_id: str, citation_id: str) -> CitationDetail:
        return CitationDetail(
            citation=Citation.model_validate(self._answer["answer"]["citations"][0]),
            kb_name="K",
            document_title="D",
        )

    def answer(self, case: Case, config: Config):
        payload = dict(self._answer["answer"])
        payload["binding"] = dict(payload["binding"])
        payload["binding"]["profile_revision"] = "rev1"
        return Answer.model_validate(payload), 1.0


def _live_ready(tmp_path: Path) -> dict[str, object]:
    _dataset_files(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "manual.md").write_text("hello", encoding="utf-8")
    import hashlib

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    manifest["documents"][0]["sha256"] = hashlib.sha256(b"hello").hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return {
        "base_url": "http://127.0.0.1:9",
        "recording": None,
        "corpus_root": tmp_path,
        "profile_id": "p",
    }


def test_evaluate_live_marks_a_resolved_model_identity(tmp_path: Path) -> None:
    config = _cfg(tmp_path, **_live_ready(tmp_path))
    report, extras = evaluate(config, _LiveStub(revision="rev1"), live=True)
    assert extras["model_identity_status"] == "resolved"
    assert extras["evaluation_source"] == "live_http"
    assert report.scope.model_digests == [DIGEST]
    assert report.cases[0].failure_category is FailureCategory.NONE


def test_evaluate_live_rejects_mismatched_observed_revisions(tmp_path: Path) -> None:
    config = _cfg(tmp_path, **_live_ready(tmp_path))

    class Drift(_LiveStub):
        def answer(self, case: Case, config: Config):
            payload = dict(self._answer["answer"])
            payload["binding"] = dict(payload["binding"])
            payload["binding"]["profile_revision"] = "other"
            return Answer.model_validate(payload), 1.0

    report, extras = evaluate(config, Drift(revision="rev1"), live=True)
    case = report.cases[0]
    assert case.failure_category is FailureCategory.RUNTIME
    assert "pinned profile revision" in case.notes
    assert extras["model_identity_status"] == "not_invoked"


def test_evaluate_live_all_refusals_report_not_invoked(tmp_path: Path) -> None:
    config = _cfg(tmp_path, **_live_ready(tmp_path))

    class Refusing(_LiveStub):
        def search(self, case: Case, config: Config):
            payload = _search_payload()
            payload["selection_result"] = {
                "status": "no_match",
                "mode": "auto",
                "targets": [],
                "reason": "none",
                "policy_version": "p",
            }
            payload["resolved_scope"] = None
            payload["hits"] = []
            return SearchResult.model_validate(payload), 1.0

        def answer(self, case: Case, config: Config):
            payload = dict(self._answer["answer"])
            payload.update(
                {
                    "status": "refused",
                    "text": "",
                    "binding": None,
                    "citations": [],
                    "used_kb_ids": [],
                    "resolved_scope": None,
                    "selection_result": {
                        "status": "no_match",
                        "mode": "auto",
                        "targets": [],
                        "policy_version": "p",
                    },
                }
            )
            return Answer.model_validate(payload), 1.0

    case = _case(
        answerable=False, required_kbs=[], source_documents=[], expected_selection="no_match"
    )
    (tmp_path / "cases.jsonl").write_text(
        json.dumps(case.model_dump(mode="json"), ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (tmp_path / "qrels.json").write_text("[]", encoding="utf-8")
    report, extras = evaluate(config, Refusing(revision="rev1"), live=True)
    assert extras["model_identity_status"] == "not_invoked"
    assert report.cases[0].failure_category is FailureCategory.NONE
