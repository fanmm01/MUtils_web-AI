"""Thin HTTP client for the Q&A assistant API.

The client only transports requests and decodes responses. It never re-implements
retrieval, selection, versioning or import rules, and it cannot bypass install
confirmation.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from qa_contracts.errors import APIErrorResponse, ErrorCode, ErrorDetail

from .sse import SSEEvent, decode_sse


class QAError(Exception):
    """Transport-independent error carrying the stable API error fields."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 0,
        details: list[ErrorDetail] | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or []
        self.request_id = request_id

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    @classmethod
    def from_response(cls, status: int, payload: Any, request_id: str | None) -> QAError:
        try:
            parsed = APIErrorResponse.model_validate(payload)
        except Exception:
            return cls(
                ErrorCode.INTERNAL_ERROR.value,
                "the server returned an unrecognized error payload",
                status=status,
                request_id=request_id,
            )
        return cls(
            parsed.error.code.value,
            parsed.error.message,
            status=status,
            details=parsed.error.details,
            request_id=parsed.request_id or request_id,
        )


class Client:
    """Synchronous client. ``base_url`` must point at a trusted server."""

    def __init__(
        self,
        base_url: str,
        credential: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {"Accept": "application/json"}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), headers=headers, timeout=timeout, transport=transport
        )

    # -- plumbing ---------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | None = None,
        timeout: httpx.Timeout | float | None = None,
        raw_text: bool = False,
        accept_status: tuple[int, ...] = (),
        on_response: Callable[[httpx.Headers], None] | None = None,
    ) -> Any:
        request_options = {"timeout": timeout} if timeout is not None else {}
        response = self._http.request(
            method, path, json=json,
            params={k: v for k, v in params.items() if v is not None} if params else None,
            headers=headers, content=content,
            **request_options,
        )
        request_id = response.headers.get("X-Request-ID")
        if on_response is not None:
            on_response(response.headers)
        if response.status_code >= 400 and response.status_code not in accept_status:
            raise QAError.from_response(response.status_code, _json_or_none(response), request_id)
        return response.text if raw_text else _json_or_none(response)

    def _get(self, path: str, **kwargs: Any) -> Any:
        return self._request("GET", path, **kwargs)

    def _post(self, path: str, **kwargs: Any) -> Any:
        return self._request("POST", path, **kwargs)

    # -- system -----------------------------------------------------------
    def health(self) -> dict[str, Any]:
        return self._get("/healthz")

    def readiness(self) -> dict[str, Any]:
        return self._get("/readyz", accept_status=(503,))

    def capabilities(self) -> dict[str, Any]:
        return self._get("/v1/capabilities")

    # -- knowledge base ---------------------------------------------------
    def create_kb(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post("/v1/kbs", json=body)

    def list_kbs(self, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        return self._get("/v1/kbs", params={"limit": limit, "cursor": cursor})

    def get_kb(self, kb_id: str) -> dict[str, Any]:
        return self._get(f"/v1/kbs/{_seg(kb_id, 'kb_id')}")

    def update_kb(
        self,
        kb_id: str,
        body: Mapping[str, Any],
        expected_etag: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "PATCH",
            f"/v1/kbs/{_seg(kb_id, 'kb_id')}",
            json=body,
            params={"expected_etag": expected_etag},
        )

    def delete_kb(self, kb_id: str, expected_etag: str | None = None) -> None:
        self._request(
            "DELETE",
            f"/v1/kbs/{_seg(kb_id, 'kb_id')}",
            params={"expected_etag": expected_etag},
        )

    def publish_kb(
        self, kb_id: str, body: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        return self._post(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/publish", json=dict(body or {}))

    # -- content ----------------------------------------------------------
    def create_document(self, kb_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/documents", json=body)

    def list_documents(
        self, kb_id: str, limit: int = 50, cursor: str | None = None
    ) -> dict[str, Any]:
        return self._get(
            f"/v1/kbs/{_seg(kb_id, 'kb_id')}/documents",
            params={"limit": limit, "cursor": cursor},
        )

    def get_document(self, document_id: str, revision_id: str | None = None) -> dict[str, Any]:
        params = {"revision_id": revision_id} if revision_id is not None else None
        return self._get(f"/v1/documents/{_seg(document_id, 'document_id')}", params=params)

    def list_document_chunks(
        self,
        document_id: str,
        revision_id: str,
        limit: int = 50,
        cursor: int | str | None = None,
    ) -> dict[str, Any]:
        return self._get(
            f"/v1/documents/{_seg(document_id, 'document_id')}/chunks",
            params={"revision_id": revision_id, "limit": limit, "cursor": cursor},
        )

    def get_document_markdown(self, document_id: str, revision_id: str) -> str:
        return self._get(
            f"/v1/documents/{_seg(document_id, 'document_id')}/read",
            params={"revision_id": revision_id, "format": "markdown"},
            raw_text=True,
        )

    def update_document(self, document_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/v1/documents/{_seg(document_id, 'document_id')}", json=body
        )

    def delete_document(self, document_id: str, expected_revision_id: str | None = None) -> Any:
        return self._request(
            "DELETE",
            f"/v1/documents/{_seg(document_id, 'document_id')}",
            params={"expected_revision_id": expected_revision_id},
        )

    def create_qa(self, kb_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/qa-pairs", json=body)

    def list_qa(self, kb_id: str, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        return self._get(
            f"/v1/kbs/{_seg(kb_id, 'kb_id')}/qa-pairs",
            params={"limit": limit, "cursor": cursor},
        )

    def get_qa(self, qa_id: str) -> dict[str, Any]:
        return self._get(f"/v1/qa-pairs/{_seg(qa_id, 'qa_id')}")

    def update_qa(self, qa_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/v1/qa-pairs/{_seg(qa_id, 'qa_id')}", json=body)

    def delete_qa(self, qa_id: str, expected_revision_id: str | None = None) -> Any:
        return self._request(
            "DELETE",
            f"/v1/qa-pairs/{_seg(qa_id, 'qa_id')}",
            params={"expected_revision_id": expected_revision_id},
        )

    # -- imports and versions --------------------------------------------
    def begin_upload(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post("/v1/uploads", json=body)

    def put_upload_file(self, batch_id: str, relative_path: str, data: bytes) -> None:
        self._request(
            "PUT",
            f"/v1/uploads/{_seg(batch_id, 'batch_id')}/files",
            params={"relative_path": relative_path},
            headers={"Content-Type": "application/octet-stream"},
            content=data,
        )

    def complete_upload(self, batch_id: str) -> dict[str, Any]:
        return self._post(f"/v1/uploads/{_seg(batch_id, 'batch_id')}/complete")

    def import_url(self, kb_id: str, url: str) -> dict[str, Any]:
        return self._post(
            f"/v1/kbs/{_seg(kb_id, 'kb_id')}/imports/url", json={"url": url}, timeout=120.0
        )

    def preview_import(self, kb_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/imports/preview", json=body)

    def import_documents(self, kb_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/imports", json=body)

    def resolve_import_conflicts(
        self, kb_id: str, preview_id: str, body: Mapping[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        if not idempotency_key.strip():
            raise ValueError("Idempotency-Key is required")
        return self._post(
            f"/v1/kbs/{_seg(kb_id, 'kb_id')}/imports/{_seg(preview_id, 'preview_id')}/resolve",
            json=body,
            headers={"Idempotency-Key": idempotency_key},
        )

    def sync_source(
        self,
        source_id: str,
        body: Mapping[str, Any] | None = None,
        mode: str = "merge",
        stage: bool = False,
    ) -> dict[str, Any]:
        return self._post(
            f"/v1/sources/{_seg(source_id, 'source_id')}/sync",
            json=dict(body or {}),
            params={"mode": mode, "stage": stage},
        )

    # -- sources ----------------------------------------------------------
    def create_source(self, kb_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/sources", json=body)

    def list_sources(self, kb_id: str) -> list[dict[str, Any]]:
        return self._get(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/sources")

    def get_watch_state(self, source_id: str) -> dict[str, Any]:
        return self._get(f"/v1/sources/{_seg(source_id, 'source_id')}/watch-state")

    def get_source(self, source_id: str) -> dict[str, Any]:
        return self._get(f"/v1/sources/{_seg(source_id, 'source_id')}")

    def update_source(self, source_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/v1/sources/{_seg(source_id, 'source_id')}", json=body
        )

    def delete_source(self, source_id: str) -> None:
        self._request("DELETE", f"/v1/sources/{_seg(source_id, 'source_id')}")

    def list_roots(self) -> list[str]:
        return self._get("/v1/source-roots")

    def scan_root(self, root_id: str) -> dict[str, Any]:
        return self._post(f"/v1/source-roots/{_seg(root_id, 'root_id')}/scan")

    def list_versions(self, kb_id: str) -> list[dict[str, Any]]:
        return self._get(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/versions")

    def get_version(self, version_id: str) -> dict[str, Any]:
        return self._get(f"/v1/versions/{_seg(version_id, 'version_id')}")

    def version_diff(self, kb_id: str, left: str, right: str) -> dict[str, Any]:
        return self._get(
            f"/v1/kbs/{_seg(kb_id, 'kb_id')}/version-diff",
            params={"left": left, "right": right},
        )

    def publish_version(self, version_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(
            f"/v1/versions/{_seg(version_id, 'version_id')}/publish", json=body
        )

    def rollback(self, kb_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(f"/v1/kbs/{_seg(kb_id, 'kb_id')}/rollback", json=body)

    # -- search / ask -----------------------------------------------------
    def search(
        self, question: str, selection: Mapping[str, Any] | None = None,
        inference: Mapping[str, Any] | None = None, top_k: int = 10,
    ) -> dict[str, Any]:
        return self._post(
            "/v1/search",
            json={
                "question": question,
                "selection": selection,
                "inference": inference,
                "top_k": top_k,
            },
        )

    def ask(
        self,
        question: str,
        selection: Mapping[str, Any] | None = None,
        inference: Mapping[str, Any] | None = None,
        session_id: str | None = None,
        idempotency_key: str | None = None,
        wait_seconds: float = 30.0,
    ) -> dict[str, Any]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        # A server wait equal to the default read timeout can expire in transit.
        # Preserve connect/write/pool settings and leave a bounded read margin.
        timeout = httpx.Timeout(self._http.timeout)
        if timeout.read is not None:
            timeout.read = max(timeout.read, wait_seconds + 5.0)
        return self._post(
            "/v1/ask",
            json={
                "question": question,
                "selection": selection,
                "inference": inference,
                "session_id": session_id,
                "wait_seconds": wait_seconds,
            },
            headers=headers,
            timeout=timeout,
        )

    def create_session(
        self,
        selection: Mapping[str, Any] | None = None,
        inference: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._post(
            "/v1/sessions", json={"selection": selection, "inference": inference}
        )

    def submit_answer(
        self,
        session_id: str,
        question: str,
        selection: Mapping[str, Any] | None = None,
        inference: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._post(
            f"/v1/sessions/{_seg(session_id, 'session_id')}/answers",
            json={"question": question, "selection": selection, "inference": inference},
            headers=headers,
        )

    def get_answer(self, answer_id: str) -> dict[str, Any]:
        return self._get(f"/v1/answers/{_seg(answer_id, 'answer_id')}")

    def cancel_answer(self, answer_id: str) -> dict[str, Any]:
        return self._post(f"/v1/answers/{_seg(answer_id, 'answer_id')}/cancel")

    def get_citation(self, answer_id: str, citation_id: str) -> dict[str, Any]:
        return self._get(
            f"/v1/answers/{_seg(answer_id, 'answer_id')}"
            f"/citations/{_seg(citation_id, 'citation_id')}"
        )

    def get_citation_markdown(self, answer_id: str, citation_id: str) -> str:
        """Full fixed-revision Markdown for one authorized citation."""
        return self._request(
            "GET",
            f"/v1/answers/{_seg(answer_id, 'answer_id')}"
            f"/citations/{_seg(citation_id, 'citation_id')}/document",
            params={"format": "markdown"},
            raw_text=True,
        )

    def citation_document_url(
        self, answer_id: str, citation_id: str, *, markdown: bool = False
    ) -> str:
        """Canonical absolute URL; never includes a credential."""
        path = (
            f"/v1/answers/{_seg(answer_id, 'answer_id')}"
            f"/citations/{_seg(citation_id, 'citation_id')}/document"
        )
        if markdown:
            path += "?" + urlencode({"format": "markdown"})
        return str(self._http.base_url).rstrip("/") + path

    def get_document_preview(
        self, document_id: str, revision_id: str
    ) -> dict[str, Any]:
        return self._get(
            f"/v1/documents/{_seg(document_id, 'document_id')}/preview",
            params={"revision_id": revision_id},
        )

    def document_reading_url(self, document_id: str, revision_id: str) -> str:
        query = urlencode({"revision_id": revision_id})
        return (
            str(self._http.base_url).rstrip("/")
            + f"/v1/documents/{_seg(document_id, 'document_id')}/read?{query}"
        )

    def get_history(self, session_id: str) -> list[dict[str, Any]]:
        return self._get(f"/v1/sessions/{_seg(session_id, 'session_id')}/history")

    # -- selection --------------------------------------------------------
    def get_knowledge_catalog(self, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        return self._get("/v1/knowledge-catalog", params={"limit": limit, "cursor": cursor})

    def preview_selection(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post("/v1/knowledge-selection/preview", json=body)

    def get_session_selection(self, session_id: str) -> dict[str, Any]:
        return self._get(f"/v1/sessions/{_seg(session_id, 'session_id')}/selection")

    def set_session_selection(self, session_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/v1/sessions/{_seg(session_id, 'session_id')}/selection", json=body
        )

    # -- inference / models ----------------------------------------------
    def get_session_inference(self, session_id: str) -> dict[str, Any]:
        return self._get(f"/v1/sessions/{_seg(session_id, 'session_id')}/inference")

    def set_session_inference(self, session_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/v1/sessions/{_seg(session_id, 'session_id')}/inference", json=body
        )

    def model_capabilities(self) -> dict[str, Any]:
        return self._get("/v1/models/capabilities")

    def discover_runtimes(self, target_ids: list[str]) -> dict[str, Any]:
        return self._post("/v1/models/discovery", json={"target_ids": target_ids})

    def list_runtimes(self) -> list[dict[str, Any]]:
        return self._get("/v1/models/runtimes")

    def list_models(self, **query: Any) -> dict[str, Any]:
        return self._get("/v1/models", params=query)

    def get_model(self, model_id: str) -> dict[str, Any]:
        return self._get(f"/v1/models/{_seg(model_id, 'model_id')}")

    def list_profiles(self) -> dict[str, Any]:
        return self._get("/v1/inference-profiles")

    def get_profile(self, profile_id: str, revision: str | None = None) -> dict[str, Any]:
        params = {"revision": revision} if revision is not None else None
        return self._get(
            f"/v1/inference-profiles/{_seg(profile_id, 'profile_id')}", params=params
        )

    def put_profile(self, body: Mapping[str, Any], profile_id: str | None = None) -> Any:
        if profile_id is None:
            return self._post("/v1/inference-profiles", json=body)
        return self._request(
            "PUT", f"/v1/inference-profiles/{_seg(profile_id, 'profile_id')}", json=body
        )

    def disable_profile(self, profile_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(
            f"/v1/inference-profiles/{_seg(profile_id, 'profile_id')}/disable", json=body
        )

    def preview_install(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post("/v1/model-installs/preview", json=body)

    def confirm_install(
        self, body: Mapping[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        # Only a preview reference is accepted; there is no bypass method.
        if not idempotency_key.strip():
            raise ValueError("Idempotency-Key is required")
        return self._post(
            "/v1/model-installs", json=body, headers={"Idempotency-Key": idempotency_key}
        )

    def verify_model(
        self, model_id: str, body: Mapping[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        if not idempotency_key.strip():
            raise ValueError("Idempotency-Key is required")
        return self._post(
            f"/v1/models/{_seg(model_id, 'model_id')}/verifications",
            json=body,
            headers={"Idempotency-Key": idempotency_key},
        )

    # -- jobs -------------------------------------------------------------
    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._get(f"/v1/jobs/{_seg(job_id, 'job_id')}")

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        return self._post(f"/v1/jobs/{_seg(job_id, 'job_id')}/cancel")

    def resume_job(self, job_id: str) -> dict[str, Any]:
        """Continue an install whose outcome is unknown; reconcile decides."""
        return self._post(f"/v1/jobs/{_seg(job_id, 'job_id')}/resume")

    def job_events(self, job_id: str, last_id: int | None = None) -> Iterator[dict[str, Any]]:
        headers = {"Last-Event-ID": str(last_id)} if last_id is not None else None
        return iter(self._get(f"/v1/jobs/{_seg(job_id, 'job_id')}/events", headers=headers))

    def subscribe_answer(self, answer_id: str, after: int | None = None) -> Iterator[SSEEvent]:
        headers = {"Accept": "text/event-stream"}
        if after:
            headers["Last-Event-ID"] = str(after)
        path = f"/v1/answers/{_seg(answer_id, 'answer_id')}/events"
        with self._http.stream("GET", path, headers=headers) as r:
            _raise_for_stream(r)
            if not r.headers.get("content-type", "").lower().startswith("text/event-stream"):
                raise QAError("INTERNAL_ERROR", "expected text/event-stream answer events")
            yield from decode_sse(r.iter_bytes())

    def subscribe_job(self, job_id: str, after: int | None = None) -> Iterator[SSEEvent]:
        headers = {"Accept": "text/event-stream"}
        if after:
            headers["Last-Event-ID"] = str(after)
        path = f"/v1/jobs/{_seg(job_id, 'job_id')}/events"
        with self._http.stream("GET", path, headers=headers) as r:
            _raise_for_stream(r)
            if not r.headers.get("content-type", "").lower().startswith("text/event-stream"):
                raise QAError("INTERNAL_ERROR", "expected text/event-stream job events")
            yield from decode_sse(r.iter_bytes())

    # -- feedback ---------------------------------------------------------
    def submit_feedback(self, answer_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._post(
            f"/v1/answers/{_seg(answer_id, 'answer_id')}/feedback", json=body
        )

    def list_issues(self, **query: Any) -> list[dict[str, Any]]:
        return self._get("/v1/issues", params=query)

    def list_issues_page(self, **query: Any) -> dict[str, Any]:
        """Issues plus pagination and stats headers (`X-Next-Cursor`, `X-Issue-Stats`)."""
        next_cursor: str | None = None
        stats: dict[str, Any] | None = None

        def capture(headers: httpx.Headers) -> None:
            nonlocal next_cursor, stats
            next_cursor = headers.get("X-Next-Cursor") or None
            raw_stats = headers.get("X-Issue-Stats")
            if raw_stats:
                try:
                    parsed = json.loads(raw_stats)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    stats = parsed

        items = self._get("/v1/issues", params=query, on_response=capture)
        return {
            "items": items if isinstance(items, list) else [],
            "next_cursor": next_cursor,
            "stats": stats,
        }

    def get_issue(self, issue_id: str) -> dict[str, Any]:
        return self._get(f"/v1/issues/{_seg(issue_id, 'issue_id')}")

    def resolve_issue(
        self, issue_id: str, body: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self._request("PATCH", f"/v1/issues/{_seg(issue_id, 'issue_id')}", json=body)

    def retest_issue(
        self,
        issue_id: str,
        body: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self._post(
            f"/v1/issues/{_seg(issue_id, 'issue_id')}/retest",
            json=dict(body or {}),
            headers=headers,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _seg(value: str, name: str = "path segment") -> str:
    """Validate and percent-encode one URL path segment."""
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise ValueError(
            f"invalid {name}: must be a non-empty path segment other than '.' or '..'"
        )
    return quote(value, safe="")


def _json_or_none(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        # A proxy or crash page must not surface raw HTML/stack text to callers.
        return None


def _raise_for_stream(response: httpx.Response) -> None:
    if response.status_code >= 400:
        response.read()
        raise QAError.from_response(
            response.status_code, _json_or_none(response), response.headers.get("X-Request-ID")
        )
