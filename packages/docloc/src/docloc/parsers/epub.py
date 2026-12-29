"""EPUB 2 / EPUB 3 e-book parsing via stdlib zipfile + ElementTree + BeautifulSoup."""

from __future__ import annotations

import codecs
import importlib.util
import io
import posixpath
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass

from docloc.errors import ErrorCode, ParseError
from docloc.models import LocatorKind, ParsedBlock, ParsedDocument
from docloc.parsers.base import (
    FILE_TOO_LARGE_MESSAGE,
    ParseOptions,
    ParserCapability,
    ZipBudget,
    missing_dependency_hint,
)
from docloc.parsers.html import decode_html, parse_html_blocks

_INSTALL_HINT = missing_dependency_hint("beautifulsoup4")
_HTML_MEDIA_TYPES = frozenset({"application/xhtml+xml", "text/html"})
_HTML_SUFFIXES = (".xhtml", ".html", ".htm")
_ARCHIVE_LABEL = "EPUB archive"
_NCX_FORBIDDEN_DTD_RE = re.compile(
    rb"""<!ENTITY(?=[\s\[>])|<!DOCTYPE\b(?:"[^"]*"|'[^']*'|[^>"'\[])*\[""",
    re.IGNORECASE | re.DOTALL,
)


def _xml_has_entity_or_internal_dtd(raw: bytes) -> bool:
    """Detect ``<!ENTITY`` or internal DTD subset (``<!DOCTYPE ... [``) across UTF-8/16/32."""
    candidates: list[bytes] = [raw]
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encoding = "utf-32-le" if raw.startswith(codecs.BOM_UTF32_LE) else "utf-32-be"
        candidates.append(raw[4:].decode(encoding, errors="ignore").encode("utf-8", "ignore"))
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16-le" if raw.startswith(codecs.BOM_UTF16_LE) else "utf-16-be"
        candidates.append(raw[2:].decode(encoding, errors="ignore").encode("utf-8", "ignore"))
    elif len(raw) >= 4 and (raw[1:2] == b"\x00" or raw[0:1] == b"\x00"):
        for encoding in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            try:
                candidates.append(raw.decode(encoding, errors="ignore").encode("utf-8", "ignore"))
            except LookupError:
                continue
    return any(_NCX_FORBIDDEN_DTD_RE.search(buf) is not None for buf in candidates)


@dataclass(frozen=True, slots=True)
class _ManifestItem:
    item_id: str
    path: str
    media_type: str
    properties: frozenset[str]


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _normalize_archive_path(base_dir: str, href: str) -> str | None:
    clean_href = (
        urllib.parse.unquote(href.split("#", 1)[0].split("?", 1)[0])
        .replace("\\", "/")
        .strip()
    )
    if not clean_href:
        return None
    if clean_href.startswith("/"):
        candidate = clean_href
    else:
        clean_base = base_dir.replace("\\", "/").strip("/")
        candidate = f"{clean_base}/{clean_href}" if clean_base else clean_href
    resolved: list[str] = []
    for part in candidate.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not resolved:
                return None
            resolved.pop()
        else:
            resolved.append(part)
    return "/".join(resolved) if resolved else None


def _zip_member_key(name: str) -> str | None:
    clean = name.replace("\\", "/")
    resolved: list[str] = []
    for part in clean.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not resolved:
                return None
            resolved.pop()
        else:
            resolved.append(part)
    return "/".join(resolved).lower() if resolved else None


def _find_opf_path(zf: zipfile.ZipFile, budget: ZipBudget, names: dict[str, str]) -> str:
    container_key = names.get("meta-inf/container.xml")
    if container_key is None:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "EPUB is missing META-INF/container.xml")
    try:
        root = ET.fromstring(
            budget.read(zf, container_key, reject_xml_dtd=True, archive_label=_ARCHIVE_LABEL)
        )
    except ParseError:
        raise
    except ET.ParseError as exc:
        raise ParseError(
            ErrorCode.CORRUPT_DOCUMENT, "EPUB META-INF/container.xml is malformed"
        ) from exc

    for elem in root.iter():
        if _local_name(elem.tag) == "rootfile":
            full_path = elem.attrib.get("full-path", "").strip()
            normalized = _normalize_archive_path("", full_path)
            if normalized:
                return normalized
    raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "EPUB container.xml does not specify an OPF file")


