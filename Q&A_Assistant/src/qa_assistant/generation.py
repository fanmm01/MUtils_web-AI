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


class GeneratorFormatInvalid(EvidenceInsufficient):
    """A refused model output, carrying a content-free structural description.

    A grounded model copies corpus text verbatim, so the raw output must not be
    logged by default: the diagnostic log would become a corpus copy. The
    structure (length, JSON-ness, key names, fence/prose framing) is enough to
    identify the practical failure modes, and the raw excerpt stays available on
    the exception for an operator who explicitly enables excerpt logging.
    """

    #: Hard cap on the retained excerpt; enough to show JSON shape and key names.
    MAX_EXCERPT = 600

    def __init__(self, reason: str, excerpt: str) -> None:
        super().__init__(reason)
        self.excerpt = _excerpt(excerpt)
        self.shape = describe_output(excerpt)


def _excerpt(text: str) -> str:
    """One-line, control-free, bounded view of the offending model output."""
    collapsed = " ".join(str(text).split())
    if len(collapsed) > GeneratorFormatInvalid.MAX_EXCERPT:
        collapsed = collapsed[: GeneratorFormatInvalid.MAX_EXCERPT] + "…"
    return collapsed


def describe_output(raw: str) -> str:
    """Return a content-free description of a rejected model output.

    Deliberately reports only structural facts: length, whether it parses as
    JSON, the key set, fence/prose framing. Those are exactly the failure modes
    seen in practice (``citation`` vs ``citation_ids``, markdown fences, prose
    around the object) and none of them require logging the model's sentences.
    """
    collapsed = " ".join(str(raw).split())
    fenced = collapsed.startswith("```")
    candidate = collapsed
    if fenced:
        # Strip the fence so the *key names* remain diagnosable; the body itself
        # is still never logged.
        body = collapsed[3:]
        if body.lower().startswith("json"):
            body = body[4:]
        candidate = body.rsplit("```", 1)[0].strip()
    keys: list[str] = []
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        kind = "not_json"
    else:
        if isinstance(value, dict):
            keys = sorted(str(key) for key in value)
            kind = "object"
        elif isinstance(value, list):
            kind = "list"
        else:
            kind = type(value).__name__
    has_prose = bool(collapsed) and not collapsed.startswith(("{", "```"))
    return (
        f"len={len(collapsed)} kind={kind} keys={keys} fenced={fenced}"
        f" prose={has_prose}"
    )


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
            raise GeneratorFormatInvalid("generator_format_invalid", line) from exc
        if not isinstance(value, dict) or set(value) != {"text", "citation_ids"}:
            # A model that renames or adds keys (qwen3 sometimes emits
            # ``citation``) is not trusted to have cited real evidence; refuse
            # with a category instead of guessing or failing silently.
            raise GeneratorFormatInvalid("generator_format_invalid", line)
        if not isinstance(value["text"], str) or not value["text"].strip():
            raise GeneratorFormatInvalid("generator_format_invalid", line)
        citation_ids = value["citation_ids"]
        if (
            not isinstance(citation_ids, list)
            or not citation_ids
            or any(not isinstance(item, str) or not item for item in citation_ids)
            or len(citation_ids) != len(set(citation_ids))
        ):
            raise GeneratorFormatInvalid("generator_format_invalid", line)
        self._counter += 1
        return DraftSentence(
            sentence_id=f"draft-{self._counter}", text=value["text"], citation_ids=citation_ids
        )
