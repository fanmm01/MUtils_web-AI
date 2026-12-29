"""PDF document parsing via pypdf with optional OCRHook integration."""

from __future__ import annotations

import importlib.util
import io
import re
import zlib
from typing import Any

from docloc.errors import ErrorCode, ParseError
from docloc.models import Locator, LocatorKind, ParsedBlock, ParsedDocument
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    OCRHook,
    ParseOptions,
    ParserCapability,
    compute_decompression_limit,
    missing_dependency_hint,
)

_INSTALL_HINT = missing_dependency_hint("pypdf")
_PDF_OUTPUT_FLOOR = 512 * 1024
_PDF_OUTPUT_RATIO = 20
_PDF_MAX_XOBJECT_DEPTH = 16
_PDF_MAX_FORM_INVOCATIONS = 1_000
_PDF_FORM_OUTPUT_FLOOR = 64 * 1024
_PDF_FORM_MIN_BYTES = 128
_PDF_OUTER_RE = re.compile(
    rb"%[^\r\n]*|<<|>>|<[0-9A-Fa-f\s]*>"
    rb"|/[^\x00\t\n\x0c\r ()<>[\]{}/%]*"
    rb"|[^\x00\t\n\x0c\r ()<>[\]{}/%]+"
    rb"|[()\[\]]"
)
_PDF_STRING_SCAN_RE = re.compile(rb"\\.|[()]", re.DOTALL)
_PDF_NAME_HEX_RE = re.compile(rb"#([0-9A-Fa-f]{2})")


class _PdfTextBudgetExceeded(BaseException):
    """Internal abort signal escaping pypdf's broad ``except Exception`` handlers."""


def _bounded_flate_decompress(raw: bytes, limit: int) -> bytes | None:
    """Decompress a FlateDecode stream bounded strictly to ``limit`` output bytes."""
    if limit < 0:
        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

    def _try_decompress(payload: bytes, wbits: int) -> bytes:
        decomp = zlib.decompressobj(wbits)
        out = decomp.decompress(payload, limit + 1)
        if len(out) > limit or decomp.unconsumed_tail:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        tail = decomp.flush(limit + 1 - len(out))
        if len(out) + len(tail) > limit:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        return out + tail

    try:
        return _try_decompress(raw, zlib.MAX_WBITS)
    except ParseError:
        raise
    except zlib.error:
        for wbits in (zlib.MAX_WBITS | 32, -zlib.MAX_WBITS):
            try:
                return _try_decompress(raw, wbits)
            except ParseError:
                raise
            except zlib.error:
                continue
        for trim in range(1, min(9, len(raw))):
            try:
                return _try_decompress(raw[:-trim], zlib.MAX_WBITS)
            except ParseError:
                raise
            except zlib.error:
                continue
        return None


def _bounded_runlength_decompress(raw: bytes, limit: int) -> bytes:
    """Decompress PDF RunLengthDecode stream bounded strictly to ``limit`` bytes."""
    out = bytearray()
    pos = 0
    total = len(raw)
    while pos < total:
        length = raw[pos]
        pos += 1
        if length == 128:
            break
        if length < 128:
            count = length + 1
            if len(out) + count > limit:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
            out.extend(raw[pos : pos + count])
            pos += count
        else:
            count = 257 - length
            if pos >= total:
                break
            if len(out) + count > limit:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
            out.extend(bytes([raw[pos]]) * count)
            pos += 1
    return bytes(out)


def _raw_dict_get(mapping: Any, key: str) -> Any:
    if hasattr(mapping, "raw_get"):
        return mapping.raw_get(key) if key in mapping else None
    return mapping.get(key)


def _stream_filters(stream: Any) -> list[str]:
    filter_obj = _raw_dict_get(stream, "/Filter")
    if hasattr(filter_obj, "get_object"):
        filter_obj = filter_obj.get_object()
    if filter_obj is None:
        return []
    if isinstance(filter_obj, list | tuple):
        result: list[str] = []
        for item in filter_obj:
            resolved = item.get_object() if hasattr(item, "get_object") else item
            if resolved is not None:
                result.append(str(resolved))
        return result
    return [str(filter_obj)]


