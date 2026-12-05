# docloc

`docloc` 是一个**零核心依赖**的通用 Python 文档解析与切块库，统一读取 Markdown、TXT、DOCX、XLSX 和 PDF，并为每个文本块保留可验证的真实原文位置（行号、页码、段落/表格序号、工作表与单元格范围），同时服务**全文搜索、文档预览和 RAG**。

## 核心特性

- **统一解析、按需安装**：核心仅依赖 Python 标准库（开箱支持 `.md` / `.markdown` / `.txt`），办公与 PDF 格式依赖通过可选 extras 按需安装。
- **真实原文坐标（绝不编造位置）**：每个块携带结构化 `Locator`（行号、页码、段落索引、表格索引、Sheet 与精确单元格范围及块内字符偏移）。
- **结构感知切块**：永不跨源块边界切分；中文按单字计数、`ERR-404` / `v1.2.3` / `src/app.py` 等技术标识符不被拦腰切断；自动过滤 PDF 目录点线等低信息噪声块。
- **表格携带表头**：支持逐行（`table_mode="row"`）与按 token 预算合并多行（`table_mode="budget"`）两种表格切块模式，每块自动重复表头且保留 Excel 真实行区间坐标（如 `A1:D1,A5:D5`）。
- **溯源校验与阅读预览**：`verify_locator()` 校验文本块与坐标的真实一致性；`build_reading_projection()` + `extract_context_window()` 为文档预览和引用悬停提供有界上下文窗口与高亮区间。
- **诚实失败与可扩展**：加密/损坏/纯扫描件 PDF 不会静默返回空成功，而是抛出带 `ErrorCode` 的 `ParseError`；通过 `OCRHook` 与 `ParserRegistry.register()` 可扩展 OCR、旧版 `.doc`/`.xls` 或自定义格式。

## 安装

要求 Python `>=3.11`。从仓库根目录安装本地包。

```bash
# 核心安装：零第三方依赖（支持 Markdown / TXT、切块、溯源校验、预览窗口）
pip install ./packages/docloc

# 按需安装办公与 PDF 解析依赖
pip install "./packages/docloc[docx]"      # Word (.docx)
pip install "./packages/docloc[xlsx]"      # Excel (.xlsx)
pip install "./packages/docloc[pdf]"       # PDF 文本层 (.pdf)
pip install "./packages/docloc[office]"    # DOCX + XLSX
pip install "./packages/docloc[all]"       # 全部可选格式
```

## 快速上手

```python
from docloc import (
    build_reading_projection,
    chunk_document,
    extract_context_window,
    parse_and_chunk,
    parse_file,
    verify_locator,
)

# 1. 解析单个文件，获得带真实坐标的结构化块
doc = parse_file("docs/guide.md")

# 2. 结构感知切块（可选 table_mode="row" 或 "budget"）
chunks = chunk_document(doc, target_tokens=300, overlap_tokens=50)
for chunk in chunks[:3]:
    print(chunk.locator.format_label(), chunk.text)

# 3. 一步完成解析与切块
doc, chunks = parse_and_chunk("reports/metrics.xlsx", target_tokens=300, overlap_tokens=50)

# 4. 溯源证明：校验块内容哈希、字符偏移/行号/表格范围是否真实匹配原文档
verified_locator = verify_locator(chunks[0], doc)

# 5. 文档预览：构建阅读投影并提取引用前后有界上下文窗口
projection = build_reading_projection(doc)
ctx = extract_context_window(projection, chunks[0], before=4, after=8)
for win in ctx.windows:
    for line in win.lines:
        mark = "*" if line.cited else " "
        print(f"{mark} {line.line:>4}: {line.text}")

# 6. 全文搜索 / Embedding：获取附带章节标题的检索文本（不篡改 chunk.text 原文）
text_for_index = chunks[0].search_text(include_heading=True)
```

## Locator 坐标规范

| 源格式 | `LocatorKind` | 关键字段 | `format_label()` 示例 |
| --- | --- | --- | --- |
| Markdown | `markdown_lines` | `start_line`, `end_line`, `heading`, `char_start`, `char_end` | `L12-L24` |
| TXT | `text_lines` | `start_line`, `end_line`, `char_start`, `char_end` | `L1-L8` |
| DOCX 段落 | `word_paragraph` | `paragraph`（0-based）, `heading`, `char_start`, `char_end` | `¶3` |
| DOCX 表格 | `word_table` | `table`（0-based）, `heading` | `Table 1` |
| XLSX 工作表 | `excel_range` | `sheet`, `cell_range`, `heading` | `参数!A1:D1,A5:D5` |
| PDF 页面 | `pdf_page` | `page`（1-based）, `char_start`, `char_end` | `p.5` |

## 错误码（`ErrorCode`）

所有解析失败统一抛出 `docloc.ParseError`，携带 `.code: ErrorCode` 与 `.message: str`：

| 错误码 | 含义 |
| --- | --- |
| `FILE_TOO_LARGE` | 文件体积超过 `ParseOptions.max_bytes` |
| `UNSUPPORTED_FORMAT` | 扩展名未注册解析器 |
| `UNSUPPORTED_ENCODING` | 文本编码无法通过 BOM 或回退链解码 |
| `PARSER_UNAVAILABLE` | 可选依赖未安装，错误消息会指出对应的 extra |
| `CORRUPT_DOCUMENT` | 文件结构损坏无法打开 |
| `ENCRYPTED_DOCUMENT` | PDF 已加密且密码无效 |
| `OCR_REQUIRED` | PDF 全部页面均无文本层且未提供 `OCRHook` |
| `OCR_FAILED` | 自定义 `OCRHook` 执行失败或未识别出任何文本 |

## 扩展点

### 接入 `OCRHook`（扫描版 PDF）

```python
from docloc import Locator, LocatorKind, ParseOptions, ParsedBlock, parse_file


class MyOCRHook:
    def extract_pages(
        self, data: bytes, page_numbers: list[int], options: ParseOptions
    ) -> list[ParsedBlock]:
        return [
            ParsedBlock(
                text=run_my_ocr(data, page),
                locator=Locator(kind=LocatorKind.PDF_PAGE, page=page),
            )
            for page in page_numbers
        ]


doc = parse_file("scanned.pdf", ocr_hook=MyOCRHook())
```

### 通过 `ParserRegistry.register()` 扩展自定义格式

```python
from docloc import Locator, LocatorKind, ParseOptions, ParsedBlock, ParsedDocument, ParserCapability, ParserRegistry


class CsvParser:
    extensions = ("csv",)

    def check_capability(self, kind: str) -> ParserCapability:
        return ParserCapability(kind=kind, available=True)

    def parse(self, data: bytes, options: ParseOptions, *, kind: str, source_name: str = "") -> ParsedDocument:
        text = data.decode("utf-8")
        return ParsedDocument(
            blocks=[ParsedBlock(text=text, locator=Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=len(text.splitlines()) or 1))],
            source_name=source_name,
            format=kind,
        )


registry = ParserRegistry()
registry.register(CsvParser())
doc = registry.parse_file("items.csv")
```

## CLI

```bash
# 查看当前环境各格式可用性与缺失依赖提示
docloc capabilities

# 解析并切块，按 JSONL 输出（每行一个带 locator 的 chunk）
docloc parse guide.md --chunk --target 300 --overlap 50 --jsonl
```
