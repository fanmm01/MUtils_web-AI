"""Safe, dependency-light HTML rendering for the read-only document view.

The page is a single self-contained HTML response: no JavaScript, no external
stylesheets, no image fetches and no scripts from the source document. Markdown
is parsed with ``html=False`` so raw HTML in a corpus file becomes text, not
markup. Links are restricted to HTTP(S) and same-page fragments; relative links
without a pinned resource resolver are shown as text.

The projection text is authoritative for line positions. Markdown tokens carry
source line maps, so the anchor for a citation can be placed on the block that
actually contains it rather than at the top of a long document.
"""

from __future__ import annotations

from dataclasses import dataclass

from markdown_it import MarkdownIt
from markdown_it.token import Token

from qa_contracts.answers import CitationReadingContext

_MAX_RENDER_CHARS = 2_000_000

_STYLE = """
:root { color-scheme: light dark; }
body { margin: 0; background: #fbfbfc; color: #1d2433;
  font: 16px/1.65 system-ui, -apple-system, "Segoe UI", "PingFang SC",
  "Microsoft YaHei", sans-serif; }
header.reader-head { padding: 18px 24px 14px; border-bottom: 1px solid #d6dbe4;
  background: #fff; }
header.reader-head h1 { margin: 0 0 4px; font-size: 21px; line-height: 1.3; }
.reader-meta { margin: 0; color: #5b6475; font-size: 13px; overflow-wrap: anywhere; }
.reader-warning { margin: 10px 0 0; padding: 8px 10px; border-left: 3px solid #d6a23a;
  background: #fff7e2; font-size: 13px; white-space: pre-wrap; }
main.reader-body { max-width: 900px; margin: 0 auto; padding: 22px 28px 64px; }
.reader-body h1, .reader-body h2, .reader-body h3, .reader-body h4 { line-height: 1.3;
  scroll-margin-top: 24px; }
.reader-body pre { overflow-x: auto; padding: 10px 12px; border: 1px solid #d6dbe4;
  border-radius: 8px; background: #f5f7fa; }
.reader-body code { font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 0.92em; }
.reader-body table { border-collapse: collapse; display: block; max-width: 100%;
  overflow-x: auto; }
.reader-body th, .reader-body td { border: 1px solid #d6dbe4; padding: 5px 9px; }
.reader-body blockquote { margin: 0 0 0 2px; padding-left: 12px;
  border-left: 3px solid #c8d0dc; color: #465066; }
.reader-body a { color: #2357c6; }
.citation-target, .citation-range { scroll-margin-top: 28px; }
.citation-range { border-left: 4px solid #2357c6; background: #eef3fd;
  padding: 4px 10px; border-radius: 0 6px 6px 0; }
.citation-line { background: #fff2b8; }
:target.citation-range, :target.citation-target { outline: 2px solid #2357c6;
  outline-offset: 3px; }
.reader-lines { margin: 0; padding: 0; list-style: none; }
.reader-lines li { display: grid; grid-template-columns: 5.5em 1fr; gap: 10px;
  padding: 1px 6px; border-radius: 4px; white-space: pre-wrap;
  overflow-wrap: anywhere; }
.reader-lines .num { color: #7a8497; text-align: right;
  font-variant-numeric: tabular-nums; font-size: 12px; }
.reader-lines li.cited { background: #fff2b8; }
.reader-lines li.anchor { outline: 2px solid #2357c6; outline-offset: 1px; }
.reader-empty { color: #5b6475; }
.reader-context-links { margin: 12px 0 0; padding: 0; list-style: none;
  font-size: 13px; }
.reader-context-links li { display: inline; margin-right: 12px; }
footer.reader-foot { max-width: 900px; margin: 0 auto; padding: 0 28px 32px;
  color: #5b6475; font-size: 12px; }
@media (max-width: 640px) {
  header.reader-head { padding: 14px 16px 10px; }
  main.reader-body { padding: 16px 16px 48px; }
  .reader-lines li { grid-template-columns: 3.2em 1fr; }
}
"""


@dataclass(frozen=True, slots=True)
class ReaderPage:
    html: str