def _decode_pdf_name(raw_name: bytes) -> str:
    """Decode a PDF name token including ``#XX`` hex escapes."""
    unescaped = (
        _PDF_NAME_HEX_RE.sub(lambda match: bytes([int(match.group(1), 16)]), raw_name)
        if b"#" in raw_name
        else raw_name
    )
    try:
        return unescaped.decode("utf-8")
    except UnicodeDecodeError:
        return unescaped.decode("latin-1")


def _count_form_do_invocations(
    data: bytes,
    allowed_names: set[str] | None,
) -> dict[str, int]:
    """Count ``/<Name> Do`` invocations in a decoded PDF content stream."""
    if b"Do" not in data:
        return {}
    counts: dict[str, int] = {}
    prev_name: bytes | None = None
    pos = 0
    length = len(data)
    while pos < length:
        match = _PDF_OUTER_RE.search(data, pos)
        if match is None:
            break
        pos = match.end()
        tok = match.group(0)
        first = tok[0]
        if first == 0x25:  # '%' comment: transparent between operand and operator
            continue
        if first == 0x28:  # '(' literal string: skip balanced parens with backslash escapes
            prev_name = None
            depth = 1
            for smatch in _PDF_STRING_SCAN_RE.finditer(data, pos):
                stok = smatch.group(0)
                if stok == b"(":
                    depth += 1
                elif stok == b")":
                    depth -= 1
                    if depth == 0:
                        pos = smatch.end()
                        break
            else:
                break
            continue
        if first == 0x2F:  # '/' PDF name
            prev_name = tok
            continue
        if tok == b"Do" and prev_name is not None:
            name = _decode_pdf_name(prev_name)
            if allowed_names is None or name in allowed_names:
                counts[name] = counts.get(name, 0) + 1
            prev_name = None
            continue
        prev_name = None
    return counts


def _decode_pdf_stream_bounded(
    stream: Any,
    remaining: int,
    filters_mod: Any,
    limit_err_cls: type[Exception],
) -> bytes:
    """Return decompressed bytes of one PDF stream, failing closed if > ``remaining``."""
    if remaining < 0:
        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
    raw = getattr(stream, "_data", None)
    if not isinstance(raw, bytes | bytearray):
        return b""
    buf = bytes(raw)
    filters = _stream_filters(stream)
    if not filters:
        if len(buf) > remaining:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        return buf

    for flt in filters:
        if flt in ("/FlateDecode", "/Fl"):
            decoded = _bounded_flate_decompress(buf, remaining)
            if decoded is None:
                break
            buf = decoded
        elif flt in ("/ASCIIHexDecode", "/AHx"):
            try:
                buf = bytes(filters_mod.ASCIIHexDecode.decode(buf))
            except Exception:
                break
            if len(buf) > remaining:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        elif flt in ("/ASCII85Decode", "/A85"):
            try:
                buf = bytes(filters_mod.ASCII85Decode.decode(buf))
            except Exception:
                break
            if len(buf) > remaining:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        elif flt in ("/RunLengthDecode", "/RL"):
            buf = _bounded_runlength_decompress(buf, remaining)
        elif flt in ("/LZWDecode", "/LZW"):
            lzw_codec = getattr(filters_mod, "_LzwCodec", None)
            if lzw_codec is None:
                break
            try:
                buf = bytes(lzw_codec(max_output_length=remaining).decode(buf))
            except limit_err_cls as exc:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE) from exc
            except Exception:
                break
            if len(buf) > remaining:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        else:
            break
    if len(buf) > remaining:
        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
    return buf


def _deref_object(obj: Any, indirect_cls: type[Any]) -> Any:
    """Resolve chained indirect PDF references with a hop cap."""
    current = obj
    for _ in range(16):
        if not isinstance(current, indirect_cls):
            return current
        current = current.get_object()
    raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)


def _resolve_resources_dict(
    obj: Any,
    dict_cls: type[Any],
    indirect_cls: type[Any],
) -> Any:
    """Resolve ``/Resources`` directly or via ``/Parent`` inheritance, rejecting cycles."""
    current = _deref_object(obj, indirect_cls)
    visited: set[int] = set()
    while isinstance(current, dict_cls):
        cur_id = id(current)
        if cur_id in visited:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        visited.add(cur_id)
        resources_ref = _raw_dict_get(current, "/Resources")
        if resources_ref is not None:
            resources = _deref_object(resources_ref, indirect_cls)
            return resources if isinstance(resources, dict_cls) else None
        parent_ref = _raw_dict_get(current, "/Parent")
        if parent_ref is None:
            return None
        current = _deref_object(parent_ref, indirect_cls)
    return None