def _encrypted_uris(zf: zipfile.ZipFile, budget: ZipBudget, names: dict[str, str]) -> set[str]:
    enc_key = names.get("meta-inf/encryption.xml")
    if enc_key is None:
        return set()
    try:
        root = ET.fromstring(
            budget.read(zf, enc_key, reject_xml_dtd=True, archive_label=_ARCHIVE_LABEL)
        )
    except ParseError:
        raise
    except ET.ParseError as exc:
        raise ParseError(
            ErrorCode.CORRUPT_DOCUMENT, "EPUB META-INF/encryption.xml is malformed"
        ) from exc

    encrypted: set[str] = set()
    for elem in root.iter():
        if _local_name(elem.tag) != "encrypteddata":
            continue
        for child in elem:
            if _local_name(child.tag) != "cipherdata":
                continue
            for grand in child:
                if _local_name(grand.tag) == "cipherreference":
                    ref_uri = grand.attrib.get("URI", "").strip()
                    if ref_uri:
                        normalized = _normalize_archive_path("", ref_uri)
                        if normalized:
                            encrypted.add(normalized.lower())
    return encrypted


def _parse_opf(
    opf_bytes: bytes, opf_dir: str
) -> tuple[str | None, dict[str, _ManifestItem], list[str], str | None]:
    try:
        root = ET.fromstring(opf_bytes)
    except ET.ParseError as exc:
        raise ParseError(ErrorCode.CORRUPT_DOCUMENT, "EPUB OPF package XML is malformed") from exc

    book_title: str | None = None
    manifest: dict[str, _ManifestItem] = {}
    spine_ids: list[str] = []
    toc_id: str | None = None

    for elem in root.iter():
        lname = _local_name(elem.tag)
        if lname == "title" and book_title is None:
            cleaned = " ".join("".join(elem.itertext()).split())
            if cleaned:
                book_title = cleaned
        elif lname == "manifest":
            for child in elem:
                if _local_name(child.tag) != "item":
                    continue
                item_id = child.attrib.get("id", "").strip()
                href = child.attrib.get("href", "").strip()
                media_type = child.attrib.get("media-type", "").strip().lower()
                props = frozenset(child.attrib.get("properties", "").lower().split())
                path = _normalize_archive_path(opf_dir, href)
                if item_id and path:
                    manifest[item_id] = _ManifestItem(
                        item_id=item_id,
                        path=path,
                        media_type=media_type,
                        properties=props,
                    )
        elif lname == "spine":
            toc_attr = elem.attrib.get("toc", "").strip()
            if toc_attr:
                toc_id = toc_attr
            for child in elem:
                if _local_name(child.tag) != "itemref":
                    continue
                idref = child.attrib.get("idref", "").strip()
                if idref:
                    spine_ids.append(idref)

    return book_title, manifest, spine_ids, toc_id


