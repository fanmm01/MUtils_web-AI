"""P4-A1: model catalog completeness beyond a single fixed page (A1-05).

The runtime returns the whole catalog with no server cursor; the adapter must
still expose every model so a 201st entry is discoverable, verifiable and
inspectable. These tests use recorded responses only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from qa_contracts.models import ModelQuery, ModelRef, RuntimeKind, RuntimeTarget
from qa_infrastructure.ollama import OllamaRuntime

_DIGEST = "sha256:" + "a" * 64


class Transport:
    def __init__(self, names: list[str]) -> None:
        self.names = names
        self.calls: list[str] = []

    async def get(self, url: str) -> Mapping[str, Any]:
        self.calls.append(url)
        return {
            "models": [
                {"name": name, "digest": _DIGEST, "size": 10}
                for name in self.names
            ]
        }

    async def post_json(self, url: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        raise AssertionError("no POST expected while listing the catalog")


@pytest.mark.parametrize("count", [0, 50, 51, 200, 201])
def test_every_catalog_size_is_fully_discoverable(count: int) -> None:
    target = RuntimeTarget(target_id="ollama", kind=RuntimeKind.OLLAMA)
    names = [f"model-{index:03d}:latest" for index in range(count)]
    runtime = OllamaRuntime(
        targets=[target],
        endpoints={"ollama": "http://127.0.0.1:11434"},
        transport=Transport(names),
    )

    seen: list[str] = []
    cursor: str | None = None
    while True:
        page = asyncio_run(
            runtime.list_models(target, ModelQuery(limit=50, cursor=cursor))
        )
        seen.extend(item.exact_tag for item in page)
        if len(page) < 50:
            break
        cursor = page[-1].model_id
    assert seen == names


def test_the_last_model_of_a_large_catalog_can_be_inspected() -> None:
    target = RuntimeTarget(target_id="ollama", kind=RuntimeKind.OLLAMA)
    names = [f"model-{index:03d}:latest" for index in range(201)]
    runtime = OllamaRuntime(
        targets=[target],
        endpoints={"ollama": "http://127.0.0.1:11434"},
        transport=Transport(names),
    )
    result = asyncio_run(
        runtime.inspect(
            ModelRef(
                model_id=f"ollama:{names[-1]}",
                runtime_target_id="ollama",
                exact_tag=names[-1],
                digest=_DIGEST,
                identity_status="resolved",
            )
        )
    )
    assert result.exact_tag == names[-1]


def test_a_cursor_that_is_not_in_the_catalog_returns_no_models() -> None:
    target = RuntimeTarget(target_id="ollama", kind=RuntimeKind.OLLAMA)
    runtime = OllamaRuntime(
        targets=[target],
        endpoints={"ollama": "http://127.0.0.1:11434"},
        transport=Transport(["only:latest"]),
    )
    assert asyncio_run(
        runtime.list_models(target, ModelQuery(cursor="ollama:missing:latest"))
    ) == []


def asyncio_run(coroutine):  # noqa: ANN001, ANN201
    import asyncio

    return asyncio.run(coroutine)
