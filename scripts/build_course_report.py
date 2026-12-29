from __future__ import annotations

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch
import numpy as np
from PIL import Image

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor


ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = ROOT / "docs" / "course" / "report_assets"
EVIDENCE_DIR = ROOT / "docs" / "course" / "evidence" / "agent-insight"
OUT_DOCX = ROOT / "docs" / "course" / "开源社区实践作业-任务三-问答小助手-文字报告.docx"

HEX_NAVY = "1B365D"
HEX_BLUE = "2B5B84"
HEX_TEAL = "1F7A8C"
HEX_LIGHT_BG = "F2F5F9"
HEX_BORDER = "C7D2E0"

RGB_NAVY = RGBColor(0x1B, 0x36, 0x5D)
RGB_BLUE = RGBColor(0x2B, 0x5B, 0x84)
RGB_TEXT = RGBColor(0x1F, 0x29, 0x37)
RGB_MUTED = RGBColor(0x5A, 0x67, 0x78)

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False


def ensure_dirs() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Figure 1: System Architecture & Grounded QA State Machine
# ---------------------------------------------------------------------------
def build_fig1_architecture() -> Path:
    out_path = ASSETS_DIR / "fig1_architecture.png"
    fig, ax = plt.subplots(figsize=(11.2, 4.55), dpi=300)
    ax.set_xlim(0, 112)
    ax.set_ylim(0, 45.5)
    ax.axis("off")

    def box(
        x: float, y: float, w: float, h: float, title: str, subtitle: str = "",
        fc: str = "#F4F7FB", ec: str = "#2B5B84", tc: str = "#1B365D",
        lw: float = 1.2, title_size: float = 9.2, sub_size: float = 7.6,
    ) -> None:
        patch = FancyBboxPatch(
            (x, y), w, h,
            boxstyle="round,pad=0.35,rounding_size=0.8",
            facecolor=fc, edgecolor=ec, linewidth=lw,
        )
        ax.add_patch(patch)
        if subtitle:
            ax.text(x + w / 2, y + h * 0.64, title, ha="center", va="center", fontsize=title_size, fontweight="bold", color=tc)
            ax.text(x + w / 2, y + h * 0.28, subtitle, ha="center", va="center", fontsize=sub_size, color="#374151")
        else:
            ax.text(x + w / 2, y + h / 2, title, ha="center", va="center", fontsize=title_size, fontweight="bold", color=tc)

    def arrow(x1: float, y1: float, x2: float, y2: float, color: str = "#4B5563") -> None:
        ax.annotate("", xy=(x2, y2), xytext=(x1, y1), arrowprops=dict(arrowstyle="-|>,head_width=0.28,head_length=0.45", color=color, lw=1.15))

    layers = [
        (37.2, 6.8, "多端入口\n与宿主集成", "#EBF3FA", "#2B5B84"),
        (27.8, 7.0, "服务装配层\nServiceAPI", "#EEF7F6", "#1F7A8C"),
        (17.3, 8.0, "核心业务层\n与基础设施", "#F6F4FA", "#5B4B8A"),
        (9.8, 5.2, "公共接口契约", "#FFF7ED", "#C26D1F"),
    ]
    for y, h, lbl, fc, ec in layers:
        box(1.0, y, 13.5, h, lbl, fc=fc, ec=ec, tc=ec, title_size=8.4)

    box(17.0, 37.7, 21.5, 6.0, "Agent Insight 0.9.0 宿主", "补丁无侵入挂载 · 同源脚本加载", fc="#E6F2FF", ec="#1B365D", lw=1.5)
    box(40.5, 37.7, 17.5, 6.0, "WebWidget 插件", "任意网站悬浮球与流式对话", fc="#F4F7FB", ec="#2B5B84")
    box(60.0, 37.7, 15.5, 6.0, "WebUI 管理端", "建库 / 版本 / 模型 / 反馈", fc="#F4F7FB", ec="#2B5B84")
    box(77.5, 37.7, 16.0, 6.0, "命令行 CLI 与 MCP", "目录同步 / 网页剪藏", fc="#F4F7FB", ec="#2B5B84")
    box(95.5, 37.7, 15.0, 6.0, "Python / TS SDK", "自动生成接口类型", fc="#F4F7FB", ec="#2B5B84")

    box(
        17.0, 28.0, 93.5, 6.5,
        "ServiceAPI（FastAPI 统一装配入口 · HTTP/SSE 服务 · 后台导入 Worker · 回环安全边界）",
        "统一错误返回 / 请求追踪号 X-Request-ID / 跨域白名单 / 权限与推理策略校验 / 流式断点续传",
        fc="#EBF7F7", ec="#1F7A8C", tc="#134E5E", title_size=9.2,
    )
    for cx in [27.7, 49.2, 67.7, 85.5, 103.0]:
        arrow(cx, 37.7, cx, 34.6, "#2B5B84")

    box(
        17.0, 17.6, 29.0, 7.5,
        "Q&A_Assistant（问答核心）",
        "多轮指代改写 · 混合检索 · 邻块补充\n有据整理 · 覆盖与支持校验 · 诚实拒答/算式",
        fc="#F3F0FA", ec="#5B4B8A", tc="#3B2F63", title_size=8.8,
    )
    box(
        48.0, 17.6, 30.0, 7.5,
        "KBManagement（知识库域）",
        "多格式解析定位 · 哈希增量同步 · 不可变快照\n显式发布与回滚 · 原文固定版本阅读",
        fc="#F3F0FA", ec="#5B4B8A", tc="#3B2F63", title_size=8.8,
    )
    box(
        80.0, 17.6, 30.5, 7.5,
        "Infrastructure（基础设施层）",
        "SQLite 事务存储 · BM25 与向量索引\nOllama / llama.cpp / OpenAI 兼容适配",
        fc="#EEF6EE", ec="#2E7D32", tc="#1B5E20", title_size=8.8,
    )
    for cx in [31.5, 63.0, 95.2]:
        arrow(cx, 28.0, cx, 25.2, "#1F7A8C")

    box(
        17.0, 10.0, 93.5, 4.8,
        "Contracts（公共接口契约 · 不依赖任何框架或数据库）",
        "统一数据模型 / 错误码 / 流式事件规范 · 自动导出 OpenAPI 与事件 Schema 做一致性校验",
        fc="#FFF7ED", ec="#C26D1F", tc="#8A4B0E", title_size=8.8,
    )
    for cx in [31.5, 63.0, 95.2]:
        arrow(cx, 17.6, cx, 14.9, "#8A4B0E")

    strip = FancyBboxPatch(
        (1.0, 1.0), 109.5, 6.8,
        boxstyle="round,pad=0.25,rounding_size=0.6",
        facecolor="#F8FAFC", edgecolor="#94A3B8", linewidth=1.0, linestyle="--",
    )
    ax.add_patch(strip)
    ax.text(2.4, 6.4, "流式问答事件顺序：", fontsize=8.4, fontweight="bold", color="#1B365D", va="center")
    stages = [
        ("accepted", "#E2E8F0", "#1E293B"),
        ("inference.bound", "#E0F2FE", "#0369A1"),
        ("selection.resolved", "#E0F2FE", "#0369A1"),
        ("retrieval.completed", "#E0F2FE", "#0369A1"),
        ("citation.ready*", "#DCFCE7", "#15803D"),
        ("answer.delta+", "#DCFCE7", "#15803D"),
        ("completed / refused", "#1B365D", "#FFFFFF"),
    ]
    sx = 2.4
    widths = [11.0, 14.5, 15.8, 16.5, 13.8, 13.5, 16.2]
    for i, ((st, bg, fg), w) in enumerate(zip(stages, widths)):
        p = FancyBboxPatch((sx, 1.9), w, 3.0, boxstyle="round,pad=0.15,rounding_size=0.5", facecolor=bg, edgecolor="#64748B" if bg != "#1B365D" else "#1B365D", linewidth=0.9)
        ax.add_patch(p)
        ax.text(sx + w / 2, 3.4, st, ha="center", va="center", fontsize=7.6, fontweight="bold", color=fg)
        if i < len(stages) - 1:
            arrow(sx + w + 0.15, 3.4, sx + w + 1.15, 3.4, "#64748B")
        sx += w + 1.3

    plt.tight_layout(pad=0.2)
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path


# ---------------------------------------------------------------------------
# Figure 2: Real Agent Insight 0.9.0 Integration Screenshots Composite (3-panel Retina)
# ---------------------------------------------------------------------------
def build_fig2_agent_insight() -> Path:
    out_path = ASSETS_DIR / "fig2_agent_insight.png"
    shot_dir = ROOT / "docs" / "course" / "ppt_assets_v3" / "screenshots"
    if (shot_dir / "s03_1_workspace_qa.png").exists() and (shot_dir / "s09_followup_install.png").exists():
        img1 = Image.open(shot_dir / "s03_1_workspace_qa.png").convert("RGB")
        # Crop crisp inline context preview + refusal pair or show 3 clean panels
        im2_raw = Image.open(shot_dir / "s03_2_context_preview.png").convert("RGB")
        w2, h2 = im2_raw.size
        img2 = im2_raw.crop((int(w2 * 0.44), int(h2 * 0.08), int(w2 * 1.0), int(h2 * 0.90)))
        im3_raw = Image.open(shot_dir / "s09_followup_install.png").convert("RGB")
        w3, h3 = im3_raw.size
        img3 = im3_raw.crop((int(w3 * 0.44), int(h3 * 0.08), int(w3 * 1.0), int(h3 * 0.90)))

        fig, axes = plt.subplots(1, 3, figsize=(11.4, 2.85), dpi=300, gridspec_kw={"width_ratios": [1.35, 1.0, 1.0]})
        panels = [
            (img1, "(a) 宿主工作区首问环境\n（锁定 qa.md 第 46 行）"),
            (img2, "(b) 行内预览上下文\n（高亮 L46 原文及相邻行）"),
            (img3, "(c) 同会话追问安装命令\n（答出命令并锁第 50 行）"),
        ]
        for ax, (im, title) in zip(axes, panels):
            ax.imshow(im)
            ax.set_xticks([])
            ax.set_yticks([])
            for spine in ax.spines.values():
                spine.set_edgecolor("#94A3B8")
                spine.set_linewidth(1.0)
            ax.set_xlabel(title, fontsize=8.0, color="#1F2937", labelpad=5, fontweight="bold")
        plt.tight_layout(pad=0.45, w_pad=0.6)
        fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor="white")
        plt.close(fig)
        return out_path

    img1 = Image.open(EVIDENCE_DIR / "workspace-qa.png").convert("RGB")
    img2 = Image.open(EVIDENCE_DIR / "followup.png").convert("RGB")

    fig, axes = plt.subplots(1, 2, figsize=(11.0, 3.55), dpi=300)
    panels = [
        (img1, "(a) Agent Insight 工作区首轮提问（引用定位到 qa.md 第 46 行，附反馈按钮）"),
        (img2, "(b) 同会话连续追问“默认端口”（保留上下文，定位到 qa.md 第 50 行）"),
    ]
    for ax, (im, title) in zip(axes, panels):
        ax.imshow(im)
        ax.set_xticks([])
        ax.set_yticks([])
        for spine in ax.spines.values():
            spine.set_edgecolor("#94A3B8")
            spine.set_linewidth(1.0)
        ax.set_xlabel(title, fontsize=8.4, color="#1F2937", labelpad=5, fontweight="bold")

    plt.tight_layout(pad=0.5, w_pad=0.8)
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path