def _extract_form_xobjects(
    resources: Any,
    dict_cls: type[Any],
    indirect_cls: type[Any],
    stream_cls: type[Any],
) -> dict[str, tuple[tuple[int, int], Any]]:
    """Return ``{name: (obj_key, form_stream)}`` for every ``/Form`` XObject in ``resources``."""
    if not isinstance(resources, dict_cls):
        return {}
    xobjects_ref = _raw_dict_get(resources, "/XObject")
    if xobjects_ref is None:
        return {}
    xobjects = _deref_object(xobjects_ref, indirect_cls)
    if not isinstance(xobjects, dict_cls):
        return {}
    forms: dict[str, tuple[tuple[int, int], Any]] = {}
    for key in xobjects:
        xobj_ref = _raw_dict_get(xobjects, key)
        xobj = _deref_object(xobj_ref, indirect_cls)
        if not isinstance(xobj, stream_cls):
            continue
        subtype = _deref_object(_raw_dict_get(xobj, "/Subtype"), indirect_cls)
        if str(subtype) != "/Form":
            continue
        obj_key = (
            (xobj_ref.idnum, xobj_ref.generation)
            if isinstance(xobj_ref, indirect_cls)
            else (-1, id(xobj))
        )
        forms[str(key)] = (obj_key, xobj)
    return forms


def _iter_content_streams(
    page: Any,
    array_cls: type[Any],
    indirect_cls: type[Any],
) -> list[Any]:
    """Return page ``/Contents`` stream references in execution order."""
    contents = _raw_dict_get(page, "/Contents")
    if contents is None:
        return []
    if isinstance(contents, indirect_cls):
        resolved = _deref_object(contents, indirect_cls)
        if isinstance(resolved, array_cls):
            return list(resolved)
        return [contents]
    if isinstance(contents, array_cls):
        return list(contents)
    return [contents]


