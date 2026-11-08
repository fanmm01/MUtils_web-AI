from __future__ import annotations

import json
from collections.abc import AsyncIterator

from qa_contracts.answers import DraftFragment, DraftSentence, GenerationRequest
from qa_contracts.errors import EvidenceInsufficient
from qa_contracts.models import RoleBinding


def _split_complete_objects(text: str) -> tuple[list[str], str] | None:
    """Split concatenated JSON objects into complete texts plus the tail.

    ``None`` means no complete object is available yet, so the buffer keeps
    waiting instead of emitting a fragment before its closing brace arrives.
    """
    decoder = json.JSONDecoder()
    objects: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        try:
            _value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            if not objects:
                return None
            return objects, text[index:]
        objects.append(text[index:end])
        index = end
    if not objects:
        return None
    return objects, ""


class GroundedGenerator:
    def __init__(self, *, generator: object) -> None:
        self._generator = generator

    async def generate(
        self, request: GenerationRequest, binding: RoleBinding
    ) -> AsyncIterator[DraftSentence]:
        if not isinstance(request, GenerationRequest) or binding.role.value != "generator":
            raise ValueError("generation requires a pinned request and generator role binding")
        buffer = SentenceBuffer()
        async for fragment in self._generator.stream(request, binding):
            for sentence in buffer.feed(fragment):
                yield sentence
        for sentence in buffer.finish():
            yield sentence


class SentenceBuffer:
    """Decode complete JSONL sentences without inventing citation identities."""

    def __init__(self) -> None:
        self._pending = ""
        self._counter = 0

    def feed(self, fragment: DraftFragment) -> list[DraftSentence]:
        if not isinstance(fragment, DraftFragment):
            raise TypeError("sentence buffering accepts DraftFragment values only")
        self._pending += fragment.text
        sentences: list[DraftSentence] = []
        # Models do not reliably put one object per line: qwen3 also emits two
        # complete objects on one line. Emit every *complete* object and keep
        # the trailing partial text so a valid answer is not failed by framing.
        while True:
            split = _split_complete_objects(self._pending)
            if split is None:
                break
            objects, remainder = split
            self._pending = remainder
            sentences.extend(self._decode(text) for text in objects)
            if not remainder.strip():
                break
        return sentences

    def finish(self) -> list[DraftSentence]:
        pending = self._pending.strip()
        self._pending = ""
        if not pending:
            return []
        split = _split_complete_objects(pending)
        if split is not None and not split[1].strip():
            return [self._decode(text) for text in split[0]]
        return [self._decode(pending)]

    def _decode(self, line: str) -> DraftSentence:
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EvidenceInsufficient("generator_format_invalid") from exc
        if not isinstance(value, dict) or set(value) != {"text", "citation_ids"}:
            # A model that renames or adds keys (qwen3 sometimes emits
            # ``citation``) is not trusted to have cited real evidence; refuse
            # with a category instead of guessing or failing silently.
            raise EvidenceInsufficient("generator_format_invalid")
        if not isinstance(value["text"], str) or not value["text"].strip():
            raise EvidenceInsufficient("generator_format_invalid")
        citation_ids = value["citation_ids"]
        if (
            not isinstance(citation_ids, list)
            or not citation_ids
            or any(not isinstance(item, str) or not item for item in citation_ids)
            or len(citation_ids) != len(set(citation_ids))
        ):
            raise EvidenceInsufficient("generator_format_invalid")
        self._counter += 1
        return DraftSentence(
            sentence_id=f"draft-{self._counter}", text=value["text"], citation_ids=citation_ids
        )