# ---------------------------------------------------------------------------
# Figure 4: Non-Truncating Document-Scale Degradation Scatter (Scheme 2-B, 375 runs)
# ---------------------------------------------------------------------------
def build_fig4_doc_scale_scatter() -> Path:
    import json

    out_path = ASSETS_DIR / "fig4_doc_scale_scatter.png"
    src = ROOT / "docs" / "course" / "evidence" / "doc_scale_scatter_qwen3_8b.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    tiers = data["tiers"]
    num_ctx = data["num_ctx"]

    fig, ax = plt.subplots(figsize=(9.8, 2.75), dpi=300)
    xs_mean = [t["mean_tok"] / 1000.0 for t in tiers]
    line_means = [t["line_mean_pct"] for t in tiers]
    full_means = [t["full_mean_pct"] for t in tiers]

    jitter = [-0.14, 0.0, 0.14]
    for t in tiers:
        xk = t["mean_tok"] / 1000.0
        for idx, tr in enumerate(t["trials"]):
            jx = xk + jitter[idx % len(jitter)]
            ax.scatter(jx, tr["line_rate"], color="#1B365D", alpha=0.35, s=30, edgecolors="none", zorder=3)
            ax.scatter(jx, tr["full_rate"], color="#1F7A8C", alpha=0.38, s=30, marker="s", edgecolors="none", zorder=3)

    ax.plot(xs_mean, line_means, color="#1B365D", lw=2.1, marker="o", markersize=6.0, label="精准行号命中率（3 次独立测试均值）", zorder=5)
    ax.plot(xs_mean, full_means, color="#1F7A8C", lw=2.3, marker="s", markersize=5.8, label="四项全合规率（3 次独立测试均值）", zorder=6)

    ax.axhline(100.0, color="#1F7A8C", linestyle="--", linewidth=1.3, alpha=0.75, zorder=2)
    ax.text(xs_mean[-1], 103.0, "本系统（混合检索 + 精确坐标）：100%", ha="right", va="bottom", fontsize=8.8, fontweight="bold", color="#1F7A8C")

    halo = dict(facecolor="white", edgecolor="none", pad=0.8, alpha=0.88)
    for xk, lm, fm in zip(xs_mean, line_means, full_means):
        top_off = 2.4 if lm >= 92 else 3.2
        ax.text(xk, lm + top_off, f"{lm:.1f}%", ha="center", va="bottom", fontsize=8.3, fontweight="bold", color="#1B365D", bbox=halo, zorder=7)
        ax.text(xk, fm - 4.5, f"{fm:.1f}%", ha="center", va="top", fontsize=8.3, fontweight="bold", color="#1F7A8C", bbox=halo, zorder=7)

    ax.set_ylim(0, 116)
    ax.set_xlim(0.5, 10.5)
    ax.set_yticks([0, 20, 40, 60, 80, 100])
    ax.set_yticklabels(["0%", "20%", "40%", "60%", "80%", "100%"], fontsize=8.5, color="#475569")
    ax.set_xlabel(f"塞入提示词的文档体量（千 tokens，固定窗口 {num_ctx:,} 完全不截断，每档 3 次实测）", fontsize=9.0, fontweight="bold", color="#1F2937", labelpad=5)
    ax.set_ylabel("25 道事实题准确率", fontsize=9.0, fontweight="bold", color="#1F2937", labelpad=5)
    ax.tick_params(axis="x", labelsize=8.5, colors="#475569")
    ax.grid(axis="y", linestyle="--", alpha=0.40, color="#CBD5E1")
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend(loc="lower left", frameon=True, facecolor="white", edgecolor="#CBD5E1", fontsize=8.3)

    plt.tight_layout(pad=0.25)
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path


# ---------------------------------------------------------------------------
# Figure 3: Quantitative Experiments (Human-readable labels, zero date codes!)
# ---------------------------------------------------------------------------
def build_fig3_experiments() -> Path:
    out_path = ASSETS_DIR / "fig3_experiments.png"
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.2, 2.65), dpi=300)

    modes = ["BM25\n关键词", "向量检索\n(bge-m3)", "RRF 混合\n融合(默认)", "融合+\n词面重排"]
    old_mrr = [0.370, 0.426, 0.426, 0.370]
    new_mrr = [0.667, 0.889, 0.944, 0.593]
    x = np.arange(len(modes))
    w = 0.35

    b1 = ax1.bar(x - w / 2, old_mrr, w, label="普通切块索引（11月20日实测）", color="#94A3B8", edgecolor="#64748B", linewidth=0.7)
    b2 = ax1.bar(x + w / 2, new_mrr, w, label="标题上下文索引（11月21日终版）", color="#1F7A8C", edgecolor="#134E5E", linewidth=0.7)
    b2[2].set_facecolor("#1B365D")
    b2[2].set_edgecolor("#0F2342")

    for rect in b1:
        h = rect.get_height()
        ax1.text(rect.get_x() + rect.get_width() / 2, h + 0.02, f"{h:.3f}", ha="center", va="bottom", fontsize=7.6, color="#475569")
    for idx, rect in enumerate(b2):
        h = rect.get_height()
        ax1.text(
            rect.get_x() + rect.get_width() / 2, h + 0.02, f"{h:.3f}", ha="center", va="bottom",
            fontsize=7.8, fontweight="bold" if idx == 2 else "normal",
            color="#1B365D" if idx == 2 else "#134E5E",
        )

    ax1.set_ylim(0, 1.32)
    ax1.set_yticks([0.0, 0.2, 0.4, 0.6, 0.8, 1.0, 1.2])
    ax1.set_ylabel("MRR@3", fontsize=8.8, fontweight="bold", color="#1F2937")
    ax1.set_title("(a) 检索方式对比（乐理 9 题 MRR@3）", fontsize=9.2, fontweight="bold", color="#1B365D", pad=7)
    ax1.set_xticks(x)
    ax1.set_xticklabels(modes, fontsize=8.0)
    ax1.grid(axis="y", linestyle="--", alpha=0.45, color="#CBD5E1")
    ax1.set_axisbelow(True)
    ax1.spines["top"].set_visible(False)
    ax1.spines["right"].set_visible(False)
    ax1.legend(frameon=False, fontsize=7.6, loc="upper right")

    metrics = ["有据可核验\n答对率", "库外 / 冲突\n规范拒答率", "原文精确行号\n定位准确率"]

    x2 = np.arange(len(metrics))
    bw = 0.20

    r0 = ax2.bar(x2 - 1.5 * bw, [4.0, 36.4, 0.0], bw, label="裸模型对照（无库）", color="#DC2626", edgecolor="#991B1B", linewidth=0.6)
    r1 = ax2.bar(x2 - 0.5 * bw, [72.0, 100.0, 72.0], bw, label="简单提示词（附文档·4096）", color="#0284C7", edgecolor="#0369A1", linewidth=0.6)
    r2 = ax2.bar(x2 + 0.5 * bw, [1.5, 100.0, 88.6], bw, label="第二代初版（11月20日）", color="#94A3B8", edgecolor="#64748B", linewidth=0.6)
    r3 = ax2.bar(x2 + 1.5 * bw, [100.0, 100.0, 100.0], bw, label="最终版本·双模型（11月21日）", color="#1B365D", edgecolor="#0F2342", linewidth=0.6)

    for idx, (rect, lbl) in enumerate(zip(r0, ["1/25", "4/11", "—\n无库"])):
        h = rect.get_height()
        ax2.text(
            rect.get_x() + rect.get_width() / 2, h + 2.0, lbl, ha="center", va="bottom",
            fontsize=6.4 if idx == 2 else 6.8, fontweight="bold",
            color="#64748B" if idx == 2 else "#991B1B",
        )
    for rects, lbls, col in [
        (r1, ["18/25", "11/11", "18/25"], "#0369A1"),
        (r2, ["0/6", "1/1", "62/70"], "#475569"),
        (r3, ["25/25", "11/11", "52/52"], "#1B365D"),
    ]:
        for rect, lbl in zip(rects, lbls):
            h = rect.get_height()
            ax2.text(rect.get_x() + rect.get_width() / 2, h + 2.0, lbl, ha="center", va="bottom", fontsize=6.8, fontweight="bold", color=col)

    ax2.set_ylim(0, 138)
    ax2.set_ylabel("通过率 (%)", fontsize=8.8, fontweight="bold", color="#1F2937")
    ax2.set_title("(b) 从基线对照到最终版本的问答效果对比", fontsize=9.2, fontweight="bold", color="#1B365D", pad=7)
    ax2.set_xticks(x2)
    ax2.set_xticklabels(metrics, fontsize=8.0)
    ax2.grid(axis="y", linestyle="--", alpha=0.45, color="#CBD5E1")
    ax2.set_axisbelow(True)
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_visible(False)
    ax2.legend(frameon=False, fontsize=6.8, loc="upper left", ncol=2, columnspacing=0.6)

    plt.tight_layout(pad=0.6, w_pad=1.0)
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path