def _enforce_pdf_stream_budget(
    reader: Any,
    max_output: int,
    *,
    input_size: int = 0,
    array_cls: type[Any],
    dict_cls: type[Any],
    indirect_cls: type[Any],
    stream_cls: type[Any],
    filters_mod: Any,
    limit_err_cls: type[Exception],
) -> None:
    """Enforce cumulative decompressed and Form-DAG expanded stream budgets before extraction."""
    max_form_bytes = (
        min(max_output, max(_PDF_FORM_OUTPUT_FLOOR, input_size * _PDF_OUTPUT_RATIO))
        if input_size > 0
        else max_output
    )
    stream_sizes: dict[tuple[int, int], int] = {}
    content_do_cache: dict[tuple[int, int], tuple[int, dict[str, int]]] = {}
    # form_key -> (self_bytes, unique_child_forms, do_edges {child_key: count})
    form_parsed: dict[
        tuple[int, int],
        tuple[int, list[tuple[tuple[int, int], Any]], dict[tuple[int, int], int]],
    ] = {}
    form_subtree_depth: dict[tuple[int, int], int] = {}
    inspected_at_depth: set[tuple[tuple[int, int], int]] = set()
    # form_key -> (effective_bytes, effective_invocations)
    form_dag_cost: dict[tuple[int, int], tuple[int, int]] = {}
    total_unique_form_bytes = 0
    total_effective_bytes = 0
    total_form_effective_bytes = 0
    total_form_invocations = 0

    def _account_content_size(ref_or_obj: Any) -> None:
        nonlocal total_effective_bytes
        obj_key: tuple[int, int] | None = None
        if isinstance(ref_or_obj, indirect_cls):
            obj_key = (ref_or_obj.idnum, ref_or_obj.generation)
            obj = _deref_object(ref_or_obj, indirect_cls)
        else:
            obj = ref_or_obj
        if not isinstance(obj, stream_cls):
            return
        if obj_key is not None and obj_key in stream_sizes:
            size = stream_sizes[obj_key]
        else:
            remaining = max_output - total_effective_bytes
            decoded = _decode_pdf_stream_bounded(obj, remaining, filters_mod, limit_err_cls)
            size = len(decoded)
            if obj_key is not None:
                stream_sizes[obj_key] = size
        total_effective_bytes += size
        if total_effective_bytes > max_output:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

    def _inspect_form(
        form_key: tuple[int, int],
        form_obj: Any,
        depth: int,
        visiting: set[tuple[int, int]],
    ) -> int | None:
        nonlocal total_unique_form_bytes
        if depth >= _PDF_MAX_XOBJECT_DEPTH:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        if form_key in visiting:
            return None
        cached_depth = form_subtree_depth.get(form_key)
        if cached_depth is not None:
            if depth + cached_depth >= _PDF_MAX_XOBJECT_DEPTH:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
            return cached_depth
        if (form_key, depth) in inspected_at_depth:
            return None

        parsed = form_parsed.get(form_key)
        if parsed is None:
            remaining_raw = max_output - total_unique_form_bytes
            decoded = _decode_pdf_stream_bounded(
                form_obj, remaining_raw, filters_mod, limit_err_cls
            )
            self_bytes = len(decoded)
            total_unique_form_bytes += self_bytes
            if total_unique_form_bytes > max_output:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
            form_resources = _resolve_resources_dict(form_obj, dict_cls, indirect_cls)
            child_forms = _extract_form_xobjects(form_resources, dict_cls, indirect_cls, stream_cls)
            unique_children: list[tuple[tuple[int, int], Any]] = []
            seen_children: set[tuple[int, int]] = set()
            for child_key, child_obj in child_forms.values():
                if child_key not in seen_children:
                    seen_children.add(child_key)
                    unique_children.append((child_key, child_obj))
            do_edges: dict[tuple[int, int], int] = {}
            if child_forms:
                do_counts = _count_form_do_invocations(decoded, set(child_forms))
                for cname, count in do_counts.items():
                    child_key, _ = child_forms[cname]
                    do_edges[child_key] = do_edges.get(child_key, 0) + count
            parsed = (self_bytes, unique_children, do_edges)
            form_parsed[form_key] = parsed

        _, unique_children, _ = parsed
        visiting.add(form_key)
        max_child_depth = -1
        saw_cycle = False
        try:
            for child_key, child_obj in unique_children:
                child_depth = _inspect_form(child_key, child_obj, depth + 1, visiting)
                if child_depth is None:
                    saw_cycle = True
                elif child_depth > max_child_depth:
                    max_child_depth = child_depth
        finally:
            visiting.discard(form_key)

        inspected_at_depth.add((form_key, depth))
        if not saw_cycle:
            my_depth = 0 if max_child_depth < 0 else max_child_depth + 1
            form_subtree_depth[form_key] = my_depth
            return my_depth
        return None

    def _eval_form_dag(
        form_key: tuple[int, int],
        do_visiting: set[tuple[int, int]],
    ) -> tuple[int, int]:
        if form_key in do_visiting:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        cached = form_dag_cost.get(form_key)
        if cached is not None:
            return cached
        self_bytes, _, do_edges = form_parsed[form_key]
        do_visiting.add(form_key)
        eff_bytes = max(self_bytes, _PDF_FORM_MIN_BYTES)
        eff_invocations = 1
        try:
            for child_key, count in do_edges.items():
                child_bytes, child_invocations = _eval_form_dag(child_key, do_visiting)
                eff_bytes += count * child_bytes
                eff_invocations += count * child_invocations
                if (
                    eff_bytes > max_form_bytes
                    or eff_bytes > max_output
                    or eff_invocations > _PDF_MAX_FORM_INVOCATIONS
                ):
                    raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        finally:
            do_visiting.discard(form_key)
        result = (eff_bytes, eff_invocations)
        form_dag_cost[form_key] = result
        return result

    for page in reader.pages:
        page_before = total_effective_bytes
        page_resources = _resolve_resources_dict(page, dict_cls, indirect_cls)
        page_forms = _extract_form_xobjects(page_resources, dict_cls, indirect_cls, stream_cls)

        seen_page_forms: set[tuple[int, int]] = set()
        for form_key, form_obj in page_forms.values():
            if form_key not in seen_page_forms:
                seen_page_forms.add(form_key)
                _inspect_form(form_key, form_obj, 0, set())

        content_refs = _iter_content_streams(page, array_cls, indirect_cls)
        if page_forms:
            page_do_counts: dict[str, int] = {}
            if len(content_refs) == 1 and isinstance(content_refs[0], indirect_cls):
                ref = content_refs[0]
                c_key = (ref.idnum, ref.generation)
                cached_content = content_do_cache.get(c_key)
                if cached_content is None:
                    obj = _deref_object(ref, indirect_cls)
                    if isinstance(obj, stream_cls):
                        remaining = max_output - total_effective_bytes
                        decoded = _decode_pdf_stream_bounded(
                            obj, remaining, filters_mod, limit_err_cls
                        )
                        size = len(decoded)
                        all_dos = _count_form_do_invocations(decoded, None)
                        cached_content = (size, all_dos)
                        content_do_cache[c_key] = cached_content
                        stream_sizes[c_key] = size
                if cached_content is not None:
                    size, all_dos = cached_content
                    total_effective_bytes += size
                    if total_effective_bytes > max_output:
                        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
                    page_do_counts = {
                        name: count for name, count in all_dos.items() if name in page_forms
                    }
            else:
                page_decoded_cache: dict[tuple[int, int], bytes] = {}
                chunks: list[bytes] = []
                for ref in content_refs:
                    ref_key: tuple[int, int] | None = None
                    if isinstance(ref, indirect_cls):
                        ref_key = (ref.idnum, ref.generation)
                        obj = _deref_object(ref, indirect_cls)
                    else:
                        obj = ref
                    if not isinstance(obj, stream_cls):
                        continue
                    if ref_key is not None and ref_key in page_decoded_cache:
                        decoded = page_decoded_cache[ref_key]
                    else:
                        remaining = max_output - total_effective_bytes
                        decoded = _decode_pdf_stream_bounded(
                            obj, remaining, filters_mod, limit_err_cls
                        )
                        if ref_key is not None:
                            page_decoded_cache[ref_key] = decoded
                    total_effective_bytes += len(decoded)
                    if total_effective_bytes > max_output:
                        raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
                    chunks.append(decoded)
                if chunks:
                    joined = chunks[0] if len(chunks) == 1 else b"\n".join(chunks)
                    page_do_counts = _count_form_do_invocations(joined, set(page_forms))

            for form_name, count in page_do_counts.items():
                form_key, _ = page_forms[form_name]
                eff_bytes, eff_invocations = _eval_form_dag(form_key, set())
                total_effective_bytes += count * eff_bytes
                total_form_effective_bytes += count * eff_bytes
                total_form_invocations += count * eff_invocations
                if (
                    total_effective_bytes > max_output
                    or total_form_effective_bytes > max_form_bytes
                    or total_form_invocations > _PDF_MAX_FORM_INVOCATIONS
                ):
                    raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
        else:
            for ref in content_refs:
                _account_content_size(ref)

        if total_effective_bytes == page_before:
            total_effective_bytes += 1
            if total_effective_bytes > max_output:
                raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)


