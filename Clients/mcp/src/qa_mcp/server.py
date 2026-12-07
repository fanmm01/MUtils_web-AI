"""Expose the published knowledge-base API through MCP stdio."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from functools import partial
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

from qa_client import Client

ANSWER_TIMEOUT = 120.0


def _items(fetch: Callable[..., dict[str, Any]]) -> Iterator[dict[str, Any]]:
    cursor = None
    while True:
        page = fetch(limit=200, cursor=cursor)
        yield from page["items"]
        cursor = page.get("next_cursor")
        if not cursor:
            return


def _selection(kb_ids: list[str] | None) -> dict[str, Any]:
    if kb_ids is None:
        return {"mode": "auto"}
    if not kb_ids:
        raise ToolError("Provide at least one knowledge base or omit kb_ids")
    return {"mode": "explicit", "targets": [{"kb_id": kb_id} for kb_id in dict.fromkeys(kb_ids)]}


def _inference(client: Client, profile_id: str | None) -> dict[str, str] | None:
    if not profile_id:
        return None
    profile = client.get_profile(profile_id)
    return {"profile_id": profile_id, "policy": profile.get("policy_default", "local_only")}


def create_server(
    client_factory: Callable[[], Client], *, profile_id: str | None = None
) -> FastMCP:
    server = FastMCP("MUtils Knowledge Base")

    @server.tool()
    def list_kbs() -> list[dict[str, Any]]:
        """List accessible knowledge bases and document counts."""
        with client_factory() as client:
            result = []
            for kb in _items(client.list_kbs):
                kb_id = kb["kb_id"]
                count = sum(
                    1 for item in _items(
                        partial(client.list_documents, kb_id)
                    ) if not item.get("deleted")
                )
                result.append({
                    "kb_id": kb_id, "name": kb["name"], "description": kb.get("description", ""),
                    "document_count": count, "active_version_id": kb.get("active_version_id"),
                })
            return result

    @server.tool()
    def search_kb(
        query: str, kb_ids: list[str] | None = None,
        top_k: Annotated[int, Field(ge=1, le=100)] = 8,
    ) -> dict[str, Any]:
        """Search immutable published snapshots and return located source passages."""
        with client_factory() as client:
            return client.search(query, _selection(kb_ids), _inference(client, profile_id), top_k)

    @server.tool()
    def ask_kb(
        question: str, kb_ids: list[str] | None = None, profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Ask a grounded question and return the outcome and structured citations."""
        with client_factory() as client:
            inference = _inference(client, profile_id or default_profile_id)
            if inference is None:
                raise ToolError("Set QA_MCP_PROFILE_ID or pass an inference profile ID")
            deadline = time.monotonic() + ANSWER_TIMEOUT
            response = client.ask(question, _selection(kb_ids), inference, wait_seconds=2.0)
            answer = response.get("answer")
            answer_id = (response.get("handle") or {}).get("answer_id") or (
                (answer or {}).get("answer_id")
            )
            while answer is None or answer["status"] == "pending":
                remaining = deadline - time.monotonic()
                if not answer_id or remaining <= 0:
                    raise ToolError(f"Answer timed out (answer_id={answer_id})")
                time.sleep(min(0.25, remaining))
                answer = client.get_answer(answer_id)
            status = answer["status"]
            if status in {"failed", "cancelled"}:
                raise ToolError(f"{status}: {answer.get('error_code') or answer_id}")
            mode = answer.get("answer_mode")
            if status == "completed" and mode in {"partial", "source_only"}:
                status = mode
            return {
                "answer_id": answer_id, "status": status, "text": answer.get("text", ""),
                "answer_points": answer.get("answer_points", []),
                "citations": answer.get("citations", []),
                "source_evidence": answer.get("source_evidence", []),
                "refusal_reason": answer.get("refusal_reason"),
            }

    @server.tool()
    def read_citation(answer_id: str, citation_id: str) -> dict[str, Any]:
        """Read bounded source context for a citation."""
        with client_factory() as client:
            return client.get_citation(answer_id, citation_id)

    @server.tool()
    def read_document(
        kb_id: str, document_id: str, revision_id: str | None = None,
    ) -> dict[str, str]:
        """Read the Markdown projection of one fixed document revision."""
        with client_factory() as client:
            detail = client.get_document(document_id, revision_id)
            if detail["document"]["kb_id"] != kb_id:
                raise ToolError("Document does not belong to the requested knowledge base")
            revision_id = detail["revision"]["revision_id"]
            return {
                "kb_id": kb_id, "document_id": document_id, "revision_id": revision_id,
                "markdown": client.get_document_markdown(document_id, revision_id),
            }

    default_profile_id = profile_id
    return server


def main() -> None:
    base_url = os.environ.get("QA_BASE_URL", "http://127.0.0.1:8000")
    credential = os.environ.get("QA_TOKEN")
    server = create_server(
        lambda: Client(base_url, credential=credential, timeout=10.0),
        profile_id=os.environ.get("QA_MCP_PROFILE_ID"),
    )
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