# ---------------------------------------------------------------------------
# Word Helpers (Strictly 小4号 = 12pt body text)
# ---------------------------------------------------------------------------
def set_run_font(
    run, size_pt: float = 12.0, east_asia: str = "宋体", ascii_font: str = "Times New Roman",
    bold: bool = False, color: RGBColor | None = RGB_TEXT,
) -> None:
    run.font.size = Pt(size_pt)
    run.font.name = ascii_font
    run.bold = bold
    if color is not None:
        run.font.color.rgb = color
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:ascii"), ascii_font)
    rFonts.set(qn("w:hAnsi"), ascii_font)
    rFonts.set(qn("w:cs"), ascii_font)
    rFonts.set(qn("w:eastAsia"), east_asia)


def add_p_bottom_border(paragraph, color_hex: str = HEX_NAVY, sz: str = "8") -> None:
    pPr = paragraph._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), sz)
    bottom.set(qn("w:space"), "3")
    bottom.set(qn("w:color"), color_hex)
    pBdr.append(bottom)
    pPr.append(pBdr)


def set_cell_shading(cell, fill_hex: str) -> None:
    cell._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>'))


def set_cell_margins(cell, top: int = 55, bottom: int = 55, left: int = 90, right: int = 90) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement("w:tcMar")
    for side, val in [("top", top), ("bottom", bottom), ("left", left), ("right", right)]:
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tcMar.append(node)
    tcPr.append(tcMar)


def set_table_three_line_borders(table) -> None:
    # Deprecated direct append helper kept for compatibility; see _apply_table_pr.
    pass


def _apply_table_pr(table, col_widths_cm: list[float], *, three_line: bool) -> list[int]:
    """Write ECMA-376 canonical <w:tblPr> child order + exact <w:tblGrid> and <w:tcW>.

    Word, WPS GUI, WPS COM, and LibreOffice all honor fixed column widths identically
    only when tblW, jc, tblBorders, tblLayout=fixed, tblLook, and tblGrid are present
    in canonical schema order.
    """
    col_dxa = [int(round(w_cm * 566.929133858)) for w_cm in col_widths_cm]
    tbl = table._tbl
    tblPr = tbl.tblPr
    for child in list(tblPr):
        tblPr.remove(child)
    tblPr.append(parse_xml(f'<w:tblW {nsdecls("w")} w:w="{sum(col_dxa)}" w:type="dxa"/>'))
    tblPr.append(parse_xml(f'<w:jc {nsdecls("w")} w:val="center"/>'))
    if three_line:
        tblPr.append(
            parse_xml(
                f'<w:tblBorders {nsdecls("w")}>'
                f'<w:top w:val="single" w:sz="10" w:space="0" w:color="{HEX_NAVY}"/>'
                f'<w:bottom w:val="single" w:sz="10" w:space="0" w:color="{HEX_NAVY}"/>'
                f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="{HEX_BORDER}"/>'
                f'<w:left w:val="none"/><w:right w:val="none"/><w:insideV w:val="none"/>'
                f'</w:tblBorders>'
            )
        )
    tblPr.append(parse_xml(f'<w:tblLayout {nsdecls("w")} w:type="fixed"/>'))
    tblPr.append(
        parse_xml(
            f'<w:tblLook {nsdecls("w")} w:val="04A0" w:firstRow="1" w:lastRow="0" '
            f'w:firstColumn="1" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/>'
        )
    )
    old_grid = tbl.find(qn("w:tblGrid"))
    if old_grid is not None:
        tbl.remove(old_grid)
    new_grid = OxmlElement("w:tblGrid")
    for w_dxa in col_dxa:
        gc = OxmlElement("w:gridCol")
        gc.set(qn("w:w"), str(w_dxa))
        new_grid.append(gc)
    tblPr.addnext(new_grid)
    return col_dxa


def _disable_grid_snap(paragraph) -> None:
    pPr = paragraph._p.get_or_add_pPr()
    if pPr.find(qn("w:snapToGrid")) is None:
        pPr.append(parse_xml(f'<w:snapToGrid {nsdecls("w")} w:val="0"/>'))


def add_page_number_field(paragraph) -> None:
    r1 = paragraph.add_run("第 ")
    set_run_font(r1, size_pt=9.5, east_asia="宋体", color=RGB_MUTED)
    paragraph._p.append(parse_xml(r'<w:fldSimple %s w:instr="PAGE"/>' % nsdecls("w")))
    r2 = paragraph.add_run(" 页 / 共 ")
    set_run_font(r2, size_pt=9.5, east_asia="宋体", color=RGB_MUTED)
    paragraph._p.append(parse_xml(r'<w:fldSimple %s w:instr="NUMPAGES"/>' % nsdecls("w")))
    r3 = paragraph.add_run(" 页")
    set_run_font(r3, size_pt=9.5, east_asia="宋体", color=RGB_MUTED)


def add_body_p(doc: Document, segments: list[tuple[str, bool]], indent: bool = True, space_after: float = 1.6) -> None:
    p = doc.add_paragraph()
    _disable_grid_snap(p)
    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    pf = p.paragraph_format
    pf.space_before = Pt(0)
    pf.space_after = Pt(space_after)
    pf.line_spacing = Pt(15.7)
    if indent:
        pf.first_line_indent = Pt(24)
    for text, is_bold in segments:
        r = p.add_run(text.replace("`", ""))
        set_run_font(r, size_pt=12.0, east_asia="宋体", ascii_font="Times New Roman", bold=is_bold, color=RGB_TEXT)


def add_bullet_p(doc: Document, lead: str, body: str, space_after: float = 1.4) -> None:
    p = doc.add_paragraph()
    _disable_grid_snap(p)
    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    pf = p.paragraph_format
    pf.left_indent = Pt(16)
    pf.first_line_indent = Pt(-12)
    pf.space_before = Pt(0)
    pf.space_after = Pt(space_after)
    pf.line_spacing = Pt(15.7)
    r_dot = p.add_run("▪ ")
    set_run_font(r_dot, size_pt=10.5, east_asia="微软雅黑", color=RGB_BLUE, bold=True)
    r_lead = p.add_run(lead.replace("`", ""))
    set_run_font(r_lead, size_pt=12.0, east_asia="宋体", bold=True, color=RGB_NAVY)
    r_body = p.add_run(body.replace("`", ""))
    set_run_font(r_body, size_pt=12.0, east_asia="宋体", bold=False, color=RGB_TEXT)