def _validated_ocr_blocks(
    blocks: list[ParsedBlock], requested_pages: list[int]
) -> dict[int, ParsedBlock]:
    requested = set(requested_pages)
    by_page: dict[int, ParsedBlock] = {}
    for block in blocks:
        page = block.locator.page
        if (
            block.locator.kind != LocatorKind.PDF_PAGE
            or type(page) is not int
            or page not in requested
        ):
            raise ParseError(ErrorCode.OCR_FAILED, "OCR hook returned an invalid page locator")
        if page in by_page:
            raise ParseError(ErrorCode.OCR_FAILED, f"OCR hook returned page {page} more than once")
        by_page[page] = block
    return {page: block for page, block in by_page.items() if block.text.strip()}


class PdfParser:
    """Parse PDF text layers page-by-page and delegate empty pages to an optional OCRHook."""

    extensions: tuple[str, ...] = ("pdf",)

    def __init__(self, ocr_hook: OCRHook | None = None) -> None:
        self._ocr_hook = ocr_hook

    def check_capability(self, kind: str) -> ParserCapability:
        if importlib.util.find_spec("pypdf") is None:
            return ParserCapability(
                kind=kind,
                available=False,
                diagnostic=_INSTALL_HINT,
            )
        return ParserCapability(kind=kind, available=True)

    def parse(
        self,
        data: bytes,
        options: ParseOptions,
        *,
        kind: str = "pdf",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        try:
            import pypdf.filters as pypdf_filters
            from pypdf import PdfReader
            from pypdf.errors import LimitReachedError
            from pypdf.generic import (
                ArrayObject,
                DictionaryObject,
                IndirectObject,
                StreamObject,
            )
        except ImportError as exc:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT) from exc

        pages: list[ParsedBlock] = []
        empty_pages: list[int] = []
        diagnostics: list[str] = []
        max_output = compute_decompression_limit(
            options.max_bytes,
            len(data),
            max_ratio=_PDF_OUTPUT_RATIO,
            floor=_PDF_OUTPUT_FLOOR,
        )

        try:
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                password = options.pdf_password or ""
                try:
                    decrypted = reader.decrypt(password)
                except Exception as exc:
                    raise ParseError(
                        ErrorCode.ENCRYPTED_DOCUMENT,
                        "the PDF is encrypted and the password was not accepted",
                    ) from exc
                if not decrypted:
                    raise ParseError(
                        ErrorCode.ENCRYPTED_DOCUMENT,
                        "the PDF is encrypted and the password was not accepted",
                    )

            _enforce_pdf_stream_budget(
                reader,
                max_output,
                input_size=len(data),
                array_cls=ArrayObject,
                dict_cls=DictionaryObject,
                indirect_cls=IndirectObject,
                stream_cls=StreamObject,
                filters_mod=pypdf_filters,
                limit_err_cls=LimitReachedError,
            )

            total_chars = 0
            page_visited_chars = 0

            def _visitor_text(
                text_piece: str,
                _cm: Any,
                _tm: Any,
                _font_dict: Any,
                _font_size: Any,
            ) -> None:
                nonlocal page_visited_chars
                if isinstance(text_piece, str) and text_piece:
                    page_visited_chars += len(text_piece)
                    if total_chars + page_visited_chars > max_output:
                        raise _PdfTextBudgetExceeded

            for number, page in enumerate(reader.pages, start=1):
                page_visited_chars = 0
                try:
                    raw_text = page.extract_text(visitor_text=_visitor_text) or ""
                except _PdfTextBudgetExceeded as exc:
                    raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE) from exc

                text = raw_text.strip()
                total_chars += max(len(text), page_visited_chars)
                if total_chars > max_output:
                    raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)
                if text:
                    pages.append(
                        ParsedBlock(
                            text=text,
                            locator=Locator(kind=LocatorKind.PDF_PAGE, page=number),
                        )
                    )
                else:
                    empty_pages.append(number)
        except ParseError:
            raise
        except LimitReachedError as exc:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE) from exc
        except Exception as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                "PDF document could not be opened",
            ) from exc

        diagnostics.append(f"{len(reader.pages)} page(s) read")
        unresolved_pages = list(empty_pages)

        if empty_pages:
            diagnostics.append(f"{len(empty_pages)} page(s) have no text layer")

        if empty_pages and self._ocr_hook is not None:
            had_native_pages = bool(pages)
            try:
                resolved_blocks = _validated_ocr_blocks(
                    self._ocr_hook.extract_pages(data, list(empty_pages), options), empty_pages
                )
            except ParseError as exc:
                if not had_native_pages:
                    raise
                diagnostics.append(f"{exc.code.value}: {exc.message}")
            except Exception as exc:
                if not had_native_pages:
                    raise ParseError(
                        ErrorCode.OCR_FAILED,
                        "OCR hook failed to process PDF pages",
                    ) from exc
                diagnostics.append("OCR_FAILED: OCR hook failed to process PDF pages")
            else:
                pages.extend(resolved_blocks.values())
                pages.sort(key=lambda block: block.locator.page or 0)

                unresolved_pages = [
                    page for page in empty_pages if page not in resolved_blocks
                ]
                diagnostics.append(
                    f"OCR extracted text from {len(resolved_blocks)} page(s)"
                )
                if unresolved_pages:
                    diagnostics.append(
                        f"{len(unresolved_pages)} page(s) yielded no OCR text"
                    )

        if empty_pages and not pages and options.fail_on_ocr_required:
            if self._ocr_hook is None:
                raise ParseError(
                    ErrorCode.OCR_REQUIRED,
                    "the PDF has no text layer; provide an OCRHook or "
                    "set fail_on_ocr_required=False",
                )
            raise ParseError(
                ErrorCode.OCR_FAILED,
                "OCR did not recognize any PDF text",
            )

        return ParsedDocument(
            blocks=pages,
            source_name=source_name,
            format="pdf",
            diagnostics=diagnostics,
            needs_ocr=bool(unresolved_pages),
            empty_pages=unresolved_pages,
        )


__all__ = ["PdfParser"]