def _parse_nav_toc(
    zf: zipfile.ZipFile,
    budget: ZipBudget,
    names: dict[str, str],
    encrypted: set[str],
    nav_item: _ManifestItem,
    options: ParseOptions,
    titles: dict[str, str],
) -> None:
    key = nav_item.path.lower()
    if key in encrypted:
        raise ParseError(
            ErrorCode.ENCRYPTED_DOCUMENT,
            f"EPUB navigation document {nav_item.path[:200]!r} is DRM-encrypted",
        )
    nav_member = names.get(key)
    if nav_member is None:
        return
    try:
        from bs4 import BeautifulSoup, Tag

        nav_bytes = budget.read(zf, nav_member, archive_label=_ARCHIVE_LABEL)
        nav_html, _ = decode_html(nav_bytes, options)
        soup = BeautifulSoup(nav_html, "html.parser")
        nav_dir = posixpath.dirname(nav_item.path)
        nav_el = None
        for candidate in soup.find_all("nav"):
            if not isinstance(candidate, Tag):
                continue
            etype = str(candidate.get("epub:type") or candidate.get("type") or "").lower().split()
            roles = str(candidate.get("role") or "").lower().split()
            if "toc" in etype or "doc-toc" in roles:
                nav_el = candidate
                break
        if nav_el is None:
            return
        for link in nav_el.find_all("a"):
            if not isinstance(link, Tag):
                continue
            href = str(link.get("href") or "").strip()
            label = " ".join(link.get_text(" ", strip=True).split())
            resolved = _normalize_archive_path(nav_dir, href)
            if resolved and label and resolved.lower() not in titles:
                titles[resolved.lower()] = label
    except ParseError:
        raise
    except Exception:
        pass


def _parse_ncx_toc(
    zf: zipfile.ZipFile,
    budget: ZipBudget,
    names: dict[str, str],
    encrypted: set[str],
    ncx_item: _ManifestItem,
    titles: dict[str, str],
) -> None:
    key = ncx_item.path.lower()
    if key in encrypted:
        raise ParseError(
            ErrorCode.ENCRYPTED_DOCUMENT,
            f"EPUB NCX TOC {ncx_item.path[:200]!r} is DRM-encrypted",
        )
    ncx_member = names.get(key)
    if ncx_member is None:
        return
    try:
        ncx_bytes = budget.read(zf, ncx_member, archive_label=_ARCHIVE_LABEL)
        if _xml_has_entity_or_internal_dtd(ncx_bytes):
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT,
                f"{_ARCHIVE_LABEL} member contains forbidden DTD/ENTITY declaration",
            )
        ncx_root = ET.fromstring(ncx_bytes)
    except ParseError:
        raise
    except ET.ParseError:
        return

    ncx_dir = posixpath.dirname(ncx_item.path)
    for nav_point in ncx_root.iter():
        if _local_name(nav_point.tag) != "navpoint":
            continue
        label_text = ""
        src_href = ""
        for child in nav_point:
            cname = _local_name(child.tag)
            if cname == "navlabel":
                for sub in child.iter():
                    if _local_name(sub.tag) == "text" and sub.text:
                        label_text = " ".join(sub.text.split())
                        break
            elif cname == "content":
                src_href = child.attrib.get("src", "").strip()
        resolved = _normalize_archive_path(ncx_dir, src_href)
        if resolved and label_text and resolved.lower() not in titles:
            titles[resolved.lower()] = label_text


def _parse_toc_titles(
    zf: zipfile.ZipFile,
    budget: ZipBudget,
    names: dict[str, str],
    encrypted: set[str],
    manifest: dict[str, _ManifestItem],
    toc_id: str | None,
    options: ParseOptions,
) -> dict[str, str]:
    titles: dict[str, str] = {}
    nav_item = next((item for item in manifest.values() if "nav" in item.properties), None)
    if nav_item is not None:
        _parse_nav_toc(zf, budget, names, encrypted, nav_item, options, titles)

    ncx_item = manifest.get(toc_id) if toc_id else None
    if ncx_item is None:
        ncx_item = next(
            (item for item in manifest.values() if item.media_type == "application/x-dtbncx+xml"),
            None,
        )
    if ncx_item is not None:
        _parse_ncx_toc(zf, budget, names, encrypted, ncx_item, titles)
    return titles


def _is_html_item(item: _ManifestItem) -> bool:
    return item.media_type in _HTML_MEDIA_TYPES or item.path.lower().endswith(_HTML_SUFFIXES)