def add_h1(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    _disable_grid_snap(p)
    pf = p.paragraph_format
    pf.space_before = Pt(5.0)
    pf.space_after = Pt(2.2)
    pf.keep_with_next = True
    pf.line_spacing = Pt(17.0)
    r = p.add_run(text)
    set_run_font(r, size_pt=14.0, east_asia="黑体", ascii_font="Arial", bold=True, color=RGB_NAVY)
    add_p_bottom_border(p, HEX_NAVY, sz="8")


def add_h2(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    _disable_grid_snap(p)
    pf = p.paragraph_format
    pf.space_before = Pt(3.2)
    pf.space_after = Pt(1.4)
    pf.keep_with_next = True
    pf.line_spacing = Pt(16.2)
    r = p.add_run(text)
    set_run_font(r, size_pt=12.5, east_asia="黑体", ascii_font="Arial", bold=True, color=RGB_BLUE)


def add_figure(doc: Document, img_path: Path, caption: str, width_cm: float = 16.0) -> None:
    p_img = doc.add_paragraph()
    _disable_grid_snap(p_img)
    p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_img.paragraph_format.space_before = Pt(2.0)
    p_img.paragraph_format.space_after = Pt(1.5)
    p_img.paragraph_format.keep_with_next = True
    p_img.add_run().add_picture(str(img_path), width=Cm(width_cm))

    p_cap = doc.add_paragraph()
    _disable_grid_snap(p_cap)
    p_cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_cap.paragraph_format.space_before = Pt(0)
    p_cap.paragraph_format.space_after = Pt(2.2)
    p_cap.paragraph_format.line_spacing = Pt(12.8)
    r = p_cap.add_run(caption)
    set_run_font(r, size_pt=9.5, east_asia="黑体", ascii_font="Times New Roman", color=RGB_MUTED)


def add_table(
    doc: Document, caption: str, headers: list[str], rows: list[list[str]],
    col_widths_cm: list[float], aligns: list[WD_ALIGN_PARAGRAPH] | None = None,
) -> None:
    p_cap = doc.add_paragraph()
    p_cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_cap.paragraph_format.space_before = Pt(3.0)
    p_cap.paragraph_format.space_after = Pt(2.0)
    p_cap.paragraph_format.keep_with_next = True
    r_cap = p_cap.add_run(caption)
    set_run_font(r_cap, size_pt=9.5, east_asia="黑体", ascii_font="Times New Roman", bold=True, color=RGB_NAVY)

    tbl = doc.add_table(rows=1 + len(rows), cols=len(headers))
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    col_dxa = _apply_table_pr(tbl, col_widths_cm, three_line=True)

    def _set_tc_w(cell, w_dxa: int) -> None:
        tcPr = cell._tc.get_or_add_tcPr()
        old_w = tcPr.find(qn("w:tcW"))
        if old_w is not None:
            tcPr.remove(old_w)
        tcPr.insert(0, parse_xml(f'<w:tcW {nsdecls("w")} w:w="{w_dxa}" w:type="dxa"/>'))

    hdr_row = tbl.rows[0]
    trPr = hdr_row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:tblHeader"))
    trPr.append(OxmlElement("w:cantSplit"))
    for j, h_text in enumerate(headers):
        cell = hdr_row.cells[j]
        _set_tc_w(cell, col_dxa[j])
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        set_cell_shading(cell, HEX_NAVY)
        set_cell_margins(cell, top=48, bottom=48, left=75, right=75)
        p = cell.paragraphs[0]
        p.alignment = aligns[j] if aligns else WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.line_spacing = Pt(13.0)
        p.paragraph_format.keep_with_next = True
        r = p.add_run(h_text)
        set_run_font(r, size_pt=9.5, east_asia="黑体", ascii_font="Arial", bold=True, color=RGBColor(0xFF, 0xFF, 0xFF))

    for i, row_data in enumerate(rows):
        row = tbl.rows[i + 1]
        row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
        bg = HEX_LIGHT_BG if i % 2 == 1 else "FFFFFF"
        for j, val in enumerate(row_data):
            cell = row.cells[j]
            _set_tc_w(cell, col_dxa[j])
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            if bg != "FFFFFF":
                set_cell_shading(cell, bg)
            set_cell_margins(cell, top=24, bottom=24, left=75, right=75)
            p = cell.paragraphs[0]
            p.alignment = aligns[j] if aligns else WD_ALIGN_PARAGRAPH.LEFT
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = Pt(12.5)
            if i < len(rows) - 1:
                p.paragraph_format.keep_with_next = True
            is_bold_col = j == 0 or val.startswith("高") or val.startswith("0 失败")
            r = p.add_run(val)
            set_run_font(r, size_pt=9.2, east_asia="宋体", ascii_font="Times New Roman", bold=is_bold_col, color=RGB_NAVY if j == 0 else RGB_TEXT)

    p_sp = doc.add_paragraph()
    p_sp.paragraph_format.space_before = Pt(0)
    p_sp.paragraph_format.space_after = Pt(2.0)


# ---------------------------------------------------------------------------
# Figure 5: Compact Single-Figure Small-Model Comparison (qwen3.5:2b vs qwen3:8b)
# ---------------------------------------------------------------------------
def build_fig5_qwen3_5_2b_comparison() -> Path:
    import json

    out_path = ASSETS_DIR / "fig5_qwen3_5_2b_comparison.png"
    ev = ROOT / "docs" / "course" / "evidence"
    ev2 = ev / "qwen3_5_2b"

    def _pf(s: str) -> tuple[int, int]:
        a, b = s.split("/")
        return int(a), int(b)

    def _pct(a: int, b: int) -> float:
        return (a / b * 100.0) if b else 0.0

    z8 = json.loads((ev / "zero_baseline_qwen3_8b.json").read_text(encoding="utf-8"))
    z2 = json.loads((ev2 / "zero_baseline_qwen3_5_2b.json").read_text(encoding="utf-8"))
    p8 = json.loads((ev / "prompt_baseline_qwen3_8b.json").read_text(encoding="utf-8"))
    p2 = json.loads((ev2 / "prompt_baseline_qwen3_5_2b.json").read_text(encoding="utf-8"))
    l8 = json.loads((ev / "prompt_baseline_linenum_qwen3_8b.json").read_text(encoding="utf-8"))["variants"]
    l2 = json.loads((ev2 / "prompt_baseline_linenum_qwen3_5_2b.json").read_text(encoding="utf-8"))["variants"]
    s8 = json.loads((ev / "doc_scale_scatter_qwen3_8b.json").read_text(encoding="utf-8"))["tiers"]
    s2 = json.loads((ev2 / "doc_scale_scatter_qwen3_5_2b.json").read_text(encoding="utf-8"))["tiers"]
    r8 = json.loads((ev2 / "rag_item5_qwen3_8b.json").read_text(encoding="utf-8"))["summary"]
    r2 = json.loads((ev2 / "rag_item5_qwen3_5_2b.json").read_text(encoding="utf-8"))["summary"]

    r8_ans = r8["smoke"]["answerable_passed"] + r8["holdout"]["answerable_passed"]
    r8_ans_n = r8["smoke"]["answerable_count"] + r8["holdout"]["answerable_count"]
    r8_ref = r8["smoke"]["refusal_passed"] + r8["holdout"]["refusal_passed"]
    r8_ref_n = r8["smoke"]["refusal_count"] + r8["holdout"]["refusal_count"]
    r2_ans = r2["smoke"]["answerable_passed"] + r2["holdout"]["answerable_passed"]
    r2_ans_n = r2["smoke"]["answerable_count"] + r2["holdout"]["answerable_count"]
    r2_ref = r2["smoke"]["refusal_passed"] + r2["holdout"]["refusal_passed"]
    r2_ref_n = r2["smoke"]["refusal_count"] + r2["holdout"]["refusal_count"]
    r8_lat = r8["holdout"]["terminal_median_seconds"]
    r2_lat = r2["holdout"]["terminal_median_seconds"]

    navy, teal, amber = "#1B365D", "#1F7A8C", "#D97706"
    fig = plt.figure(figsize=(11.2, 4.95), dpi=300, facecolor="white")
    gs = fig.add_gridspec(2, 2, height_ratios=[1.12, 1.08], width_ratios=[1.18, 1.0], hspace=0.40, wspace=0.18)
    ax_bar = fig.add_subplot(gs[0, 0])
    ax_sc = fig.add_subplot(gs[0, 1])
    ax_tbl = fig.add_subplot(gs[1, :])

    # Panel (a): Grouped bars across key paradigms
    cats = ["裸模型\n有据文本", "提示词4K\n全合规", "行号V2\n4K全合规", "行号V3\n8K全合规", "本系统RAG\n可答(36题)"]
    f8 = [
        _pf(z8["answerable_correct_text_only"]),
        _pf(p8["answerable_facts_and_file_and_quote"]),
        _pf(l8[1]["full_ok"]),
        _pf(l8[2]["full_ok"]),
        (r8_ans, r8_ans_n),
    ]
    f2 = [
        _pf(z2["answerable_correct_text_only"]),
        _pf(p2["answerable_facts_and_file_and_quote"]),
        _pf(l2[1]["full_ok"]),
        _pf(l2[2]["full_ok"]),
        (r2_ans, r2_ans_n),
    ]
    v8 = [_pct(*t) for t in f8]
    v2 = [_pct(*t) for t in f2]
    x = np.arange(len(cats))
    bw = 0.36
    b1 = ax_bar.bar(x - bw / 2, v8, bw, label="qwen3:8b (5.2 GB)", color=navy, edgecolor="#0F2342", lw=0.6)
    b2 = ax_bar.bar(x + bw / 2, v2, bw, label="qwen3.5:2b (2.7 GB)", color=amber, edgecolor="#B45309", lw=0.6)
    for rect, (num, den) in zip(b1, f8):
        h = rect.get_height()
        ax_bar.text(rect.get_x() + rect.get_width() / 2, h + 2.2, f"{num}/{den}", ha="center", va="bottom", fontsize=6.5, fontweight="bold", color=navy)
    for i, (rect, (num, den)) in enumerate(zip(b2, f2)):
        h = rect.get_height()
        lbl = f"{num}/{den}†" if i == 2 else f"{num}/{den}"
        ax_bar.text(rect.get_x() + rect.get_width() / 2, h + 2.2, lbl, ha="center", va="bottom", fontsize=6.5, fontweight="bold", color="#92400E")
    ax_bar.set_ylim(0, 126)
    ax_bar.set_yticks([0, 25, 50, 75, 100])
    ax_bar.set_yticklabels(["0%", "25%", "50%", "75%", "100%"], fontsize=7.6, color="#475569")
    ax_bar.set_xticks(x)
    ax_bar.set_xticklabels(cats, fontsize=7.2)
    ax_bar.set_title("(a) 核心范式与本系统 RAG 有据答对率对比", fontsize=8.8, fontweight="bold", color=navy, pad=6)
    ax_bar.grid(axis="y", linestyle="--", alpha=0.40, color="#CBD5E1")
    ax_bar.set_axisbelow(True)
    ax_bar.spines["top"].set_visible(False)
    ax_bar.spines["right"].set_visible(False)
    ax_bar.legend(frameon=False, fontsize=7.2, loc="upper left", ncol=2, columnspacing=0.9)

    # Panel (b): Document-scale full compliance curves (T1..T5)
    xs8 = [t["mean_tok"] / 1000.0 for t in s8]
    ys8 = [t["full_mean_pct"] for t in s8]
    xs2 = [t["mean_tok"] / 1000.0 for t in s2]
    ys2 = [t["full_mean_pct"] for t in s2]
    ax_sc.plot(xs8, ys8, color=navy, lw=2.0, marker="o", markersize=5.0, label="qwen3:8b (12K 零截断)")
    ax_sc.plot(xs2, ys2, color=amber, lw=2.0, linestyle="--", marker="s", markersize=4.8, label="qwen3.5:2b (16K 零截断)")
    ax_sc.axhline(100.0, color=teal, linestyle="--", lw=1.05, alpha=0.75)
    ax_sc.text(10.35, 101.8, "RAG (8B): 100%", ha="right", va="bottom", fontsize=6.5, fontweight="bold", color=teal)
    ax_sc.axhline(84.0, color=amber, linestyle=":", lw=1.05, alpha=0.80)
    ax_sc.text(10.35, 85.4, "RAG (2B): 84%", ha="right", va="bottom", fontsize=6.4, fontweight="bold", color="#B45309")
    halo = dict(facecolor="white", edgecolor="none", pad=0.4, alpha=0.85)
    for i, (xk, yk, y_o) in enumerate(zip(xs8, ys8, ys2)):
        dy, va = (3.0, "bottom") if yk >= y_o else (-3.6, "top")
        if i == 0:
            dy, va = -3.8, "top"
        ax_sc.text(xk, yk + dy, f"{yk:.1f}%", ha="center", va=va, fontsize=6.3, fontweight="bold", color=navy, bbox=halo)
    for i, (xk, yk, y_o) in enumerate(zip(xs2, ys2, ys8)):
        dy, va = (3.0, "bottom") if yk >= y_o else (-3.6, "top")
        if i == 0:
            dy, va = 3.2, "bottom"
        ax_sc.text(xk, yk + dy, f"{yk:.1f}%", ha="center", va=va, fontsize=6.3, fontweight="bold", color="#92400E", bbox=halo)
    ax_sc.set_xlim(0.4, 10.6)
    ax_sc.set_ylim(18, 114)
    ax_sc.set_yticks([20, 40, 60, 80, 100])
    ax_sc.set_yticklabels(["20%", "40%", "60%", "80%", "100%"], fontsize=7.6, color="#475569")
    ax_sc.tick_params(axis="x", labelsize=7.5, colors="#475569")
    ax_sc.set_xlabel("文档体量（千 tokens，每档 3 次 × 25 题）", fontsize=7.4, color="#374151", labelpad=2)
    ax_sc.set_title("(b) 文档体量与四项全合规率走势（零截断）", fontsize=8.8, fontweight="bold", color=navy, pad=6)
    ax_sc.grid(axis="y", linestyle="--", alpha=0.40, color="#CBD5E1")
    ax_sc.set_axisbelow(True)
    ax_sc.spines["top"].set_visible(False)
    ax_sc.spines["right"].set_visible(False)
    ax_sc.legend(frameon=True, facecolor="white", edgecolor="#CBD5E1", fontsize=6.7, loc="lower left")

    # Panel (c): Complete 7-row comparison table matching the report's Navy three-line aesthetic
    ax_tbl.axis("off")
    col_labels = ["评测套件（同题集复测）", "qwen3:8b (5.2 GB)", "qwen3.5:2b (2.7 GB)", "差异 (2B − 8B)"]
    tbl_rows = [
        ["裸模型无库（有据文本 / 拒答）", f"{z8['answerable_correct_text_only']} / {z8['refusal_correct']}", f"{z2['answerable_correct_text_only']} / {z2['refusal_correct']}", "+8.0 pp / +36.4 pp"],
        ["全文提示词 4K（事实 / 全合规 / 拒答线索）", f"{p8['answerable_facts_ok']} / {p8['answerable_facts_and_file_and_quote']} / {p8['refusal_cue_hits']}", f"{p2['answerable_facts_ok']} / {p2['answerable_facts_and_file_and_quote']} / {p2['refusal_cue_hits']}", "+4.0 / −4.0 / +9.1 pp"],
        ["行号 V1 · 原始 8K（精确行号 / 全合规）", f"{l8[0]['exact_line_hit']} / {l8[0]['full_ok']}", f"{l2[0]['exact_line_hit']} / {l2[0]['full_ok']}", "0.0 pp（全合规）"],
        ["行号 V2 · 预编号 4K（精确行号 / 全合规）", f"{l8[1]['exact_line_hit']} / {l8[1]['full_ok']}", f"{l2[1]['exact_line_hit']} / {l2[1]['full_ok']}†", "−36.0 pp（全合规）"],
        ["行号 V3 · 预编号 8K（精确行号 / 全合规）", f"{l8[2]['exact_line_hit']} / {l8[2]['full_ok']}", f"{l2[2]['exact_line_hit']} / {l2[2]['full_ok']}", "−36.0 pp（全合规）"],
        ["文档体量散点 T1→T5 全合规（375 题/模型）", f"{s8[0]['full_mean_pct']:.1f}% → {s8[-1]['full_mean_pct']:.1f}%（单调退化）", f"{s2[0]['full_mean_pct']:.1f}% → {s2[-1]['full_mean_pct']:.1f}%（37%–63%波动）", "T1 −53.4 / T5 +6.6 pp"],
        ["本系统 RAG 同代码库（可答 / 拒答* / 错引 / 中位耗时）", f"{r8_ans}/{r8_ans_n} / {r8_ref}/{r8_ref_n} / 0 / {r8_lat:.2f}s", f"{r2_ans}/{r2_ans_n} / {r2_ref}/{r2_ref_n} / 0 / {r2_lat:.2f}s", f"可答 −16.0 pp / 快 {r8_lat - r2_lat:.2f}s"],
    ]
    tbl = ax_tbl.table(
        cellText=tbl_rows,
        colLabels=col_labels,
        colWidths=[0.355, 0.225, 0.235, 0.185],
        loc="upper center",
        bbox=[0.0, 0.08, 1.0, 0.90],
        cellLoc="center",
    )
    tbl.auto_set_font_size(False)
    for (r, c), cell in tbl.get_celld().items():
        cell.set_edgecolor("#CBD5E1")
        cell.set_linewidth(0.55)
        if r == 0:
            cell.set_facecolor(navy)
            cell.set_text_props(color="white", weight="bold", fontsize=7.6)
            cell.set_height(0.145)
        else:
            bg = "#FEF3C7" if r == 7 else ("#F4F7FB" if r % 2 == 0 else "white")
            cell.set_facecolor(bg)
            cell.set_height(0.122)
            txt = tbl_rows[r - 1][c]
            fg = navy if c == 0 else ("#92400E" if r == 7 and c == 2 else ("#0F766E" if c == 3 and "快" in txt else "#1F2937"))
            wt = "bold" if (c == 0 or r == 7) else "normal"
            cell.set_text_props(color=fg, weight=wt, fontsize=7.05)
            if c == 0:
                cell._loc = "left"
        cell.PAD = 0.045

    ax_tbl.text(
        0.5, 0.025,
        "(c) 全量量化对照汇总（注：*新版 calculation.py 已精确解出 U10「54升」，余 10 道真正不可答题两模型均 10/10 拒答；†Qwen 3.5 分词器将预编号乐理编为 6,112 tokens，V2 共 5 道乐理题触发 4K 超长拒收）",
        ha="center", va="top", fontsize=6.4, color="#5A6778", transform=ax_tbl.transAxes,
    )

    fig.subplots_adjust(left=0.055, right=0.985, top=0.93, bottom=0.045)
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor="white", pad_inches=0.08)
    plt.close(fig)
    return out_path


def build_report(fig1: Path, fig2: Path, fig3: Path, fig4: Path, fig5: Path | None = None, out_path: Path | None = None) -> Path:
    doc = Document()

    for sec in doc.sections:
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.top_margin = Cm(1.40)
        sec.bottom_margin = Cm(1.40)
        sec.left_margin = Cm(1.90)
        sec.right_margin = Cm(1.90)
        sec.header_distance = Cm(0.80)
        sec.footer_distance = Cm(0.80)
        # Remove 18pt w:docGrid so Chinese WPS GUI does not snap 15.7pt lines to 18pt grid.
        doc_grid = sec._sectPr.find(qn("w:docGrid"))
        if doc_grid is not None:
            sec._sectPr.remove(doc_grid)

        hdr = sec.header.paragraphs[0]
        _disable_grid_snap(hdr)
        hdr.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        r_hdr = hdr.add_run("开源社区实践作业 · 任务三：基于知识库的可嵌入问答小助手")
        set_run_font(r_hdr, size_pt=9.0, east_asia="宋体", color=RGB_MUTED)

        ftr = sec.footer.paragraphs[0]
        _disable_grid_snap(ftr)
        ftr.alignment = WD_ALIGN_PARAGRAPH.CENTER
        add_page_number_field(ftr)

    normal_style = doc.styles["Normal"]
    normal_style.font.size = Pt(12.0)
    normal_style.font.name = "Times New Roman"
    normal_style._element.get_or_add_pPr().append(parse_xml(f'<w:snapToGrid {nsdecls("w")} w:val="0"/>'))
    normal_style._element.get_or_add_rPr().append(
        parse_xml(f'<w:rFonts {nsdecls("w")} w:eastAsia="宋体" w:ascii="Times New Roman" w:hAnsi="Times New Roman"/>')
    )

    # Title Banner
    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_before = Pt(0)
    p_title.paragraph_format.space_after = Pt(3.5)
    r_t = p_title.add_run("面向开源知识库的可嵌入有据问答小助手设计与实践")
    set_run_font(r_t, size_pt=16.5, east_asia="黑体", ascii_font="Arial", bold=True, color=RGB_NAVY)

    p_sub = doc.add_paragraph()
    p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_sub.paragraph_format.space_before = Pt(0)
    p_sub.paragraph_format.space_after = Pt(5.5)
    r_s = p_sub.add_run("《开源社区实践作业》任务三技术报告  |  作者：范亦胥 / 陈嘉民 / 姜炳丞  |  github.com/fanmm01/grounded-kb-qa")
    set_run_font(r_s, size_pt=9.2, east_asia="宋体", ascii_font="Times New Roman", color=RGB_MUTED)
    add_p_bottom_border(p_sub, HEX_BLUE, sz="10")

    # Abstract (natural, crisp, readable Chinese)
    abs_tbl = doc.add_table(rows=1, cols=1)
    abs_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    abs_tbl.autofit = False
    abs_dxa = _apply_table_pr(abs_tbl, [16.7], three_line=False)
    c = abs_tbl.rows[0].cells[0]
    c_tcPr = c._tc.get_or_add_tcPr()
    old_cw = c_tcPr.find(qn("w:tcW"))
    if old_cw is not None:
        c_tcPr.remove(old_cw)
    c_tcPr.insert(0, parse_xml(f'<w:tcW {nsdecls("w")} w:w="{abs_dxa[0]}" w:type="dxa"/>'))
    set_cell_shading(c, HEX_LIGHT_BG)
    set_cell_margins(c, top=62, bottom=62, left=115, right=115)
    c._tc.get_or_add_tcPr().append(
        parse_xml(
            f'<w:tcBorders {nsdecls("w")}>'
            f'<w:left w:val="single" w:sz="18" w:space="0" w:color="{HEX_NAVY}"/>'
            f'<w:top w:val="none"/><w:right w:val="none"/><w:bottom w:val="none"/>'
            f'</w:tcBorders>'
        )
    )
    p_abs = c.paragraphs[0]
    _disable_grid_snap(p_abs)
    p_abs.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    p_abs.paragraph_format.space_before = Pt(0)
    p_abs.paragraph_format.space_after = Pt(0)
    p_abs.paragraph_format.line_spacing = Pt(15.8)
    r_ab1 = p_abs.add_run("摘要：")
    set_run_font(r_ab1, size_pt=12.0, east_asia="黑体", bold=True, color=RGB_NAVY)
    r_ab2 = p_abs.add_run(
        "很多开源项目与研发团队积累了大量格式不一的文档，用户逐篇翻找效率很低；如果直接让大模型来答，遇到私有文档又容易凭空编造、无法核实出处。围绕课程任务三，本文从零设计并实现了一套可嵌入任意网站的知识库问答小助手（grounded-kb-qa，原名 MUtils_web&AI），并将其成功集成到开源平台 Agent Insight 0.9.0 中。项目先后经历了第一代逐字摘录方案、第二代有据整理初版与最终优化版本三轮演进，重点解决了本地小模型容易误拒或过度保守、Markdown 标题与代码块切开后漏召、多轮追问丢失指代、多步数值与跨表计算易出错以及用户反馈难以落回知识库等问题。实测表明，最终版本在 29 道检索测试题中全部命中前三（乐理题 MRR@3 从 0.426 提升至 0.944）；在 36 道端到端问答测试中，本地 qwen3:8b 与云端 deepseek-v4.1-flash 均做到 25 道可答题全对、11 道库外或冲突题全部规范拒答、52 处正式引用 100% 精确定位到原文。全栈自动化回归通过 1,578 项 Python 测试与 541 项前端测试，无一失败。"
    )
    set_run_font(r_ab2, size_pt=12.0, east_asia="宋体", color=RGB_TEXT)

    # -----------------------------------------------------------------------
    # Section 1: Background & Problem Statement
    # -----------------------------------------------------------------------
    add_h1(doc, "1. 研究背景与要解决的核心问题")
    add_body_p(
        doc,
        [
            ("在实际的开源社区和团队协作中，产品手册、常见问题和内部规范分散在 Markdown、Word、Excel、PDF 等多种文件里，人工翻找效率很低；而直接依赖通用大模型或简单提示词也难以可靠落地。我们对本地 qwen3:8b 的基线实测表明：", False),
            ("无知识库裸模型", True),
            ("仅靠常识答对 1/25 道事实题，11 道库外题中有 7 道明显编造（如编造虚构观景台海拔 1,200 米）；", False),
            ("附完整文档并预标行号", True),
            ("虽可在短文档上改善回答，但 token 暴涨约 52%，且在固定 12,288 无截断窗口下，随着塞入文档体量从 1.2K 增至 9.8K tokens，精准行号命中率仍单调跌至 62.7%、四项全合规率跌至 54.7%（详见第 5.1 节），更无法适配 Word/Excel/PDF、不可变版本与 289 万字真实文档库。", False),
        ],
    )
    add_body_p(
        doc,
        [
            ("因此，要从零做出一套能放心交给真实用户使用的知识库问答插件，需要踏实解决四个具体问题：", False),
        ],
        space_after=2.0,
    )
    add_bullet_p(
        doc,
        "多格式解析与原文定位：",
        "导入不同格式的文档时，必须保留真实的行号、页码、段落和 Excel 单元格位置；文档修改后再同步，历史回答里的引用也不能跟着跑偏。",
    )
    add_bullet_p(
        doc,
        "本地小模型的防幻觉与可用性平衡：",
        "在注重隐私的本地 8B 小模型上，约束太松容易胡编，约束太死又动不动拒答或只给原文不给结论，必须在“有据可依”和“真正答出所问”之间找到可靠平衡。",
    )
    add_bullet_p(
        doc,
        "语义检索召回与多轮连贯追问：",
        "当用户换一种说法提问，或者答案写在标题紧邻的代码块里时，检索不能漏掉关键段落；用户连续追问“它的默认端口是多少”时，系统要能结合上下文准确理解。",
    )
    add_bullet_p(
        doc,
        "跨站点嵌入与持续改进闭环：",
        "问答助手应当是任意网站都能轻松挂载的悬浮插件，能顺利集成到 Agent Insight 这类真实开源项目中；遇到答不好或答不出的问题，还能自动留痕并指导管理员补全知识库。",
    )

    # -----------------------------------------------------------------------
    # Section 2: System Architecture & From-Scratch KB Design
    # -----------------------------------------------------------------------
    add_h1(doc, "2. 系统架构与知识库工程设计")
    add_body_p(
        doc,
        [
            ("项目自 2026 年 11 月 5 日从零启动，按清晰里程碑稳步推进：11 月 5 日至 6 日完成接口契约、知识库与不可变快照建设；11 月 7 日至 9 日接入推理平台并落地第一代逐字摘录问答；11 月 11 日完成第二代有据整理方案改造；11 月 20 日至 21 日经第一轮完整端到端实测后定向攻克检索、校验、多轮与反馈闭环；12 月 7 日降低配置与启动门槛，12 月 17 日至 21 日完成 Agent Insight 0.9.0 真实宿主集成与验收，12 月 24 日进一步将服务端确定性计算扩展至多步百分比、量纲换算与跨表汇总。架构上采用", False),
            ("契约优先的四层单向依赖设计", True),
            ("（如图 1）：最底层的 Contracts 不依赖任何 Web 框架或数据库，统一定义共享数据格式、错误码和流式事件，并通过脚本自动导出 OpenAPI 和事件 Schema 做一致性检查；中间的 KBManagement 和 Q&A_Assistant 只负责纯业务逻辑；ServiceAPI 作为唯一装配入口，把 SQLite 存储、BM25 与向量索引以及本地 Ollama、llama.cpp 或云端 OpenAI 兼容网关统一接入，对外支撑 WebUI 管理端、命令行 CLI、SDK 和网页插件 WebWidget。", False),
        ],
    )

    add_figure(doc, fig1, "图 1  grounded-kb-qa 四层单向依赖架构与流式问答事件顺序", width_cm=13.8)

    add_body_p(
        doc,
        [
            ("在", False),
            ("知识库建库与维护", True),
            ("方面，系统同时提供命令行和网页两种建库入口，支持导入本地目录或网页上传目录中的全部或部分文件，也支持抓取网页 URL 和直接录入问答对（FAQ）。解析层统一支持 MD、含 UTF-16 的 TXT、DOCX、旧版 DOC（借助 LibreOffice 转换）、XLSX、旧版 XLS、文本 PDF 以及扫描版 PDF（借助 Tesseract OCR 识别）。切块时保留了每一块的真实原文位置，比如 Markdown 行号、Word 段落号、带表头的 Excel 单元格范围（如 Fixture!A1:B1）和 PDF 页码（顺带一提，这套多格式解析与定位模块后来也单独整理成了轻量工具库 docloc 以便复用）。所有导入任务交由后台 worker 异步完成，按文件内容哈希做增量同步——没改动的文件直接复用原来的版本，不必重复切块和建索引；每次发布都会生成不可变快照并支持一键回滚，历史引用永远指向当时的原文版本，不会因后续改文档而错位。", False),
        ],
    )

    # -----------------------------------------------------------------------
    # Section 3: Core Technical Innovations
    # -----------------------------------------------------------------------
    add_h1(doc, "3. 核心技术创新与迭代演进")

    add_h2(doc, "3.1 从“逐字摘录”到“五阶段有据问答”的演进")
    add_body_p(
        doc,
        [
            ("如何让本地 8B 小模型既不胡说八道、又能真正回答用户问题，是我们迭代最深的一环。在 11 月 8 日用 19,467 条真实语料测试", False),
            ("第一代方案（逐字摘录）", True),
            ("时，系统把“有据可依”直接做成连续子串匹配，要求模型一字不差地照抄原文、禁止改写和概括；结果 8B 小模型只要换个语序或改个标点就会被判不合格，4 道可答题一道也没通过。随后我们在 11 月 11 日改出了", False),
            ("第二代初版（有据整理初版）", True),
            ("，改为先扩大召回、让模型用短编号选出相关候选，再允许适度整理并附带一次纠错，实在通不过就降级为只展示原文。这个版本成功压住了胡编乱造，但在 11 月 20 日的第一轮完整端到端实测中显得过于保守：6 道有据可答的乐理题里有 5 道只列出了原文，没有给出直接回答。", False),
        ],
    )
    add_body_p(
        doc,
        [
            ("针对这一问题，我们在 11 月 20 日至 21 日打磨出了", False),
            ("最终版本", True),
            ("的五阶段有据问答流程：", False),
            ("候选选择 → 有据整理 → 覆盖度与支持度双校验 → 失败项单次纠错 → 终态裁决", True),
            ("。具体改进包括四点：（1）", False),
            ("先发引用再发正文", True),
            ("：每个要点都要绑定固定原文里的精确短引文，流式通道严格先发引用就绪事件，再把通过校验的正文逐条推给前端，未过审的草稿绝不外泄；遇到一句原文就能直接作答的短事实，也允许安全摘录直答。（2）", False),
            ("诚实拒答且不附无关原文", True),
            ("：清晰区分完整回答、部分回答和拒答；一旦知识库未覆盖、资料互相矛盾或超出计算能力，直接明确告知无法回答，同时清空正文和无关候选，避免误导用户。（3）", False),
            ("服务端确定性计算引擎", True),
            ("：遇到数值推理时不依赖小模型心算，而由纯标准库 Decimal 引擎在确认原文操作数后直接计算并返回算式与引文（零额外模型调用）。该引擎从早期的单步整数加减（如 60 + 12 = 72，首条正文仅 1.63–1.84 秒）在 12 月 24 日进一步扩展为支持多步四则与百分比变化链（如精确算出 80 × (1 + 35%) ÷ 2 = 54 升）、物理量纲单位换算（隔离工作日等不可等价单位）以及单表/跨表 Markdown 数值汇总（求和/均值/最值/差值/计数，自动跨切片行去重并拦截同行数值冲突）。（4）", False),
            ("网关故障分级重试", True),
            ("：遇到网络超时、限流（HTTP 429）、服务端 5xx 或网关偶发的上游故障响应时，按 250 ms、750 ms 间隔最多重试两次，并保护流中断前已通过核验的内容。", False),
        ],
    )

    add_h2(doc, "3.2 融合章节标题的混合检索与同节邻块补充")
    add_body_p(
        doc,
        [
            ("在 11 月 20 日对第二代初版的端到端实测中，我们还发现一个很典型的漏召现象：6 道乐理题虽然都找对了文件，但真正包含答案的段落排进前三的只有 2 道。排查发现，很多 Markdown 标题下面紧跟着代码块或短列表（比如《和弦进行词典》里“四和弦循环”标题下紧跟罗马数字代码块），切开之后代码块本身不含标题词，很容易掉出前列。为此，我们在 11 月 21 日交付的最终版本中把", False),
            ("“用来检索的文本”和“用来溯源的原文”分开处理", True),
            ("：建立 BM25 和 bge-m3 向量索引时，自动把段落所属的 Markdown 标题拼进检索文本，让紧随标题的正文也能被标题词命中；但保存下来的原文、内容哈希和行号坐标一丝不改，确保引用依然精确。检索阶段采用 BM25 与向量余弦相似度的倒数排名融合（RRF），拿到前 3 条 Markdown 命中后，还会自动向同一章节前后各补充最多 2 个相邻块（严格校验版本与章节边界），把紧邻的代码块和上下文完整带回。", False),
        ],
    )

    add_h2(doc, "3.3 安全多轮追问改写与反馈补库闭环")
    add_body_p(
        doc,
        [
            ("多轮对话中，系统会读取同一会话里最近 8 轮已结束的记录，先按当前权限、活动快照版本和推理配置过滤，避免跨库或旧版本串话；再由改写模块结合前序原问题和已验证事实，把“比它高一个八度”这类追问补全成完整独立的问题去检索和计算，界面上则继续保留用户原问。如果用户一上来就问指代不明的问题，系统会主动反问请用户补充对象，而不是胡乱猜测。在持续优化方面，只要用户点踩、系统拒答，或者出现只给原文、漏答子问题的情况，后端都会在记录回答结果的同时自动将其写入待处理问题清单（同一回答不会重复登记）。管理员在管理端补充资料并发布新快照后，必须用原题在新快照上复测；服务端会严格核对复测是否答出了原问、引用是否命中新发布的文档修订，未经复测或关联了旧文档会直接返回 HTTP 422 拒绝关单，让用户反馈真正推动知识库变好。", False),
        ],
    )

    # -----------------------------------------------------------------------
    # Section 4: Agent Insight 0.9.0 Real Host Integration
    # -----------------------------------------------------------------------
    add_h1(doc, "4. 开源社区实践：Agent Insight 0.9.0 真实宿主集成")
    add_body_p(
        doc,
        [
            ("为了检验问答插件在真实开源项目中的落地效果，我们在 2026 年 12 月 17 日至 21 日将其实际集成到了 openJiuwen 的开源平台 ", False),
            ("Agent Insight 0.9.0", True),
            ("（Next.js + SQLite，固定提交 9c7d5cb0）中。整个集成过程强调", False),
            ("不改宿主业务与数据库、同源轻量加载、端口隔离和一键可复现", True),
            ("：一方面，前端插件 WebWidget 不依赖宿主框架，只通过一份很小的补丁文件（widget.patch）在登录后随工作区页面同源加载，宿主原有的数据库和页面逻辑不受任何影响；另一方面，本地模型、问答 API、后台 worker 与宿主分别运行在独立回环端口（28580–28583），服务端仅对白名单来源放行跨域且不带凭据，宿主只传公开配置，知识库访问权限由问答服务独自把控。同时我们编写了 demo.py、prepare.py 和 Playwright 自动化脚本 verify.mjs，一条命令就能拉起全部服务、导入官方 FAQ 文档并完成真实浏览器验收。", False),
        ],
    )

    add_figure(doc, fig2, "图 2  问答小助手在 Agent Insight 0.9.0 真实工作区中的首轮问答、行内原文高亮预览与多轮追问实拍", width_cm=14.5)

    add_body_p(
        doc,
        [
            ("真实浏览器实测结果如图 2 所示：登录 Agent Insight 进入“链路追踪”页后，右下角悬浮球正常显示；首次询问部署前置要求，插件准确答出 Node.js >= 20.0.0 且 3000 端口未被占用，并给出可点击的 qa.md 第 46 行引用链接，点击“预览上下文”可立即弹出带真实行号与黄色高亮条的 L46 原文及相邻段落（图 2(b)），点击行号则直达固定修订全文阅读器；接着在同一会话里连续追问默认端口（“它的默认端口是多少？”）及一键安装命令（“那安装命令呢？”），系统均准确承接上下文、答出默认 3000 端口及 npx agent-insight install 并精准定位到 qa.md 第 50 行（图 2(c)，两轮回执均随仓留存）；随后在左侧菜单切换至“评测数据集”页，页面依然保持唯一插件实例且三轮对话历史完好无损；面对库外问题“月球基地明天的午餐配额是多少？”则规范拒答、引用数为 0 且不附带无关原文，点踩与拒答均自动进入问题清单。", False),
        ],
    )

    # -----------------------------------------------------------------------
    # Section 5: Experiments & Evaluation
    # -----------------------------------------------------------------------
    add_h1(doc, "5. 实验设计与定量验收结果")
    add_body_p(
        doc,
        [
            ("所有实验均在 Windows 11（Python 3.12、Node.js 24.15.0、Edge 无头浏览器）上使用独立临时数据库和固定快照完成，统一设置分块 120/20 token、bge-m3 1024 维向量和 4096 token 上下文，测试材料覆盖 3 份乐理 Markdown、5 份合成保留 Markdown 以及 Agent Insight 官方 FAQ。实验清晰对比了四个阶段：", False),
            ("无知识库裸模型 → 附文档简单提示词规定（同 4096 窗口，并附 8192 不截断对照） → 第二代初版（2026 年 11 月 20 日实测） → 最终版本（2026 年 11 月 21 日双模型复测与 12 月 21 日真宿主验收）", True),
            ("。", False),
        ],
    )

    add_figure(doc, fig3, "图 3  定量实验结果：(a) 检索方式对比；(b) 从基线对照到最终版本的问答效果对比", width_cm=14.5)

    add_body_p(
        doc,
        [
            ("检索对比结果如图 3(a) 所示：启用融合章节标题的索引后，四种检索方式的表现均有大幅提升。其中 ", False),
            ("BM25 与向量 RRF 融合", True),
            ("效果最好：在 9 道乐理题（含 6 道换了说法的语义异写题）上，证据段落进入前三的数量从 5 道提升到 ", False),
            ("9 道全中", True),
            ("，MRR@3 从 0.426 提高到 ", False),
            ("0.944", True),
            ("（6 道语义异写题全部排在第一位）；在 20 道合成题上也达到 20/20（MRR@3 = 0.975），合计 29 题实现 ", False),
            ("29/29 全命中", True),
            ("。实验中还发现，在融合后叠加简单的本地词面重排，反而会把乐理题 MRR@3 拉低到 0.593（因为它压低了语义异写段落），因此系统默认采用纯 RRF 融合。流式交互方面，25 道可答题全部先发引用再推正文，首条正文耗时中位数 8.69 秒。", False),
        ],
    )
    add_body_p(
        doc,
        [
            ("端到端问答对比结果如图 3(b) 所示：无知识库的裸本地 8B 模型仅靠常识答对 ", False),
            ("1/25", True),
            ("、库外规范拒答 ", False),
            ("4/11", True),
            ("（7/11 发生编造越界，因未给文档不考引用）；附完整文档的简单提示词基线在同 4096 窗口下虽全拒答（11/11），但因乐理文档超窗截断且小语料仍漏标出处，有据可核验答对率仅 ", False),
            ("18/25", True),
            ("（扩窗至 8192 不截断也仅 22/25）。若在提示词中再加入行号定位要求，公平起见预先为每行加注 L 行号（避免模型不数行直接猜行导致 0/25），token 暴涨 52% 使同 4096 窗精确行号仅 ", False),
            ("18/25", True),
            ("（全合规 17/25）；放宽至 8192 不截断虽达 23/25，仍在代码块（L22 误报 21）与表格（L20 误报 19）漂移 1 行且有 4 题漏引文（全合规仅 19/25）。第二代整理初版虽将行映射提升至 62/70，但 5/6 乐理题只列原文未直答（本地 0/6，云端 1/6）；最终版本下本地与云端双模型在 36 题中均实现 ", False),
            ("25/25 有据答对、11/11 规范拒答、52 处正式引用 100% 精确定位零错引、0 次失败", True),
            ("。多轮追问跑通 60 → 12 → 72，24 道保留题达 ", False),
            ("20/20 全对、4/4 澄清拒答全准、0/23 错引", True),
            ("。", False),
        ],
    )

    add_h2(doc, "5.1 固定大窗口无截断条件下的文档体量退化实验（375 次实测）")
    add_body_p(
        doc,
        [
            ("针对“换用大窗口模型直接塞入全文能否替代检索知识库”的质疑，我们将本地 qwen3:8b 上下文窗口固定为 ", False),
            ("12,288 tokens（全档 0% 截断，最大输入 9,881 tokens）", True),
            ("，预标 L 行号并在保证目标答案文档完整位于中段的前提下，逐步拼入真实乐理背景文档，使 25 道事实题平均输入从 1,181 tokens 递增至 9,818 tokens（5 档 × 3 次独立测试，temperature = 0.3，共 375 次推理，完整回执见 doc_scale_scatter_qwen3_8b.json）。如图 4 所示，尽管模型事实召回维持在 96%–100%，随着文档体量仅增至 9.8K tokens，注意力稀释导致", False),
            ("精准行号命中均值单调下跌 30.6 个百分点（93.3% → 90.7% → 89.3% → 77.3% → 62.7%）", True),
            ("，", False),
            ("四项全合规均值大幅下跌 36.0 个百分点（90.7% → 77.3% → 81.3% → 70.7% → 54.7%）", True),
            ("，实证单纯扩窗无法替代混合检索与服务端坐标核验。八大课程验收维度见表 1，自动化回归见表 2。", False),
        ],
    )

    add_figure(doc, fig4, "图 4  固定 12,288 窗口无截断条件下，提示词文档体量与 25 题准确率关系（每档 3 次实测散点及均值）", width_cm=13.8)

    add_table(
        doc,
        "表 1  课程任务三八大验收维度定量实测与达标汇总",
        ["课程验收维度", "核心实测结果与依据", "达标情况"],
        [
            ["1. 建库与多格式", "CLI 局部/全量导入与网页五格式同批/部分上传均通过；MD、UTF-16 TXT、DOCX、DOC、XLSX、XLS、文本与扫描 PDF 全部定位命中", "高（通过）"],
            ["2. 知识库管理", "文档与问答对增删改查、删除后退出当前检索快照、写入失败事务回滚及管理端版本对比/回滚浏览器测试全部通过", "高（通过）"],
            ["3. 增量同步与问答对", "仅修改 1 份文档后触发同步，准确识别 1 处修改且未改文件沿用原版本；问答对支持直接录入并随快照发布", "高（通过）"],
            ["4. 插件集成与多轮 ★", "脚本与 API 两种挂载均通过；三轮追问跑通 60→12→72；保留题可答追问 20/20、澄清/拒答 4/4、错引 0/23", "高（通过）"],
            ["5. 准确性与溯源 ★", "相较裸模型(1/25、7/11 乱编)、简单提示词(4096 有据与预标行号均 18/25，扩窗预标全合规 19/25)与整理初版(5/6 仅列原文)，终版双模型均达 25/25 有据答对、11/11 拒答、52/52 精确定位", "高（通过）"],
            ["6. 检索质量与流式", "29 题融合检索 Top-3 达 29/29（乐理 MRR@3 0.426→0.944）；25/25 先发引用再流式推正文（中位 8.69 秒）", "高（通过）"],
            ["7. 反馈与持续优化", "真实 Edge 走通点赞、点踩、U07 拒答自动建单→补录发布→同题复测答出 628 米并定位新修订→验证关单闭环", "高（通过）"],
            ["8. Agent Insight 集成", "Next.js 0.9.0 真实宿主登录后加载，完成 FAQ 首问、追问、库外拒答、点踩建单与跨页切换对话保留", "高（通过）"],
        ],
        col_widths_cm=[3.5, 11.1, 2.1],
        aligns=[WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.CENTER],
    )

    add_table(
        doc,
        "表 2  多层次工程自动化回归与质量门禁验证汇总",
        ["验证层级", "测试范围", "通过规模", "验证结论"],
        [
            ["后端单元与集成回归", "Python 全量 pytest（知识库原子性、快照、多轮改写、复杂计算引擎与反馈闭环）", "1,578 通过 / 9 跳过*", "0 失败"],
            ["静态规范与接口契约", "ruff 静态检查、OpenAPI 与事件 Schema 一致性校验、依赖边界检查", "全量规则与契约", "全部通过"],
            ["前端组件与 SDK 契约", "WebUI/WebWidget Vitest 组件测试、@qa/client TS SDK 契约校验与构建", "541/541 + 5/5", "全部通过"],
            ["真实浏览器端到端测试", "无头 Edge：管理端(4/4)、双 HTTPS 站点(6/6)、Agent Insight 真宿主验收", "全链路端到端", "全部通过"],
        ],
        col_widths_cm=[3.9, 7.6, 3.2, 2.0],
        aligns=[WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.CENTER, WD_ALIGN_PARAGRAPH.CENTER],
    )
    p_note = doc.add_paragraph()
    p_note.paragraph_format.space_before = Pt(0)
    p_note.paragraph_format.space_after = Pt(3.0)
    p_note.paragraph_format.line_spacing = Pt(13.5)
    r_n = p_note.add_run("* 注：9 项跳过为 Windows 文件符号链接权限用例（4 项）及需显式开启本地实机环境的适配器用例（5 项）。")
    set_run_font(r_n, size_pt=9.0, east_asia="宋体", color=RGB_MUTED)

    # -----------------------------------------------------------------------
    # Section 5.2: Optional Small-Model Comparison (Single Figure + Short Note)
    # -----------------------------------------------------------------------
    if fig5 is not None and fig5.exists():
        # Avoid hard pageBreakBefore (which can create page 7 if any renderer shifts
        # 1 line onto page 6); instead bind heading + short note + Figure 5 with
        # keep_with_next so they flow cleanly together onto the top of page 6.
        add_h2(doc, "5.2 端侧超小模型（qwen3.5:2b）对比测试")
        add_body_p(
            doc,
            [
                ("为评估更小体积端侧模型的可行性，我们在同硬件（RTX 5060）与同代码库下对 ", False),
                ("qwen3.5:2b（2.7 GB）", True),
                (" 复测了全部五套基线并与 qwen3:8b 对比（如图 5）。接入本系统 RAG 后，2B 实现 ", False),
                ("0 次无效引用、0 次执行失败、余 10 道不可答题 10/10 拒答且 Holdout 中位耗时由 7.59 s 降至 6.11 s", True),
                ("（可答题 21/25，未通过 4 题为 2 题偏题与 2 题保守仅给原文，无编造）；但脱离系统后格式波动显著，且预编号乐理经 Qwen 3.5 分词达 6,112 tokens 致 4K 窗拒收 5 题，印证服务端定位与校验对小模型尤为关键。", False),
            ],
            space_after=1.8,
        )
        doc.paragraphs[-1].paragraph_format.keep_with_next = True
        add_figure(doc, fig5, "图 5  本地端侧超小模型 qwen3.5:2b（2.7 GB）与基线 qwen3:8b（5.2 GB）全景对比汇总", width_cm=15.2)

    # -----------------------------------------------------------------------
    # Section 6 & 7: Limitations, Future Work & Conclusion
    # -----------------------------------------------------------------------
    add_h1(doc, "6. 局限性分析与未来展望")
    add_body_p(
        doc,
        [
            ("从工程实用角度看，当前系统仍有几处明确边界值得继续完善：（1）", False),
            ("多租户与公网权限", True),
            ("：目前面向单用户本机回环和可控内网使用，若开放到公网多租户环境，需要在网关层补齐 OAuth/RBAC 知识库级权限控制与请求限流；（2）", False),
            ("语义重排模型替换", True),
            ("：当前自带的本地重排器仅依赖词面重合度，实验证明会误伤语义异写题，后续计划引入轻量交叉编码器（如 bge-reranker）对 RRF 召回结果做二次语义精排；（3）", False),
            ("扫描识别与上游社区共建", True),
            ("：扫描版 PDF 的识别质量仍受印刷清晰度与语言包制约；同时计划将问答插件整理为标准扩展贡献给 Agent Insight 上游社区。", False),
        ],
    )

    add_h1(doc, "7. 结论与团队分工")
    add_body_p(
        doc,
        [
            ("本文从零完成了基于知识库的可嵌入问答小助手的设计、多轮迭代与 Agent Insight 0.9.0 真实宿主集成。完整实测证明，只要把文档定位、混合检索、有据校验与受控计算等工程环节做扎实，本地 8B 小模型同样能够跨越裸模型幻觉、长上下文退化与初版保守等关口，稳定输出零幻觉、可逐句核验来源的流式回答，全面达到课程任务三八大验收维度的高档要求。", False),
        ],
    )
    add_body_p(
        doc,
        [
            ("团队分工：", True),
            ("范亦胥负责选题、方案设计、实验验证与改进；陈嘉民负责 Agent Insight 实装及测试；姜炳丞负责演示文稿及 PPT 制作。", False),
            ("本项目的代码实现由小组成员协作并与 LLM 共同完成。", True),
        ],
        space_after=2.5,
    )

    p_ref = doc.add_paragraph()
    p_ref.paragraph_format.space_before = Pt(2.0)
    p_ref.paragraph_format.space_after = Pt(0)
    p_ref.paragraph_format.line_spacing = Pt(15.0)
    r_ref1 = p_ref.add_run("开源仓库与复现入口：")
    set_run_font(r_ref1, size_pt=10.0, east_asia="黑体", bold=True, color=RGB_NAVY)
    r_ref2 = p_ref.add_run("主工程 https://github.com/fanmm01/grounded-kb-qa（原 MUtils_web-AI，GitHub 自动重定向）  |  开源宿主 Agent Insight https://gitcode.com/openJiuwen/agent-insight")
    set_run_font(r_ref2, size_pt=9.5, east_asia="宋体", ascii_font="Times New Roman", color=RGB_MUTED)

    if out_path is not None:
        doc.save(str(out_path))
        return out_path

    candidates = [
        OUT_DOCX,
        OUT_DOCX.with_name(OUT_DOCX.stem + "-6页终版.docx"),
        OUT_DOCX.with_name(OUT_DOCX.stem + "-6页终版v2.docx"),
    ]
    for path in candidates:
        try:
            doc.save(str(path))
            return path
        except PermissionError:
            continue
    raise PermissionError("All target DOCX paths are locked")


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Build course technical report DOCX and figures")
    parser.add_argument("--out", type=Path, default=None, help="Explicit output DOCX path")
    args = parser.parse_args()
    ensure_dirs()
    f1 = build_fig1_architecture()
    f2 = build_fig2_agent_insight()
    f3 = build_fig3_experiments()
    f4 = build_fig4_doc_scale_scatter()
    f5 = build_fig5_qwen3_5_2b_comparison()
    out = build_report(f1, f2, f3, f4, fig5=f5, out_path=args.out)
    print(f"Generated figures:\n  {f1}\n  {f2}\n  {f3}\n  {f4}\n  {f5}")
    print(f"Generated Word report:\n  {out}")


if __name__ == "__main__":
    main()
