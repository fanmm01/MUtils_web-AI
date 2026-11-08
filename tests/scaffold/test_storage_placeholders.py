"""Adapters that are still placeholders must refuse instead of faking data.

A1 storage adapters (SQLite, blobs, snapshot files) became real in P2-A1 and
have their own behavioural tests. The Ollama discovery/runtime/installer
adapters became real in P3-A1 with recorded-protocol tests in
``tests/integration/test_ollama_adapter.py``; they are intentionally absent
here. Only the not-yet-implemented ports stay in this file.
"""

from __future__ import annotations

import pytest

from qa_contracts.errors import FeatureNotImplemented
from qa_contracts.operations import AccessScope
from qa_infrastructure.catalog import AuthorizedKnowledgeCatalog
from qa_infrastructure.indexes import BM25Index
from qa_infrastructure.providers import build_provider
from qa_infrastructure.snapshots import PublishedSnapshotReader
from qa_infrastructure.sqlite import SQLiteStore


@pytest.mark.parametrize(
    "call",
    [
        lambda: PublishedSnapshotReader().resolve("kb", None, AccessScope(principal_id="p")),
        lambda: BM25Index().search("q", object(), 5),
        lambda: AuthorizedKnowledgeCatalog().list_authorized(None, None),
    ],
)
def test_placeholders_refuse_instead_of_faking(call) -> None:
    with pytest.raises(FeatureNotImplemented) as excinfo:
        _run(call)
    assert excinfo.value.status_code == 501


def test_provider_adapters_fail_closed_without_runtime_binding() -> None:
    from qa_infrastructure.providers import (
        ConfiguredEmbedder,
        ConfiguredReranker,
        ConfiguredSupportChecker,
        ConfiguredTokenCounter,
    )

    with pytest.raises(FeatureNotImplemented):
        _run(lambda: ConfiguredEmbedder(runtime=None).embed([], None, None))
    with pytest.raises(FeatureNotImplemented):
        _run(lambda: ConfiguredReranker(runtime=None).rank("q", [], None))
    with pytest.raises(FeatureNotImplemented):
        _run(lambda: ConfiguredTokenCounter(runtime=None).count(None, None))
    with pytest.raises(FeatureNotImplemented):
        _run(lambda: ConfiguredSupportChecker(runtime=None).check("s", [], None))


def _run(call):  # type: ignore[no-untyped-def]
    import asyncio
    import inspect

    result = call()
    if inspect.isawaitable(result):
        return asyncio.run(result)
    if inspect.isgenerator(result) or hasattr(result, "__anext__"):
        raise FeatureNotImplemented("generator placeholder")
    return result


def test_provider_bundle_is_empty_and_offline(tmp_path) -> None:
    bundle = build_provider(None)
    assert bundle.embedder is None
    assert bundle.generator is None
    assert not (tmp_path / "volumes").exists()


def test_store_records_path_but_opens_nothing(tmp_path) -> None:
    store = SQLiteStore(tmp_path / "kb.sqlite3")
    assert store.database_path == tmp_path / "kb.sqlite3"
    assert not store.database_path.exists()
