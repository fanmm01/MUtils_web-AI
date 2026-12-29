# grounded-kb-qa — Embeddable Grounded Knowledge-Base Q&A Assistant

<p align="center">
  <a href="README.md">中文</a> · <strong>English</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12" />
  <img src="https://img.shields.io/badge/Node.js-24-339933?logo=nodedotjs&logoColor=white" alt="Node.js 24" />
  <a href="https://pypi.org/project/docloc/"><img src="https://img.shields.io/badge/docloc-0.3.0-1F7A8C?logo=pypi&logoColor=white" alt="docloc 0.3.0" /></a>
  <img src="https://img.shields.io/badge/Agent_Insight-0.9.0_Integrated-1B365D" alt="Agent Insight 0.9.0 Integrated" />
  <img src="https://img.shields.io/badge/Tests-1895_Py_+_588_TS_Passing-2E7D32" alt="Tests Passing" />
</p>

**grounded-kb-qa** is a contract-first, multi-format, grounded knowledge-base Q&A system built from scratch to embed into any website, and verified in a real host integration with [Agent Insight 0.9.0](https://gitcode.com/openJiuwen/agent-insight). Designed around **verifiable citations, exact source locators, honest refusals, and a verified feedback loop**, it delivers zero-hallucination streaming answers with fixed-revision provenance even on local 8B and 2.7 GB small models.

---

## Key Features

- **Multi-Format Parsing & Verifiable Coordinates (Standalone Submodule [`docloc 0.3.0`](https://github.com/fanmm01/docloc))**
  - Extracted and published independently on PyPI (`pip install docloc`): pure-Python support for **14 document categories / 19 extensions** (`.md`, `.markdown`, `.txt`, `.rst`, `.csv`, `.tsv`, `.docx`, `.doc`, `.rtf`, `.xlsx`, `.xls`, `.pptx`, `.html`, `.htm`, `.mht`, `.mhtml`, `.epub`, `.chm`, `.pdf`) with no external office binaries required, plus an optional Tesseract OCR hook for scanned PDFs.
  - Preserves immutable source coordinates (line numbers, pages, slides, paragraph/table indices, Excel sheet & cell ranges), paired with content-hash incremental sync, immutable snapshots, and one-click rollback so historical citations never drift.
- **5-Stage Grounded Q&A & Honest Refusal**
  - Pipeline: `Candidate Selection → Grounded Synthesis → Coverage & Support Verification → Single Targeted Repair → Terminal Verdict`.
  - SSE streams **strictly emit `citation.ready` before verified `answer.delta`**, never leaking unverified drafts. Hovering a citation previews bounded context; clicking opens the fixed-revision Markdown document reader scrolled to the exact passage.
  - Explicitly separates complete answers, `partial`, `source_only`, and `refused`—refusing cleanly with zero irrelevant passages when evidence is missing or contradictory.
- **Heading-Aware Hybrid Retrieval & Neighbor Expansion**
  - Separates indexed search text from immutable citation text: Markdown section headings are prepended into BM25 & `bge-m3` embeddings while original text, content hashes, and line coordinates remain untouched. Uses Reciprocal Rank Fusion (RRF) plus same-section neighbor chunk expansion to recover code blocks and lists adjacent to headings.
- **Server-Side Deterministic Calculation Engine**
  - Pure standard-library `Decimal` engine verifies source operands and computes exact formulas with citations (zero LLM mental math), covering multi-step arithmetic & percentage chains, physical unit conversions (isolating non-equivalent units like business days), and single/cross-table Markdown aggregations with cross-chunk row deduplication and conflict detection.
- **Safe Multi-Turn Rewrite & Verified Feedback Loop**
  - Filters conversation history by active permissions, snapshot revision, and inference profile before rewriting follow-up references. Downvotes, refusals, and `source_only` answers auto-log to the issue queue; closing an issue requires retesting the original question against a newly published snapshot revision (`HTTP 422` otherwise).
- **Multi-Surface Delivery**
  - Shadow-DOM `WebWidget` (`<script>` tag or JS API), `WebUI` admin console, `qa` CLI, Python & TypeScript SDKs, `qa-mcp` (5 MCP tools for Antigravity, Cursor, and Claude Desktop), and an OpenAI-compatible `/v1/openai` endpoint.

---

## Architecture & Repository Layout

Dependencies flow strictly downward: **Clients (`WebUI` / `WebWidget` / `CLI` / `MCP` / `SDK`) → `ServiceAPI` → Domain Packages (`KBManagement` / `Q&A_Assistant` / `docloc`) → `Contracts`**. `ServiceAPI` wires `Infrastructure` adapters; domain packages never import web frameworks, databases, or model SDKs.

```mermaid
flowchart TB
    subgraph Clients["Clients & Host Integrations"]
        AI["Agent Insight 0.9.0 Host (widget.patch)"]
        WW["WebWidget Floating Plugin (Shadow DOM)"]
        UI["WebUI Admin Console"]
        CLI["qa CLI / qa-mcp / Python & TS SDKs"]
    end

    API["ServiceAPI (FastAPI · HTTP/SSE · Worker · /v1/openai · Loopback Boundary)"]

    subgraph Core["Domain Packages & Infrastructure"]
        QA["Q&A_Assistant (Rewrite · RRF Fusion · 5-Stage Guard · Decimal Calc)"]
        KB["KBManagement (Hash Sync · Immutable Snapshots · Rollback · Reader)"]
        DL["packages/docloc 0.3.0 (Git Submodule · 19-Extension Parser & Locators)"]
        INF["Infrastructure (SQLite · BM25/Dense · Ollama / llama.cpp / OpenAI Gateway)"]
    end

    CT["Contracts (Shared DTOs · Error Envelopes · OpenAPI & SSE Schemas)"]

    AI --> API
    WW --> API
    UI --> API
    CLI --> API
    API --> QA
    API --> KB
    API --> INF
    KB --> DL
    QA --> CT
    KB --> CT
    INF --> CT
```

Streaming answer event chain: `answer.accepted` → `inference.bound` → `selection.resolved` → `retrieval.completed` → `citation.ready*` → `answer.delta+` → `completed / refused / failed`.

| Path | Role & Highlights |
| --- | --- |
| [packages/docloc/](packages/docloc/) | **Git Submodule** ([fanmm01/docloc](https://github.com/fanmm01/docloc) `v0.3.0` / [PyPI](https://pypi.org/project/docloc/) / [Gitee](https://gitee.com/fan-yixu/docloc)): pure-Python 19-extension parsing, structure-aware chunking, locator proof, and context previews |
| [Contracts/](Contracts/) | Framework-free DTOs, error codes, and SSE event specs; exports [docs/openapi.json](docs/openapi.json) & [docs/events.schema.json](docs/events.schema.json) |
| [KBManagement/](KBManagement/) | Knowledge-base CRUD, local/URL/upload sources, content-hash incremental sync, immutable snapshots, explicit publish & rollback |
| [Q&A_Assistant/](Q&A_Assistant/) | KB routing, multi-turn query rewrite, hybrid RRF retrieval, 5-stage grounded generation, citation verification, and `Decimal` calculation |
| [Infrastructure/](Infrastructure/) | SQLite transactional storage, content-addressed snapshots, BM25/Dense indexes (optional NumPy acceleration), Ollama / llama.cpp / OpenAI-compatible adapters |
| [ServiceAPI/](ServiceAPI/) | FastAPI factory, authorization & policy guards, durable background import worker, fixed-revision reader, `/v1/openai` endpoint |
| [Clients/python/](Clients/python/), [Clients/cli/](Clients/cli/) | Thin Python HTTP/SSE SDK and Typer CLI (`qa`: `kb`, `content`, `models`, `ask`, `watch`, `ingest-url`, `feedback`) |
| [Clients/typescript/](Clients/typescript/) | `@qa/client` TypeScript HTTP/SSE SDK with generated contract types and freshness gates |
| [Clients/mcp/](Clients/mcp/) | `qa-mcp` MCP Server exposing 5 tools (`list_kbs`, `search_kb`, `ask_kb`, `read_citation`, `read_document`) |
| [WebUI/](WebUI/), [WebWidget/](WebWidget/) | Browser admin console and embeddable Shadow-DOM widget (see [WebWidget/README.md](WebWidget/README.md)) |
| [integrations/agent-insight/](integrations/agent-insight/) | Non-invasive Agent Insight 0.9.0 patch, one-command launcher, and Playwright E2E verification ([details](integrations/agent-insight/README.md)) |
| [Evaluation/](Evaluation/), [examples/](examples/) | Offline retrieval/Q&A evaluation harness, dual-origin widget mount examples, and `curl` recipes |
| [scripts/](scripts/), [docs/](docs/) | Unified `run.py` launcher, contract/distribution checks, offline trace viewer, benchmark probes, report builder, and full documentation |

---

## Quantitative Benchmarks & Verification Gate

All benchmarks were executed against fixed snapshots on isolated databases (raw JSON evidence is tracked under [docs/course/evidence/](docs/course/evidence/)):

| Dimension | Verified Result | Evidence |
| --- | --- | --- |
| **Retrieval Quality (29 cases)** | Heading-context RRF fusion hits **`29/29`** Top-3; music 9-case (6 semantic paraphrases) MRR@3 improved from `0.426` to **`0.944`**; 20 synthetic cases MRR@3 **`0.975`** | [Item 6 Report](docs/course/第6项-检索质量与流式交互-验收-2026-11-20.md) |
| **End-to-End Q&A (36 cases, Dual Models)** | Both local `qwen3:8b` and cloud `deepseek-v4.1-flash` achieved **`25/25` grounded answers, `11/11` refusals, `52/52` exact citations, `0` failures** (vs bare LLM `1/25` & `7/11` fabrications; 4K full-corpus prompt `18/25`) | [Item 5 Report](docs/course/第5项-回答准确性与引用溯源-验收-2026-11-20.md) |
| **Edge Small-Model Comparison (`qwen3.5:2b`)** | Same hardware (RTX 5060) & codebase: `2B` (2.7 GB) with our RAG reached **`21/25` answerable, `10/11*` refusals, `0` invalid citations, `0` failures**, cutting Holdout median latency from `7.59 s` to **`6.11 s`** (`*` upgraded `calculation.py` solves `U10`; `10/10` on remaining unanswerables) | [2B Evidence](docs/course/evidence/qwen3_5_2b/) |
| **Non-Truncating Context Scaling (375 runs/model)** | Increasing prompt corpus from `1.2K` to `9.8K tokens` (0% truncation): `qwen3:8b` (12K ctx) exact-line accuracy drops **`93.3% → 62.7%`**, full compliance drops **`90.7% → 54.7%`**; `qwen3.5:2b` (16K ctx) fluctuates **`37.3%–62.7%`**, confirming larger windows cannot replace retrieval + server verification | [8B Scatter JSON](docs/course/evidence/doc_scale_scatter_qwen3_8b.json) · [2B Scatter JSON](docs/course/evidence/qwen3_5_2b/doc_scale_scatter_qwen3_5_2b.json) |
| **Multi-Turn & Feedback Loop** | 24 holdout multi-turn cases: **`20/20`** answerable follow-ups, **`4/4`** clarification/refusals, **`0/23`** bad citations; live Edge E2E verified downvote/refusal → issue → publish → retest → close | [Item 4](docs/course/第4项-插件集成与多轮问答-验收-2026-11-20.md) · [Item 7](docs/course/第7项-反馈与持续优化-验收-2026-11-21.md) |
| **Full-Stack Regression Gate** | Post-audit `main`: **`1,895 passed, 3 skipped, 0 failed`** Python pytest; `ruff` 0 warnings; OpenAPI & TS types in sync; **`583/583`** Vitest + **`5/5`** `@qa/client`; `docloc 0.3.0` `mypy --strict` 24/24 & `verify_release.py` green | `python scripts/run.py test gate` |

---

## Real Open-Source Host Integration: Agent Insight 0.9.0

Mounted into openJiuwen's [Agent Insight 0.9.0](https://gitcode.com/openJiuwen/agent-insight) (`9c7d5cb0`) via a minimal same-origin patch ([widget.patch](integrations/agent-insight/widget.patch)) with zero modifications to the host database or business routes. Model runtime, Q&A API, host UI, and admin UI run on isolated loopback ports (`28580–28583`).

| First-Turn Q&A in Host Workspace (`qa.md` L46) | Clickable Fixed-Revision Citation Highlight |
| :---: | :---: |
| ![Agent Insight workspace Q&A](docs/course/evidence/agent-insight/workspace-qa.png) | ![Fixed-revision citation verification](docs/course/evidence/agent-insight/citation.png) |

One-command demo and browser E2E verification (full setup in [integrations/agent-insight/README.md](integrations/agent-insight/README.md)):

```powershell
.\.venv\Scripts\python.exe integrations/agent-insight/demo.py
# In a second terminal, run Playwright browser verification:
node integrations/agent-insight/verify.mjs
```

---

## Installation & Quick Start

### Prerequisites

- **Python `3.12`** and [`uv`](https://docs.astral.sh/uv/)
- **Node.js `24`** (for `WebUI`, `WebWidget`, and `@qa/client`)
- **Model runtime**: local [Ollama](https://ollama.com/) (`qwen3:8b` + `bge-m3:latest`), `llama.cpp`, or an OpenAI-compatible gateway

### 1. Clone & Install Dependencies

A plain `git clone` works out of the box—`python scripts/run.py setup` automatically detects and initializes the `packages/docloc` submodule before syncing packages, with no extra manual step required:

```bash
git clone https://github.com/fanmm01/grounded-kb-qa.git
cd grounded-kb-qa

# Auto-initialize missing submodules (packages/docloc) + install all Python & Node dependencies
python scripts/run.py setup
```

> If you skip `run.py setup` and run `uv sync` manually, pass `--recurse-submodules` to `git clone` (or run `git submodule update --init --recursive`).

### 2. Initialize Config & Launch in One Step (Recommended)

```bash
# Generate a personal .env preset (personal-all | personal-notes | tech-docs | legal-docs)
python scripts/run.py init --preset personal-all --provider deepseek

# Explicitly migrate (if needed) and launch qa-api + qa-worker + WebUI
python scripts/run.py up
# Single-port production WebUI + cloud provider without local Ollama:
python scripts/run.py up --prod-web --no-ollama --open
# Backend smoke check with automatic shutdown after 20s:
python scripts/run.py up --no-web --exit-after 20
# Capture redacted prompt/output traces for this launch only (does not edit .env):
python scripts/run.py up --debug
```

`scripts/run.py` loads `.env`, prints every resolved setting (mode, data dir, ports, chunking parameters, model endpoints), auto-probes `http://127.0.0.1:11434` when `QA_RUNTIME_TARGETS`/`QA_RUNTIME_ENDPOINTS` are empty, and terminates only the process trees it started.

<details>
<summary><strong>Advanced: Step-by-Step Launch & Minimal API Probe</strong></summary>

> `qa-api` reads process environment variables only (it does not load `.env` or auto-probe Ollama). Export `QA_MODE=operational`, `QA_DATA_DIR`, `QA_CHUNK_TARGET_TOKENS`, `QA_CHUNK_OVERLAP_TOKENS`, `QA_RUNTIME_TARGETS`, and `QA_RUNTIME_ENDPOINTS` first (see [docs/development.md](docs/development.md) §10).

```bash
uv sync --all-packages --group dev
npm ci
uv run --all-packages python -m qa_service.migrate --target head
uv run --all-packages qa-api       # listens on 127.0.0.1:8000 by default
uv run --all-packages qa-worker    # processes durable import jobs in a second terminal
uv run --all-packages qa --help
```

Minimal health & capability probe (in default `QA_MODE=scaffold`, business endpoints honestly return `501`):

```bash
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/v1/capabilities
```

</details>

---

## Integration Surfaces & Workflows

### 1. Embeddable `WebWidget`

Builds to a standalone IIFE (`dist/qa-widget.iife.js`) and ES module (`dist/qa-widget.js`) with Shadow DOM style isolation. Set `QA_ALLOWED_ORIGINS` on the server to the host's exact origin. Full attributes and JS mount API in [WebWidget/README.md](WebWidget/README.md).

```html
<script
  src="https://qa.example.com/widget/qa-widget.iife.js"
  data-api-base="https://qa.example.com"
  data-title="KB Assistant"
  data-kb-ids="kb_product,kb_faq"
  data-max-kbs="2"
  defer
></script>
```

### 2. CLI Ingestion, Directory Watching & Q&A

```bash
qa kb list --json
qa ingest-url kb_notes https://example.com/article
qa ingest-url kb_notes --url-file urls.txt
qa watch kb_notes ./notes --debounce 3.0
qa watch --config var/watch.json          # {"roots":[{"kb_id":"kb_notes","path":"./notes","debounce":3.0}]}
qa ask --kb kb_notes "What are the prerequisites?"   # add --full-source / --source-output DIR, or --json --include-context
```

> Downstream AI agents should consume citation detail JSON, `GET .../document?format=markdown`, or the MCP tools below rather than scraping HTML or terminal text.

### 3. MCP Server & OpenAI-Compatible Endpoint

- **MCP (`qa-mcp`)**: installed at `.venv/Scripts/qa-mcp.exe` (Windows) or `.venv/bin/qa-mcp` (macOS/Linux), providing `list_kbs`, `search_kb`, `ask_kb`, `read_citation`, and `read_document` for Antigravity, Cursor, and Claude Desktop.
- **OpenAI-Compatible API**: set `QA_OPENAI_PROFILE_ID`, point any OpenAI client to `http://127.0.0.1:8000/v1/openai`, and select `kb:auto` or `kb:<kb_id>`.
- Configuration guide: [docs/mcp.md](docs/mcp.md) and [docs/models.md#外接-openai-compatible-生成模型](docs/models.md#外接-openai-compatible-生成模型).

---

## Operating Modes, Diagnostics & Tuning

### Modes

- **`QA_MODE=scaffold` (default)**: `/healthz` returns `200`, `/readyz` returns `503`, and business endpoints return `501` without creating databases or probing runtimes.
- **`QA_MODE=operational`**: requires explicit migration plus running `qa-api` and `qa-worker`. Inspect `GET /v1/capabilities` for live feature readiness; unready model runtimes return explicit codes such as `PROVIDER_UNAVAILABLE` or `MODEL_CAPABILITY_MISSING`.
- Job events use persistent JSON replay (not SSE); answer streams support `Last-Event-ID` resumption.

### Three-Channel Troubleshooting (Full Reference: [docs/错误详解.md](docs/错误详解.md))

| Symptom | Channel | Meaning & Where to Look |
| --- | --- | --- |
| Non-2xx `POST` + `{"error":{"code":...}}` | HTTP | Request rejected; check [HTTP Error Table](docs/错误详解.md#2-通道-ahttp-错误码全表) and `X-Request-ID` |
| `202` accepted, terminal state `failed` | Answer execution | Policy/config/runtime failure; inspect `answers.error_code` & event chain |
| `202` accepted, terminal state `refused` | Answer execution | Honest refusal due to missing/conflicting evidence (`refusal_reason`—**not a crash**) |

```bash
python scripts/run.py status                                   # Read-only API/readyz, port, Ollama & data-dir check
python scripts/run.py doctor                                   # Verify Python/uv/Node toolchain
python scripts/answer_trace.py <answer_id> --data-dir var      # Read-only answer metadata (add --include-payload for redacted prompts)
curl -s http://127.0.0.1:8000/v1/inference-profiles
curl -s http://127.0.0.1:8000/v1/answers/<answer_id>/events
```

<details>
<summary><strong>Key Tuning Environment Variables (Full list in <code>.env.example</code>)</strong></summary>

| Variable | Purpose |
| --- | --- |
| `QA_GENERATION_CONTEXT_TOKENS` | Generation context cap (default `8192`; lower to `2048` on constrained hardware) |
| `QA_RETRIEVAL_FETCH_K` / `QA_CANDIDATE_POOL_K` | Per-KB per-channel fetch count (`30`) and final candidate pool cap (`10`) |
| `QA_ANSWER_MAX_POINTS` | Maximum grounded synthesis points per answer (`8`) |
| `QA_ENABLE_QUERY_REWRITE=true` | Enable context-aware multi-turn follow-up query rewriting |
| `QA_ANSWER_STYLE=conversational` | Use a more conversational grounded answer style |
| `QA_DENSE_NUMPY_DISK_CACHE=true` | Cache derived NumPy dense matrices on disk (verified against content-addressed JSON snapshots) |
| `QA_ORGANIZED_ANSWERS=false` | Reproduce legacy verbatim-excerpt pipeline (default `true` uses 5-stage grounded synthesis) |

</details>

---

## Testing & Quality Gates

```bash
# Recommended: run the full documented verification gate
python scripts/run.py test gate
python scripts/run.py test --list     # fast | backend | frontend | gate | all | e2e | e2e-p4 | live

# Or run individual checks:
uv run --all-packages pytest -q
uv run --all-packages ruff check .
uv run --all-packages python scripts/export_contracts.py --check
uv run --all-packages python scripts/check_distribution.py --check
npm run typecheck && npm run build && npm run test:scaffold
npm run test:e2e                      # Real Edge + temporary qa-api/qa-worker (run one at a time)
```

> Regenerate TypeScript contract types after schema edits via `npm run gen:types -w @qa/client`. On Windows, if a standalone `qa-api.exe` holds `.venv` entrypoints open, temporarily pass `uv run --no-sync --all-packages ...`.

---

## Deliverables & Documentation Index

### Final Course Deliverables (`docs/course/`, Chinese)

- Final 6-Page Technical Report (with `qwen3.5:2b` Fig 5; verified 6 pages in both Word & WPS): [开源社区实践作业-任务三-问答小助手-文字报告-6页终版.docx](docs/course/开源社区实践作业-任务三-问答小助手-文字报告-6页终版.docx)
- Final Defense Slides (with backup appendix): [开源社区实践作业-任务三-答辩PPT-优化v3-含备答附页.pptx](docs/course/开源社区实践作业-任务三-答辩PPT-优化v3-含备答附页.pptx)
- Final Defense Script: [开源社区实践作业-任务三-答辩文字稿-v3.md](docs/course/开源社区实践作业-任务三-答辩文字稿-v3.md)
- Original Assignment Spec: [docs/course/课程任务.md](docs/course/课程任务.md)

### Engineering Documentation

| Document | Topic |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) · [docs/整体运行时工作流-简版.md](docs/整体运行时工作流-简版.md) | Layered architecture, boundaries, and runtime data flows |
| [docs/api.md](docs/api.md) · [docs/openapi.json](docs/openapi.json) · [docs/events.schema.json](docs/events.schema.json) | HTTP API, error envelopes, SSE schemas, and exported contracts |
| [docs/models.md](docs/models.md) · [docs/mcp.md](docs/mcp.md) | Local Ollama / OpenAI-compatible gateways, MCP, and client setup |
| [docs/development.md](docs/development.md) · [docs/acceptance.md](docs/acceptance.md) | Dev setup, explicit migrations, operational startup, and acceptance gates |
| [docs/错误详解.md](docs/错误详解.md) | Complete three-channel error reference & incident postmortems |
| [docs/小模型RAG问答可用性调整方案与实施计划.md](docs/小模型RAG问答可用性调整方案与实施计划.md) · [docs/引用上下文预览与Markdown阅读方案.md](docs/引用上下文预览与Markdown阅读方案.md) | 5-stage grounded Q&A and fixed-revision citation reader design |

---

## Security Boundary & Credits

- **Deployment Boundary**: Out of the box, the API runs as a single-user loopback / controlled-intranet service (`POST /v1/widget/tickets` tokens are not yet enforced for per-request authentication). Before exposing private knowledge bases to public multi-tenant traffic, place OAuth/RBAC KB-level authorization and rate limiting at your reverse proxy or API gateway.
- **Team Credits**: Yixu Fan (topic, architecture, evaluation & iteration), Jiamin Chen (Agent Insight host integration & testing), Bingcheng Jiang (defense slides & presentation materials); implementation was developed collaboratively by the team with LLM assistance.
- **Related Repositories**:
  - Main workspace: [github.com/fanmm01/grounded-kb-qa](https://github.com/fanmm01/grounded-kb-qa) (formerly `MUtils_web-AI`)
  - Standalone document parser & locator library `docloc`: [GitHub](https://github.com/fanmm01/docloc) · [Gitee](https://gitee.com/fan-yixu/docloc) · [PyPI](https://pypi.org/project/docloc/)
  - Integrated host platform: [openJiuwen / Agent Insight](https://gitcode.com/openJiuwen/agent-insight)
