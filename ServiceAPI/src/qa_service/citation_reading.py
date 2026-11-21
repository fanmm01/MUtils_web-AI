"""Authorized reading context and full-document projection for citations.

Both the JSON citation detail (bounded context) and the HTML/Markdown reader
(full document) go through this module, so they always describe the same pinned
revision. Authorization is not reimplemented here: the caller has already run
``ConversationService.get_citation`` including its answer ownership, current KB
grant and the citation provenance checks.
"""

from __future__ import annotations

from dataclasses import dataclass

from kb_management.reading import (
    DEFAULT_AFTER,
    DEFAULT_BEFORE,
    ReadingProjection,
    build_context,
    build_projection,
)
from qa_contracts.answers import Citation, CitationReadingContext
from qa_contracts.errors import FeatureNotImplemented
from qa_contracts.knowledge import Chunk, Revision
from qa_contracts.operations import AccessScope
from qa_contracts.selection import ResolvedScope


@dataclass(slots=True)
class CitationReading:
    citation: Citation
    revision: Revision
    projection: ReadingProjection
    chunk: Chunk | None = None

    def context(
        self,
        *,
        before: int = DEFAULT_BEFORE,
        after: int = DEFAULT_AFTER,
    ) -> CitationReadingContext:
        return build_context(
            self.projection,
            self.chunk,
            quoted=self.citation.quote,
            before=before,
            after=after,
        )


class CitationReadingService:
    """Resolve the frozen reading projection behind one verified citation."""

    def __init__(self, reader: object | None = None) -> None:
        self._reader = reader

    def _require_reader(self) -> object:
        load = getattr(self._reader, "load_reading", None)
        if load is None:
            raise FeatureNotImplemented("citation reading projection")
        return self._reader  # type: ignore[return-value]

    async def for_citation(
        self,
        citation: Citation,
        scope: ResolvedScope,
        access: AccessScope,
    ) -> CitationReading:
        reader = self._require_reader()
        revision, projection = await reader.load_reading(  # type: ignore[attr-defined]
            citation.revision_id, scope, access
        )
        chunk = await self._load_chunk(citation, scope, access)
        return CitationReading(
            citation=citation,
            revision=revision,
            projection=projection,
            chunk=chunk,
        )

    async def _load_chunk(
        self,
        citation: Citation,
        scope: ResolvedScope,
        access: AccessScope,
    ) -> Chunk | None:
        loader = getattr(self._reader, "load_chunks", None)
        if loader is None:
            return None
        chunks = await loader([citation.chunk_id], scope, access)
        if len(chunks) != 1:
            return None
        chunk = chunks[0]
        if (
            chunk.chunk_id != citation.chunk_id
            or chunk.revision_id != citation.revision_id
            or chunk.content_hash != citation.content_hash
        ):
            return None
        return chunk

    @staticmethod
    def document_paths(answer_id: str, citation_id: str) -> tuple[str, str]:
        from urllib.parse import quote

        base = (
            f"/v1/answers/{quote(answer_id, safe='')}/citations/"
            f"{quote(citation_id, safe='')}/document"
        )
        return base, f"{base}?format=markdown"

    @staticmethod
    def full_markdown(reading: CitationReading) -> str:
        text = reading.projection.text
        if reading.projection.reading_format == "markdown":
            return text
        # A text projection is still a Markdown document; wrap it in a fence so
        # characters that merely look like Markdown are not reinterpreted.
        fence = "````"
        return f"{fence}text\n{text}\n{fence}\n"


def fallback_projection(revision: Revision, chunks: list[Chunk]) -> ReadingProjection:
    """Build a projection directly from a revision when no reader is wired."""
    return build_projection(revision, chunks)


class DocumentReadingService:
    """Preview and reader access for an explicit document revision.

    This is the content-management path, not the answer path: it intentionally
    does not require a Citation. It does require an explicit revision that
    belongs to the requested document and the current KB grant; it never falls
    back to the latest revision.
    """

    def __init__(self, content: object | None = None, reader: object | None = None) -> None:
        self._content = content
        self._reader = reader

    async def _load(self, document_id: str, revision_id: str) -> tuple[object, Revision]:
        getter = getattr(self._content, "get", None)
        if getter is None:
            raise FeatureNotImplemented("document reading")
        detail = await getter(document_id, revision_id)
        revision = getattr(detail, "revision", None)
        if revision is None or revision.revision_id != revision_id:
            raise FeatureNotImplemented("document reading")
        return detail, revision

    async def preview(
        self,
        document_id: str,
        revision_id: str,
        *,
        title: str,
        kb_name: str,
        kb_id: str,
    ):
        from kb_management.reading import preview_context

        detail, revision = await self._load(document_id, revision_id)
        chunks = await self._chunks(revision)
        projection = build_projection(revision, chunks)
        context = preview_context(projection)
        return detail, revision, projection, context

    async def full(
        self, document_id: str, revision_id: str
    ) -> tuple[object, Revision, ReadingProjection]:
        detail, revision = await self._load(document_id, revision_id)
        chunks = await self._chunks(revision)
        return detail, revision, build_projection(revision, chunks)

    async def _chunks(self, revision: Revision) -> list[Chunk]:
        loader = getattr(self._reader, "load_chunks_for_revision", None)
        if loader is not None:
            return list(await loader(revision))
        return []

    @staticmethod
    def preview_path(document_id: str, revision_id: str) -> str:
        from urllib.parse import quote

        return (
            f"/v1/documents/{quote(document_id, safe='')}/preview"
            f"?revision_id={quote(revision_id, safe='')}"
        )

    @staticmethod
    def reading_path(document_id: str, revision_id: str) -> str:
        from urllib.parse import quote

        return (
            f"/v1/documents/{quote(document_id, safe='')}/read"
            f"?revision_id={quote(revision_id, safe='')}"
        )
