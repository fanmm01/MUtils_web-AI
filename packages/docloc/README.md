# docloc

> 当前版本：`0.3.0` | Python：`3.11+` | 开源协议：`MIT` | 类型标注：`py.typed`

`docloc` 是一个开箱即用的通用 Python 文档解析与结构感知切块库。它统一读取 **14 类常见文档/电子书/帮助文件格式（19 个扩展名）**，全程采用纯 Python 与标准开源依赖实现（**不依赖 LibreOffice、hh.exe 或 chmlib 等外部软件**），并为每一个切分出的文本块保留**可验证的真实原文位置坐标**（行号、页码、幻灯片编号、电子书章节号、帮助主题号、段落/表格序号、工作表名与精确单元格区间）。

## 核心特性

- **开箱支持 14 类文档格式（19 个扩展名，纯 Python 免外部工具）**：
  - 文本与标记：`.md`、`.markdown`、`.txt`（BOM / UTF-16 / GB18030 自动解码，围栏代码块 `#` 防误判标题）、**`.rst`**（reStructuredText / Sphinx 帮助文档标题与代码块保护）
  - 表格文本：`.csv`、`.tsv`（保留真实 1-based 行号与跨行引号单元格处理）
  - Word 与富文本：`.docx`（`python-docx`）、**`.doc`**（`olefile` 纯 Python Word 97–2003 二进制解析 + 自动分流伪装 `.docx` / HTML / RTF）、**`.rtf`**（纯 Python 内置解析）
  - Excel 表格：`.xlsx`（`openpyxl`）与 **`.xls`**（`xlrd`）
  - PowerPoint 演示文稿：**`.pptx`**（`python-pptx`，支持正文、组合图形、表格与演讲者备注）
  - 网页与单文件归档：**`.html`、`.htm`**（`beautifulsoup4`，剔除脚本/样式，标题向下继承与嵌套表格隔离）、**`.mht`、`.mhtml`**（标准库 `email` MIME 多部分归档解析）
  - 电子书：**`.epub`**（纯 Python `zipfile` + `ElementTree` + `beautifulsoup4`，支持 EPUB 2/3 `<spine>` 阅读顺序、NCX/Nav 章节标题、防 ZIP 炸弹与 DRM 加密检测）
  - 帮助文件：**`.chm`**（纯 Python MS-ITSF 容器 + MS-CHM LZX 流解压 + `.hhc` 目录树排序，跨平台免 `hh.exe` / `chmlib`）
  - PDF 文档：`.pdf`（`pypdf` 原生文本层读取，预留 `OCRHook` 扩展扫描件）
- **结构感知切块与 6 类表格表头重复**：永不跨源块边界切分；中文按单字计数，`ERR-404` / `v1.2.3` / `src/app.py` 等技术标识符不被拦腰切断；Word / Excel / PPT / HTML / EPUB / CHM 全部 6 类表格均支持逐行（`row`）与预算合并（`budget`）双模式且每块自动携带表头。
- **可验证溯源与块级预览隔离**：`verify_locator()` 严格证明文本块与原文坐标一致；`build_reading_projection()` + `extract_context_window()` 在 `joined-blocks` 投影下按 `block_index` / `sheet` / `page` / `table` 严格隔离，绝不跨工作表、跨章节或跨帮助主题误高亮。
- **诚实失败**：加密文档（含 DRM 加密 EPUB）、损坏文件、超限压缩炸弹、Word 95 极老格式或纯扫描件 PDF 不会静默返回空结果，而是抛出带结构化 `ErrorCode` 的 `ParseError`。

## 安装

```bash
pip install docloc
```

> `0.2.0` 起已将全部纯 Python 解析依赖纳入默认安装，无需额外指定 extras（为兼容旧命令，仍保留空 extras `docloc[docx]`、`docloc[xlsx]`、`docloc[pdf]`、`docloc[office]`、`docloc[all]`）。

## 快速上手

```python
import docloc

# 1. 解析并切块（自动按扩展名分发，支持 .epub / .chm / .doc / .xlsx 等 19 个扩展名）
doc, chunks = docloc.parse_and_chunk(
    "manual.epub",
    target_tokens=300,
    overlap_tokens=40,
    table_mode="row",
)

for chunk in chunks[:3]:
    # 2. 溯源证明：校验块内容与坐标未被篡改
    verified = docloc.verify_locator(chunk, doc)
    print(verified.format_label(), "->", chunk.text.splitlines()[0])

# 3. 生成有界原文高亮预览窗口
projection = docloc.build_reading_projection(doc)
ctx = docloc.extract_context_window(projection, chunks[0], before=2, after=2)
print(ctx.status, ctx.cited_ranges)
```

## 命令行工具

```bash
# 查看所有已注册格式的运行状态（默认 19 个扩展名全部 available）
docloc capabilities

# 解析并切块输出 JSONL
docloc parse guide.epub --chunk --target 200 --overlap 30 --jsonl
```

## 定位坐标与错误码

- **`LocatorKind`**（14 种）：`markdown_lines`、`text_lines`、`word_paragraph`、`word_table`、`excel_range`、`pdf_page`、`slide_page`、`slide_table`、`html_block`、`html_table`、`epub_section`、`epub_table`、`help_topic`、`help_table`
- **`ErrorCode`**（8 种）：`FILE_TOO_LARGE`、`UNSUPPORTED_FORMAT`、`UNSUPPORTED_ENCODING`、`PARSER_UNAVAILABLE`、`CORRUPT_DOCUMENT`、`ENCRYPTED_DOCUMENT`、`OCR_REQUIRED`、`OCR_FAILED`

## 配套检索库与仓库链接

- 仓库主页：https://gitee.com/fan-yixu/docloc
- 问题反馈：https://gitee.com/fan-yixu/docloc/issues
- 开源协议：MIT（见仓库根目录 `LICENSE` 文件）
