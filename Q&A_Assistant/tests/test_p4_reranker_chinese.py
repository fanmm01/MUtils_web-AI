"""E1: the local reranker must score Chinese, not whitespace-split it."""

from __future__ import annotations

import pytest

from qa_contracts.answers import Hit
from qa_contracts.errors import FeatureNotImplemented, ModelCapabilityMissing
from qa_contracts.models import (
    ExecutionLocation,
    InferencePolicy,
    ModelIdentity,
    ModelRole,
    RoleBinding,
)
from qa_infrastructure.providers import ConfiguredReranker

_DIGEST = "sha256:" + "d" * 64


def _binding(role: ModelRole = ModelRole.RERANKER) -> RoleBinding:
    return RoleBinding(
        role=role,
        policy=InferencePolicy.LOCAL_ONLY,
        identity=ModelIdentity(
            model_id="reranker",
            exact_tag="reranker:1",
            digest=_DIGEST,
            identity_status="resolved",
            runtime_target_id="local",
        ),
        location=ExecutionLocation.LOCAL,
        runtime_target_id="local",
    )


def _hit(chunk_id: str, text: str) -> Hit:
    return Hit(
        kb_id="kb",
        version_id="v1",
        revision_id=f"rev-{chunk_id}",
        chunk_id=chunk_id,
        content_hash="hash",
        text=text,
        score=0.5,
    )


@pytest.mark.asyncio
async def test_chinese_query_is_scored_by_topic_terms_not_one_whitespace_token() -> None:
    reranker = ConfiguredReranker()
    hits = [
        _hit("unrelated", "如何办理报销手续"),
        _hit("related", "数据库连接池的配置步骤如下"),
    ]

    ranked = await reranker.rank("如何配置数据库连接池容量上限", hits, _binding())

    assert [hit.chunk_id for hit in ranked] == ["related", "unrelated"]
    assert ranked[0].score > ranked[1].score
    # The old whitespace splitter gave every hit the same score; a real signal
    # must separate them.
    assert ranked[0].score > 0


@pytest.mark.asyncio
async def test_reranker_requires_its_own_role_and_a_binding() -> None:
    reranker = ConfiguredReranker()
    with pytest.raises(ModelCapabilityMissing):
        await reranker.rank("查询", [_hit("a", "文本")], _binding(ModelRole.GENERATOR))
    with pytest.raises(FeatureNotImplemented):
        await reranker.rank("查询", [_hit("a", "文本")], None)  # type: ignore[arg-type]