class EpubParser:
    """Parse EPUB 2 / EPUB 3 e-books into chapter-located paragraph and table blocks."""

    extensions: tuple[str, ...] = ("epub",)

    def check_capability(self, kind: str) -> ParserCapability:
        if importlib.util.find_spec("bs4") is None:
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
        kind: str = "epub",
        source_name: str = "",
    ) -> ParsedDocument:
        if len(data) > options.max_bytes:
            raise ParseError(ErrorCode.FILE_TOO_LARGE, FILE_TOO_LARGE_MESSAGE)

        if importlib.util.find_spec("bs4") is None:
            raise ParseError(ErrorCode.PARSER_UNAVAILABLE, _INSTALL_HINT)

        budget = ZipBudget.for_archive(options.max_bytes, len(data))

        try:
            zf = zipfile.ZipFile(io.BytesIO(data), "r")
        except (zipfile.BadZipFile, OSError) as exc:
            raise ParseError(
                ErrorCode.CORRUPT_DOCUMENT, "EPUB archive could not be opened"
            ) from exc

        with zf:
            names: dict[str, str] = {}
            for info in zf.infolist():
                key = _zip_member_key(info.filename)
                if key is not None:
                    names[key] = info.filename
            opf_path = _find_opf_path(zf, budget, names)
            opf_member = names.get(opf_path.lower())
            if opf_member is None:
                raise ParseError(
                    ErrorCode.CORRUPT_DOCUMENT, f"EPUB OPF file {opf_path[:200]!r} is missing"
                )

            encrypted = _encrypted_uris(zf, budget, names)
            if opf_path.lower() in encrypted:
                raise ParseError(ErrorCode.ENCRYPTED_DOCUMENT, "EPUB package is DRM-encrypted")

            opf_bytes = budget.read(
                zf, opf_member, reject_xml_dtd=True, archive_label=_ARCHIVE_LABEL
            )
            opf_dir = posixpath.dirname(opf_path)
            book_title, manifest, spine_ids, toc_id = _parse_opf(opf_bytes, opf_dir)
            toc_titles = _parse_toc_titles(zf, budget, names, encrypted, manifest, toc_id, options)

            ordered_items: list[_ManifestItem] = []
            seen_paths: set[str] = set()
            for idref in spine_ids:
                item = manifest.get(idref)
                if item is not None and _is_html_item(item):
                    key = item.path.lower()
                    if key not in seen_paths:
                        seen_paths.add(key)
                        ordered_items.append(item)

            if not ordered_items:
                for item in manifest.values():
                    if _is_html_item(item) and "nav" not in item.properties:
                        key = item.path.lower()
                        if key not in seen_paths:
                            seen_paths.add(key)
                            ordered_items.append(item)

            blocks: list[ParsedBlock] = []
            chapter_count = 0
            for item in ordered_items:
                key = item.path.lower()
                if key in encrypted:
                    raise ParseError(
                        ErrorCode.ENCRYPTED_DOCUMENT,
                        f"EPUB chapter {item.path[:200]!r} is DRM-encrypted",
                    )
                member = names.get(key)
                if member is None:
                    continue
                chapter_count += 1
                raw_chapter = budget.read(zf, member, archive_label=_ARCHIVE_LABEL)
                html_text, _ = decode_html(raw_chapter, options)
                chapter_blocks = parse_html_blocks(
                    html_text,
                    block_kind=LocatorKind.EPUB_SECTION,
                    table_kind=LocatorKind.EPUB_TABLE,
                    page=chapter_count,
                    initial_heading=toc_titles.get(key),
                    fallback_heading=book_title or f"Chapter {chapter_count}",
                )
                blocks.extend(chapter_blocks)

            diagnostics = [f"{chapter_count} chapter(s) read"]
            if book_title:
                diagnostics.insert(0, f"title: {book_title}")
            return ParsedDocument(
                blocks=blocks,
                source_name=source_name,
                format="epub",
                diagnostics=diagnostics,
            )


__all__ = ["EpubParser"]
