"""Structure-aware, deterministic chunks with original source positions.

Splitting is delegated to the workspace ``docloc`` library; this module only
maps contract types to ``docloc`` types and back, keeping chunk identity,
locator semantics and the public API exactly as they were.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator

import docloc
from qa_contracts.knowledge import (
    Chunk,
    ChunkProfile,
    Locator,
    LocatorKind,
    ParsedBlock,
    ParsedDocument,
)

# Use the original budget tokens when rebuilding existing knowledge-base chunks.
_LEGACY_TOKENS = re.compile(r"[㐀-鿿]|[A-Za-z0-9_]+(?:[-./][A-Za-z0-9_]+)*|[^\w\s]", re.UNICODE)


class _KnowledgeBaseSplitter(docloc.Chunker):
    @staticmethod
    def _token_spans(text: str) -> Iterator[tuple[int, int]]:
        return (match.span() for match in _LEGACY_TOKENS.finditer(text))


def _options(profile: ChunkProfile) -> docloc.ChunkOptions:
    """Build the splitter options used for every document.

    ``min_word_ratio=0.2`` keeps PDF table-of-contents leaders out: they are
    pure punctuation ("... 49"), embedding them is useless for retrieval and
    some runtimes return NaN for the vector, which aborts a snapshot build.
    ``table_mode="row"`` keeps each table row together with its header.
    """
    return docloc.ChunkOptions(
        target_tokens=profile.target_tokens,
        overlap_tokens=profile.overlap_tokens,
        min_word_ratio=0.2,
        table_mode="row",
    )


def _to_docloc_locator(locator: Locator) -> docloc.Locator:
    """Translate a contract locator into its ``docloc`` counterpart.

    ``WORD_TABLE`` describes its table through ``paragraph`` while ``docloc``
    keeps it in ``table``. ``QA_FIELDS`` blocks are split as plain text lines;
    their original locator is restored verbatim on the produced chunks.
    """
    if locator.kind == LocatorKind.QA_FIELDS:
        kind = docloc.LocatorKind.TEXT_LINES
        paragraph, table = locator.paragraph, None
    elif locator.kind == LocatorKind.WORD_TABLE:
        kind = docloc.LocatorKind(locator.kind.value)
        paragraph, table = None, locator.paragraph
    else:
        kind = docloc.LocatorKind(locator.kind.value)
        paragraph, table = locator.paragraph, None
    return docloc.Locator(
        kind=kind,
        start_line=locator.start_line,
        end_line=locator.end_line,
        page=locator.page,
        sheet=locator.sheet,
        cell_range=locator.cell_range,
        paragraph=paragraph,
        heading=locator.heading,
        table=table,
    )


def _to_docloc_block(block: ParsedBlock) -> docloc.ParsedBlock:
    return docloc.ParsedBlock(text=block.text, locator=_to_docloc_locator(block.locator))


def _to_docloc_document(blocks: list[ParsedBlock]) -> docloc.ParsedDocument:
    return docloc.ParsedDocument(blocks=[_to_docloc_block(block) for block in blocks])


def _to_chunk(
    dchunk: docloc.Chunk,
    source_block: ParsedBlock,
    kb_id: str,
    version_id: str,
    revision_id: str,
    ordinal: int,
) -> Chunk:
    """Rebuild a contract chunk, preserving the source locator verbatim."""
    locator = source_block.locator
    if locator.kind in {LocatorKind.TEXT_LINES, LocatorKind.MARKDOWN_LINES}:
        locator = locator.model_copy(
            update={
                "start_line": dchunk.locator.start_line,
                "end_line": dchunk.locator.end_line,
            }
        )
    digest = dchunk.content_hash
    identity = hashlib.sha256(
        f"{kb_id}\0{version_id}\0{revision_id}\0{ordinal}\0{digest}".encode()
    ).hexdigest()
    return Chunk(
        chunk_id=identity,
        kb_id=kb_id,
        version_id=version_id,
        revision_id=revision_id,
        content_hash=digest,
        text=dchunk.text,
        locator=locator,
        ordinal=ordinal,
    )


class Chunker:
    """Thin adapter over ``docloc``; contract chunks keep their identity."""

    def split(
        self,
        document: ParsedDocument,
        *,
        kb_id: str,
        version_id: str,
        revision_id: str,
        profile: ChunkProfile,
    ) -> list[Chunk]:
        doc = _to_docloc_document(document.blocks)
        chunks: list[Chunk] = []
        for dchunk in _KnowledgeBaseSplitter().split(doc, _options(profile)):
            chunks.append(
                _to_chunk(
                    dchunk,
                    document.blocks[dchunk.block_index],
                    kb_id,
                    version_id,
                    revision_id,
                    len(chunks),
                )
            )
        return chunks

    def split_table(
        self,
        block: ParsedBlock,
        profile: ChunkProfile,
        *,
        kb_id: str,
        version_id: str,
        revision_id: str,
        start_ordinal: int = 0,
    ) -> list[Chunk]:
        """Keep table rows together with their header; never invent cell coordinates."""
        doc = _to_docloc_document([block])
        return [
            _to_chunk(
                dchunk,
                block,
                kb_id,
                version_id,
                revision_id,
                start_ordinal + ordinal,
            )
            for ordinal, dchunk in enumerate(_KnowledgeBaseSplitter().split(doc, _options(profile)))
        ]

    def map_locator(self, chunk: Chunk, source_blocks: list[ParsedBlock]) -> Locator:
        if chunk.locator.kind == LocatorKind.QA_FIELDS:
            for block in source_blocks:
                if block.locator == chunk.locator and chunk.text in block.text:
                    return chunk.locator
            raise ValueError("chunk is not mapped to a source block")

        doc = _to_docloc_document(source_blocks)
        locator = _to_docloc_locator(chunk.locator)
        for block_index in range(len(doc.blocks)):
            if source_blocks[block_index].locator.kind == LocatorKind.QA_FIELDS:
                continue
            candidate = docloc.Chunk(
                chunk_id=chunk.chunk_id,
                ordinal=chunk.ordinal,
                text=chunk.text,
                content_hash=chunk.content_hash,
                locator=locator,
                block_index=block_index,
            )
            try:
                docloc.verify_locator(candidate, doc)
            except docloc.ProvenanceError:
                continue
            return chunk.locator
        raise ValueError("chunk is not mapped to a source block")