def _esc(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _markdown() -> MarkdownIt:
    return MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable(
        ["table", "strikethrough"]
    )


def _safe_href(href: str) -> str | None:
    value = href.strip()
    if value.startswith("#"):
        return value
    lowered = value.lower()
    if lowered.startswith(("http://", "https://")):
        return value
    return None


def _render_inline(token: Token) -> str:
    # ``html=False`` already escaped raw HTML into text tokens; tokens still
    # need protocol filtering for links and image alt-text rendering.
    parts: list[str] = []
    link_stack: list[bool] = []
    for child in token.children or []:
        kind = child.type
        if kind == "text":
            parts.append(_esc(child.content))
        elif kind == "code_inline":
            parts.append(f"<code>{_esc(child.content)}</code>")
        elif kind == "softbreak":
            parts.append("\n")
        elif kind == "hardbreak":
            parts.append("<br>")
        elif kind == "strong_open":
            parts.append("<strong>")
        elif kind == "strong_close":
            parts.append("</strong>")
        elif kind == "em_open":
            parts.append("<em>")
        elif kind == "em_close":
            parts.append("</em>")
        elif kind == "s_open":
            parts.append("<s>")
        elif kind == "s_close":
            parts.append("</s>")
        elif kind == "link_open":
            href = _safe_href(str(child.attrGet("href") or ""))
            if href:
                link_stack.append(True)
                parts.append(f'<a href="{_esc(href)}" rel="noopener noreferrer">')
            else:
                link_stack.append(False)
        elif kind == "link_close":
            if link_stack and link_stack.pop():
                parts.append("</a>")
        elif kind == "image":
            alt = child.attrGet("alt")
            alt = alt if isinstance(alt, str) else child.content
            parts.append(f'<span class="reader-image-alt">[图片：{_esc(alt)}]</span>')
        else:
            parts.append(_esc(child.content))
    return "".join(parts)


def _render_literal(text: str, cited_ranges: list[tuple[int, int]] | None = None) -> str:
    """Plain text as line-addressed HTML, used for non-Markdown projections."""
    cited = cited_ranges or []
    lines = text.split("\n")
    items: list[str] = []
    anchor = False
    for number, line in enumerate(lines, start=1):
        is_cited = any(start <= number <= end for start, end in cited)
        line_id = ""
        if is_cited and not anchor:
            line_id = ' id="citation"'
            anchor = True
        if not line_id:
            line_id = f' id="L{number}"'
        classes = "cited" if is_cited else ""
        items.append(
            f'<li{line_id} class="{classes}">'
            f'<span class="num">{number}</span>'
            f"<span>{_esc(line) or ' '}</span></li>"
        )
    return f'<ol class="reader-lines">{"".join(items)}</ol>'


def _render_markdown_lines(
    text: str, cited_ranges: list[tuple[int, int]]
) -> tuple[str, int, int | None]:
    """Render Markdown and attach line anchors to blocks that touch a citation.

    Returns the body, the first rendered source line and the anchor id of the
    first block that overlaps a cited range. A block may be a paragraph, a
    heading, a list item, a table row, a code block or a blockquote.
    """
    parser = _markdown()
    tokens = parser.parse(text)
    html: list[str] = []
    anchor: str | None = None
    first_line: int | None = None
    list_stack: list[str] = []

    def covers(start: int, end: int) -> bool:
        return any(start <= e and end >= s for s, e in cited_ranges)

    # Pick the concrete block that contains a cited line. A list container and
    # its first item share the same start line, and a heading's map extends to
    # the next heading; those containers are never preferred over a paragraph,
    # list item, code block, table row or blockquote.
    _CONCRETE = {"paragraph_open", "list_item_open", "fence", "code_block", "tr_open"}
    _FALLBACK = {"heading_open", "blockquote_open"}
    anchor_index: int | None = None
    for wanted in (_CONCRETE, _FALLBACK):
        best: tuple[int, int] | None = None
        for index, token in enumerate(tokens):
            if token.type not in wanted or not token.map:
                continue
            start, end = token.map[0] + 1, token.map[1]
            if not covers(start, end):
                continue
            span = (end - start, index)
            if best is None or span < best:
                best = span
        if best is not None:
            anchor_index = best[1]
            break

    for index, token in enumerate(tokens):
        kind = token.type
        start = None
        end = None
        if token.map:
            start, end = token.map[0] + 1, token.map[1]
            if first_line is None:
                first_line = start
        block_id = ' id="citation"' if index == anchor_index else ""
        if block_id:
            anchor = "citation"
        if kind == "heading_open":
            level = token.tag.removeprefix("h") if token.tag.startswith("h") else "2"
            html.append(f'<h{level}{block_id}>')
        elif kind == "heading_close":
            html.append(f"</h{token.tag.removeprefix('h')}>")
        elif kind == "paragraph_open":
            html.append(f"<p{block_id}>")
        elif kind == "paragraph_close":
            html.append("</p>")
        elif kind == "blockquote_open":
            html.append(f"<blockquote{block_id}>")
        elif kind == "blockquote_close":
            html.append("</blockquote>")
        elif kind in {"bullet_list_open", "ordered_list_open"}:
            tag = "ul" if kind.startswith("bullet") else "ol"
            list_stack.append(tag)
            html.append(f"<{tag}{block_id}>")
        elif kind in {"bullet_list_close", "ordered_list_close"}:
            tag = list_stack.pop() if list_stack else "ul"
            html.append(f"</{tag}>")
        elif kind == "list_item_open":
            html.append(f"<li{block_id}>")
        elif kind == "list_item_close":
            html.append("</li>")
        elif kind == "fence":
            info = (token.info or "").strip()
            cls = f' class="language-{_esc(info.split()[0])}"' if info else ""
            html.append(f"<pre{block_id}><code{cls}>{_esc(token.content)}</code></pre>")
        elif kind == "code_block":
            html.append(f"<pre{block_id}><code>{_esc(token.content)}</code></pre>")
        elif kind == "code_inline":
            html.append(f"<code>{_esc(token.content)}</code>")
        elif kind == "html_block" or kind == "html_inline":
            html.append(_esc(token.content))
        elif kind == "inline":
            html.append(_render_inline(token) if token.children else _esc(token.content))
        elif kind == "table_open":
            html.append("<table>")
        elif kind == "table_close":
            html.append("</table>")
        elif kind == "thead_open":
            html.append("<thead>")
        elif kind == "thead_close":
            html.append("</thead>")
        elif kind == "tbody_open":
            html.append("<tbody>")
        elif kind == "tbody_close":
            html.append("</tbody>")
        elif kind == "tr_open":
            # A table row is the concrete target; the table container is not.
            html.append(f"<tr{block_id}>")
        elif kind == "tr_close":
            html.append("</tr>")
        elif kind == "th_open":
            html.append("<th>")
        elif kind == "th_close":
            html.append("</th>")
        elif kind == "td_open":
            html.append("<td>")
        elif kind == "td_close":
            html.append("</td>")
        elif kind == "hr":
            html.append("<hr>")
        elif kind == "hardbreak":
            html.append("<br>")
        elif kind == "softbreak":
            html.append("\n")
        elif kind == "text":
            html.append(_esc(token.content))
        else:
            # An unknown block must not disappear silently; render its text as
            # escaped text rather than interpreting attributes or HTML.
            if token.content and not token.children:
                html.append(_esc(token.content))
    return "".join(html), first_line or 1, anchor


def render_reader_page(
    *,
    title: str,
    meta: str,
    projection_text: str,
    reading_format: str,
    context: CitationReadingContext,
    warning: str = "",
    context_links: list[tuple[str, str]] | None = None,
) -> ReaderPage:
    """Build the complete standalone reader page."""

    safe_title = _esc(title)
    safe_meta = _esc(meta)
    cited = context.cited_ranges or []
    truncated_notice = ""
    if len(projection_text) > _MAX_RENDER_CHARS:
        projection_text = projection_text[:_MAX_RENDER_CHARS]
        truncated_notice = (
            f"文档正文超过 {_MAX_RENDER_CHARS:,} 字符渲染上限，已截断显示；"
            "如需完整原文，请使用 Markdown 格式查看。"
        )
    if reading_format == "markdown":
        body, _first_line, _anchor = _render_markdown_lines(projection_text, cited)
        body = (
            '<div id="document-start" class="reader-start" '
            'style="scroll-margin-top:24px"></div>'
            f"{body}"
        )
    else:
        body = (
            '<div id="document-start" class="reader-start"></div>'
            f"{_render_literal(projection_text, cited)}"
        )
    links_html = ""
    if context_links:
        links_html = '<ul class="reader-context-links">' + "".join(
            f'<li><a href="{_esc(href)}">{_esc(label)}</a></li>' for label, href in context_links
        ) + "</ul>"
    combined_warning = "\n".join(part for part in (warning, truncated_notice) if part)
    warning_html = (
        f'<p class="reader-warning">{_esc(combined_warning)}</p>' if combined_warning else ""
    )
    if context.status == "mapped" and context.windows:
        start = context.windows[0].start_line
        end = context.windows[-1].end_line
        range_text = f"引用正文范围：第 {start}–{end} 行（阅读正文行号）"
    elif context.status == "ambiguous":
        range_text = "引用在固定正文中出现多次，无法确定唯一位置。"
    elif context.status == "unavailable":
        range_text = "无法在固定正文中精确定位该引用。"
    else:
        range_text = ""
    if range_text:
        safe_meta = f"{safe_meta} · {_esc(range_text)}"
    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{safe_title}</title>
<style>{_STYLE}</style>
</head>
<body>
<header class="reader-head">
<h1>{safe_title}</h1>
<p class="reader-meta">{safe_meta}</p>
{warning_html}
{links_html}
</header>
<main class="reader-body">
{body}
</main>
<footer class="reader-foot">只读视图：内容来自该答案绑定的固定修订，
不会随当前文档更新而改变。原文 HTML 不执行，图片与外部资源不自动加载。</footer>
</body>
</html>
"""
    return ReaderPage(html=html)


def body_anchor_for(context: CitationReadingContext) -> str:
    return "citation" if context.status == "mapped" else "document-start"
