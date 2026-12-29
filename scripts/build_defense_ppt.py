from __future__ import annotations

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, Rectangle
import numpy as np
from PIL import Image

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt


ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = ROOT / "docs" / "course" / "ppt_assets"
EVIDENCE_DIR = ROOT / "docs" / "course" / "evidence" / "agent-insight"
OUT_PPTX = ROOT / "docs" / "course" / "开源社区实践作业-任务三-答辩PPT.pptx"

C_NAVY = RGBColor(0x1B, 0x36, 0x5D)
C_NAVY_DARK = RGBColor(0x10, 0x24, 0x42)
C_TEAL = RGBColor(0x1F, 0x7A, 0x8C)
C_BG = RGBColor(0xF8, 0xFA, 0xFC)
C_WHITE = RGBColor(0xFF, 0xFF, 0xFF)
C_TEXT = RGBColor(0x1E, 0x29, 0x3B)
C_MUTED = RGBColor(0x64, 0x74, 0x8B)
C_BORDER = RGBColor(0xCB, 0xD5, 0xE1)
C_LIGHT_TEAL = RGBColor(0xE6, 0xF4, 0xF5)

FONT_CN = "Microsoft YaHei"

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False


def ensure_dirs() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)


def _draw_box(
    ax, x: float, y: float, w: float, h: float, title: str, subtitle: str = "",
    fc: str = "#F4F7FB", ec: str = "#2B5B84", tc: str = "#1B365D",
    lw: float = 1.8, ts: float = 14.0, ss: float = 12.5,
) -> None:
    patch = FancyBboxPatch(
        (x, y), w, h,
        boxstyle="round,pad=0.3,rounding_size=1.0",
        facecolor=fc, edgecolor=ec, linewidth=lw,
    )
    ax.add_patch(patch)
    if subtitle:
        sub_color = "#E2E8F0" if tc == "#FFFFFF" else "#334155"
        ax.text(x + w / 2, y + h * 0.66, title, ha="center", va="center", fontsize=ts, fontweight="bold", color=tc)
        ax.text(x + w / 2, y + h * 0.28, subtitle, ha="center", va="center", fontsize=ss, color=sub_color, linespacing=1.35)
    else:
        ax.text(x + w / 2, y + h / 2, title, ha="center", va="center", fontsize=ts, fontweight="bold", color=tc)


def _arrow(ax, x1: float, y1: float, x2: float, y2: float, color: str = "#475569", lw: float = 1.8) -> None:
    ax.annotate("", xy=(x2, y2), xytext=(x1, y1), arrowprops=dict(arrowstyle="-|>,head_width=0.38,head_length=0.58", color=color, lw=lw))


def make_ppt_fig_pain() -> Path:
    out = ASSETS_DIR / "s02_pain.png"
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(8.8, 5.2), dpi=300, gridspec_kw={"width_ratios": [1.0, 1.15]})

    # Left panel: Bare LLM without KB (fair metrics only — no citation penalty!)
    l_labels = ["私有题\n事实答对", "库外题\n规范拒答", "库外题\n编造越界"]
    l_vals = [4.0, 36.4, 63.6]
    l_txts = ["1/25\n(4%)", "4/11\n(36%)", "7/11\n(64%)"]
    l_cols = ["#DC2626", "#94A3B8", "#D97706"]
    x1 = np.arange(len(l_labels))
    b1 = ax1.bar(x1, l_vals, width=0.52, color=l_cols, edgecolor="#334155", lw=0.7)
    for rect, txt, col in zip(b1, l_txts, ["#991B1B", "#475569", "#9A3412"]):
        h = rect.get_height()
        ax1.text(rect.get_x() + rect.get_width() / 2, h + 3.0, txt, ha="center", va="bottom", fontsize=12.0, fontweight="bold", color=col)
    ax1.set_ylim(0, 118)
    ax1.set_xticks(x1)
    ax1.set_xticklabels(l_labels, fontsize=12.0, fontweight="bold", color="#1E293B")
    ax1.set_ylabel("实测占比 (%)", fontsize=12.5, fontweight="bold", color="#1E293B")
    ax1.set_title("(a) 无知识库裸模型\n（本地 qwen3:8b）", fontsize=13.0, fontweight="bold", color="#1B365D", pad=8)
    ax1.tick_params(axis="y", labelsize=11.5)
    ax1.spines["top"].set_visible(False)
    ax1.spines["right"].set_visible(False)
    ax1.grid(axis="y", linestyle="--", alpha=0.35, color="#CBD5E1")
    ax1.set_axisbelow(True)
    ax1.text(
        0.50, 0.88,
        "无私有知识 · 乱编 1,200 米\n附和错误前提 C = 73",
        transform=ax1.transAxes, ha="center", va="center", fontsize=11.2, fontweight="bold", color="#991B1B",
        bbox=dict(boxstyle="round,pad=0.32", facecolor="#FEF2F2", edgecolor="#DC2626", lw=1.2),
    )

    # Right panel: Simple prompt rules + full docs stuffed in same 4096 context
    r_labels = ["库外/冲突\n规范拒答", "事实+文件\n+逐字引文", "预标L行号\n精确命中", "乐理6千字\n出处合规"]
    r_vals = [100.0, 72.0, 72.0, 0.0]
    r_txts = ["11/11\n(100%)", "18/25\n(72%)", "18/25\n(72%)", "0/5\n(超窗)"]
    r_cols = ["#15803D", "#0284C7", "#0D9488", "#DC2626"]
    x2 = np.arange(len(r_labels))
    b2 = ax2.bar(x2, [max(v, 3.0) for v in r_vals], width=0.54, color=r_cols, edgecolor="#334155", lw=0.7)
    for rect, txt, col in zip(b2, r_txts, ["#14532D", "#0369A1", "#115E59", "#991B1B"]):
        h = rect.get_height()
        ax2.text(rect.get_x() + rect.get_width() / 2, h + 3.0, txt, ha="center", va="bottom", fontsize=11.6, fontweight="bold", color=col)
    ax2.set_ylim(0, 150)
    ax2.set_yticks([0, 20, 40, 60, 80, 100])
    ax2.set_xticks(x2)
    ax2.set_xticklabels(r_labels, fontsize=11.5, fontweight="bold", color="#1E293B")
    ax2.set_title("(b) 附完整文档 + 简单提示词规定\n（同 4096 窗口，36 题公平实测）", fontsize=13.0, fontweight="bold", color="#1B365D", pad=8)
    ax2.tick_params(axis="y", labelsize=11.5)
    ax2.spines["top"].set_visible(False)
    ax2.spines["right"].set_visible(False)
    ax2.grid(axis="y", linestyle="--", alpha=0.35, color="#CBD5E1")
    ax2.set_axisbelow(True)
    ax2.text(
        0.50, 0.90,
        "扩窗 8192 预标行号达 23/25，代码块/表格仍错行（全合规 19/25）\n预标使 token 涨 52%，不适配 Word/Excel/PDF 与 289 万字库",
        transform=ax2.transAxes, ha="center", va="center", fontsize=9.6, fontweight="bold", color="#9A3412",
        bbox=dict(boxstyle="round,pad=0.28", facecolor="#FFF7ED", edgecolor="#D97706", lw=1.2),
    )

    plt.tight_layout(pad=0.45, w_pad=0.8)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_contrib() -> Path:
    out = ASSETS_DIR / "s03_contrib.png"
    fig, ax = plt.subplots(figsize=(8.6, 5.2), dpi=300)
    ax.set_xlim(0, 86)
    ax.set_ylim(0, 52)
    ax.axis("off")

    _draw_box(
        ax, 2, 39, 82, 11,
        "从零构建：可嵌入 · 不乱编 · 可查出处的知识库问答插件",
        "11.05 启动 → 11.08 逐字 → 11.11 整理 → 11.21 闭环 → 12.21 宿主集成 → 12.24 计算引擎",
        "#1B365D", "#1B365D", "#FFFFFF", lw=2.0, ts=14.0, ss=11.5,
    )

    pillars = [
        (2, 4, 19, 28, "01 清晰架构", "四层解耦\n接口防错位", "#EBF3FA", "#1B365D", "#1B365D"),
        (23, 4, 19, 28, "02 知识库管理", "多格式解析\n不可变快照", "#ECFDF5", "#15803D", "#14532D"),
        (44, 4, 19, 28, "03 有据问答", "五阶段校验\n标题融合检索", "#E6F4F5", "#1F7A8C", "#134E5E"),
        (65, 4, 19, 28, "04 开源集成", "Agent Insight\n无侵入挂载", "#EFF6FF", "#2B5B84", "#1E3A8A"),
    ]
    for x, y, w, h, t, s, fc, ec, tc in pillars:
        patch = FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.3,rounding_size=1.0", facecolor=fc, edgecolor=ec, linewidth=1.8)
        ax.add_patch(patch)
        ax.text(x + w / 2, y + h * 0.76, t, ha="center", va="center", fontsize=13.5, fontweight="bold", color=tc)
        ax.plot([x + 2, x + w - 2], [y + h * 0.58, y + h * 0.58], color=ec, lw=1.1, alpha=0.5)
        ax.text(x + w / 2, y + h * 0.28, s, ha="center", va="center", fontsize=12.5, color="#1E293B", linespacing=1.55)
        _arrow(ax, x + w / 2, y + h + 0.4, x + w / 2, 38.6, ec, lw=1.8)

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_arch() -> Path:
    out = ASSETS_DIR / "s04_arch.png"
    fig, ax = plt.subplots(figsize=(8.8, 5.2), dpi=300)
    ax.set_xlim(0, 88)
    ax.set_ylim(0, 52)
    ax.axis("off")

    _draw_box(ax, 2, 40.5, 22, 10, "Agent Insight", "补丁无侵入挂载", "#E0F2FE", "#1B365D", "#1B365D", lw=2.0, ts=13.5, ss=12.5)
    _draw_box(ax, 26, 40.5, 19, 10, "WebWidget", "悬浮问答球", "#F1F5F9", "#2B5B84", "#1B365D", ts=13.5, ss=12.5)
    _draw_box(ax, 47, 40.5, 19, 10, "WebUI 管理", "建库与反馈", "#F1F5F9", "#2B5B84", "#1B365D", ts=13.5, ss=12.5)
    _draw_box(ax, 68, 40.5, 18, 10, "CLI / SDK", "命令行与接口", "#F1F5F9", "#2B5B84", "#1B365D", ts=13.5, ss=12.5)

    _draw_box(
        ax, 2, 26.8, 84, 9.8,
        "ServiceAPI（基于 FastAPI 提供统一服务入口、流式响应与后台导入）",
        "统一处理错误返回、本机回环安全与跨域白名单，并支持导入任务断点续传",
        "#E6F4F5", "#1F7A8C", "#134E5E", lw=2.0, ts=13.6, ss=12.2,
    )
    for cx in [13, 35.5, 56.5, 77]:
        _arrow(ax, cx, 40.3, cx, 36.8, "#2B5B84")

    _draw_box(ax, 2, 13.0, 26.5, 10.2, "Q&A_Assistant", "检索 · 校验 · 拒答", "#F3F0FA", "#5B4B8A", "#3B2F63", ts=13.5, ss=12.5)
    _draw_box(ax, 30.8, 13.0, 26.5, 10.2, "KBManagement", "解析 · 增量 · 快照", "#F3F0FA", "#5B4B8A", "#3B2F63", ts=13.5, ss=12.5)
    _draw_box(ax, 59.5, 13.0, 26.5, 10.2, "Infrastructure", "SQLite · Ollama/网关", "#ECFDF5", "#15803D", "#14532D", ts=13.5, ss=12.5)
    for cx in [15.2, 44.0, 72.7]:
        _arrow(ax, cx, 26.6, cx, 23.4, "#1F7A8C")

    _draw_box(
        ax, 2, 1.5, 84, 8.2,
        "Contracts（公共接口契约，完全独立于 Web 框架与底层数据库）",
        "统一定义数据模型与错误码，自动校验 OpenAPI 与流式事件，防止前后端接口错位",
        "#FFF7ED", "#C26D1F", "#9A3412", lw=2.0, ts=13.5, ss=12.0,
    )
    for cx in [15.2, 44.0, 72.7]:
        _arrow(ax, cx, 12.8, cx, 9.9, "#C26D1F")

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_pipeline() -> Path:
    out = ASSETS_DIR / "s05_pipeline.png"
    fig, ax = plt.subplots(figsize=(8.8, 5.2), dpi=300)
    ax.set_xlim(0, 88)
    ax.set_ylim(0, 52)
    ax.axis("off")

    stages = [
        (2, 31, 15.2, 18, "1. 挑候选", "过滤无关块\nJSON 选短编号", "#EBF3FA", "#2B5B84", "#1B365D"),
        (19.4, 31, 15.2, 18, "2. 做整理", "要点绑出处\nSchema 强约束", "#EBF3FA", "#2B5B84", "#1B365D"),
        (36.8, 31, 15.2, 18, "3. 做核验", "查数值/冲突\n核问项+原文", "#E6F4F5", "#1F7A8C", "#134E5E"),
        (54.2, 31, 15.2, 18, "4. 纠一次", "回传错因 JSON\n限修一次", "#FFF7ED", "#D97706", "#9A3412"),
        (71.6, 31, 14.4, 18, "5. 交结果", "过审再推 SSE\n先引后文", "#1B365D", "#1B365D", "#FFFFFF"),
    ]
    for i, (x, y, w, h, t, s, fc, ec, tc) in enumerate(stages):
        _draw_box(ax, x, y, w, h, t, s, fc=fc, ec=ec, tc=tc, lw=1.8, ts=13.0, ss=11.4)
        if i < len(stages) - 1:
            _arrow(ax, x + w + 0.1, y + h / 2, x + w + 2.1, y + h / 2, "#475569")

    _draw_box(ax, 2, 4, 26, 22, "校验通过 · 流式输出", "先发引用事件\n再推核验过的正文", "#ECFDF5", "#15803D", "#14532D", lw=1.8, ts=14.0, ss=12.5)
    _draw_box(ax, 31, 4, 26, 22, "证据不足 · 如实拒答", "明确告知无法回答\n不附带无关原文", "#FEF2F2", "#DC2626", "#991B1B", lw=1.8, ts=14.0, ss=12.5)
    _draw_box(ax, 60, 4, 26, 22, "确定性计算引擎", "多步四则/百分比/换算\n跨表汇总 · 零额外调用", "#EFF6FF", "#2563EB", "#1E3A8A", lw=1.8, ts=14.0, ss=12.5)

    for cx in [15, 44, 73]:
        _arrow(ax, 78.8, 30.8, cx, 26.4, "#64748B", lw=1.5)

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_retrieval() -> Path:
    out = ASSETS_DIR / "s06_retrieval.png"
    fig, ax = plt.subplots(figsize=(8.8, 5.2), dpi=300)
    ax.set_xlim(0, 88)
    ax.set_ylim(0, 52)
    ax.axis("off")

    _draw_box(
        ax, 2, 29, 38, 20,
        "检索与溯源分开处理",
        "建索引：拼入所属章节标题\n查出处：原文和行号原封不动",
        "#EBF3FA", "#1B365D", "#1B365D", lw=2.0, ts=14.0, ss=12.5,
    )

    _draw_box(ax, 45.5, 40, 17.5, 9, "BM25 关键词", "精确术语", "#F1F5F9", "#2B5B84", "#1B365D", ts=13.0, ss=12.5)
    _draw_box(ax, 45.5, 29, 17.5, 9, "bge-m3 向量", "换说法提问", "#F1F5F9", "#2B5B84", "#1B365D", ts=13.0, ss=12.5)
    _draw_box(ax, 67.5, 32.5, 18.5, 13, "RRF 融合", "保留原排名", "#1F7A8C", "#1F7A8C", "#FFFFFF", lw=1.8, ts=14.0, ss=12.5)

    _arrow(ax, 40.2, 42, 45.3, 44.5, "#2B5B84")
    _arrow(ax, 40.2, 35, 45.3, 33.5, "#2B5B84")
    _arrow(ax, 63.2, 44.5, 67.3, 41.0, "#1F7A8C")
    _arrow(ax, 63.2, 33.5, 67.3, 37.0, "#1F7A8C")

    _draw_box(
        ax, 2, 3, 84, 21,
        "同章节邻块补充（前 3 命中各补最多 2 个相邻段落）",
        "案例：命中“四和弦循环”标题 → 自动带回紧邻代码块 I–V–vi–IV\n严守版本与章节边界 · 29 道测试题全部命中前三",
        "#ECFDF5", "#15803D", "#14532D", lw=1.8, ts=14.0, ss=12.5,
    )
    _arrow(ax, 76.7, 32.3, 76.7, 24.3, "#15803D", lw=1.8)

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_loops() -> Path:
    out = ASSETS_DIR / "s07_loops.png"
    fig, ax = plt.subplots(figsize=(8.8, 5.2), dpi=300)
    ax.set_xlim(0, 88)
    ax.set_ylim(0, 52)
    ax.axis("off")

    bg1 = FancyBboxPatch((1.5, 2), 40.5, 48, boxstyle="round,pad=0.3,rounding_size=1.2", facecolor="#F8FAFC", edgecolor="#2B5B84", linewidth=1.6)
    ax.add_patch(bg1)
    ax.text(21.7, 46.8, "多轮对话指代补全", ha="center", va="center", fontsize=14.5, fontweight="bold", color="#1B365D")

    _draw_box(ax, 4.0, 34.5, 35.5, 9.0, "读最近 8 轮历史", "按权限与快照过滤", "#EBF3FA", "#2B5B84", "#1B365D", ts=13.5, ss=12.5)
    _draw_box(ax, 4.0, 21.0, 35.5, 9.5, "补全代词指代", "缺对象时主动反问", "#E6F4F5", "#1F7A8C", "#134E5E", ts=13.5, ss=12.5)
    _draw_box(ax, 4.0, 5.0, 35.5, 11.5, "实测：60→12→72", "追问 20/20 · 澄清 4/4", "#1B365D", "#1B365D", "#FFFFFF", ts=13.5, ss=12.5)
    _arrow(ax, 21.7, 34.3, 21.7, 30.8, "#2B5B84")
    _arrow(ax, 21.7, 20.8, 21.7, 16.8, "#1F7A8C")

    bg2 = FancyBboxPatch((46, 2), 40.5, 48, boxstyle="round,pad=0.3,rounding_size=1.2", facecolor="#F8FAFC", edgecolor="#1F7A8C", linewidth=1.6)
    ax.add_patch(bg2)
    ax.text(66.2, 46.8, "反馈—补库—复测闭环", ha="center", va="center", fontsize=14.5, fontweight="bold", color="#134E5E")

    _draw_box(ax, 48.5, 34.5, 35.5, 9.0, "1. 自动登记问题", "点踩与拒答不重记", "#FEF2F2", "#DC2626", "#991B1B", ts=13.5, ss=12.5)
    _draw_box(ax, 48.5, 21.0, 35.5, 9.5, "2. 补文档发新版", "发布前不影响线上", "#FFF7ED", "#D97706", "#9A3412", ts=13.5, ss=12.5)
    _draw_box(ax, 48.5, 5.0, 35.5, 11.5, "3. 复测通过才关单", "没复测返回 HTTP 422", "#15803D", "#15803D", "#FFFFFF", ts=13.5, ss=12.5)
    _arrow(ax, 66.2, 34.3, 66.2, 30.8, "#DC2626")
    _arrow(ax, 66.2, 20.8, 66.2, 16.8, "#D97706")

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_agent_insight() -> Path:
    out = ASSETS_DIR / "s08_agent_insight.png"
    img1 = Image.open(EVIDENCE_DIR / "workspace-qa.png").convert("RGB")
    img2 = Image.open(EVIDENCE_DIR / "followup.png").convert("RGB")

    w1, h1 = img1.size
    crop1 = img1.crop((int(w1 * 0.68), int(h1 * 0.30), w1, h1))
    w2, h2 = img2.size
    crop2 = img2.crop((int(w2 * 0.68), int(h2 * 0.30), w2, h2))

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(8.8, 5.15), dpi=300)
    for ax, im, lbl in zip(
        [ax1, ax2],
        [crop1, crop2],
        ["(a) 首轮提问 · 定位到 qa.md 第 46 行", "(b) 连续追问 · 定位到 qa.md 第 50 行"],
    ):
        ax.imshow(im)
        ax.set_xticks([])
        ax.set_yticks([])
        for sp in ax.spines.values():
            sp.set_edgecolor("#1B365D")
            sp.set_linewidth(1.8)
        ax.set_xlabel(lbl, fontsize=12.5, fontweight="bold", color="#1B365D", labelpad=7)

    cw1, ch1 = crop1.size
    ax1.add_patch(Rectangle((cw1 * 0.21, ch1 * 0.402), cw1 * 0.45, ch1 * 0.048, fill=False, edgecolor="#DC2626", lw=2.2))
    cw2, ch2 = crop2.size
    ax2.add_patch(Rectangle((cw2 * 0.21, ch2 * 0.445), cw2 * 0.45, ch2 * 0.048, fill=False, edgecolor="#DC2626", lw=2.2))

    fig.subplots_adjust(left=0.02, right=0.98, top=0.97, bottom=0.10, wspace=0.08)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_kb_lifecycle() -> Path:
    out = ASSETS_DIR / "s09_kb_lifecycle.png"
    fig, ax = plt.subplots(figsize=(8.8, 5.2), dpi=300)
    ax.set_xlim(0, 88)
    ax.set_ylim(0, 52)
    ax.axis("off")

    steps = [
        (2, 34, 19, 14, "1. 双端导入", "CLI / 网页\n网页与问答对", "#EBF3FA", "#1B365D", "#1B365D"),
        (23.5, 34, 20, 14, "2. 多格式解析", "7 格式 + OCR\n保留原文位置", "#E6F4F5", "#1F7A8C", "#134E5E"),
        (46, 34, 19, 14, "3. 增量同步", "按哈希比差异\n没改不重导", "#FFF7ED", "#D97706", "#9A3412"),
        (67.5, 34, 18.5, 14, "4. 不可变快照", "手动发布\n一键回滚", "#1B365D", "#1B365D", "#FFFFFF"),
    ]
    for i, (x, y, w, h, t, s, fc, ec, tc) in enumerate(steps):
        _draw_box(ax, x, y, w, h, t, s, fc=fc, ec=ec, tc=tc, lw=1.8, ts=13.0, ss=12.5)
        if i < len(steps) - 1:
            _arrow(ax, x + w + 0.15, y + h / 2, steps[i + 1][0] - 0.15, y + h / 2, "#475569")

    fmts = [
        (2, 15.5, 19.5, 13.5, "MD / TXT", "行号定位\n支持 UTF-16", "#F8FAFC", "#2B5B84", "#1B365D"),
        (23.5, 15.5, 19.5, 13.5, "DOCX / DOC", "段落与表格\nLibreOffice", "#F8FAFC", "#1F7A8C", "#134E5E"),
        (45, 15.5, 19.5, 13.5, "XLSX / XLS", "Fixture!A1:B1\n自动带表头", "#F8FAFC", "#15803D", "#14532D"),
        (66.5, 15.5, 19.5, 13.5, "PDF + OCR", "精确页码 p.2\n扫描件识别", "#F8FAFC", "#D97706", "#9A3412"),
    ]
    for x, y, w, h, t, s, fc, ec, tc in fmts:
        _draw_box(ax, x, y, w, h, t, s, fc=fc, ec=ec, tc=tc, lw=1.6, ts=13.0, ss=12.5)

    _draw_box(
        ax, 2, 2.0, 84, 9.5,
        "实现细节：统一结构切块 + 真实原文位置（这套解析模块后续也拆成了轻量库 docloc 复用）",
        "",
        "#F1F5F9", "#64748B", "#334155", lw=1.3, ts=12.5,
    )

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_exp1() -> Path:
    out = ASSETS_DIR / "s10_retrieval_exp.png"
    fig, ax = plt.subplots(figsize=(8.6, 5.1), dpi=300)

    modes = ["BM25", "向量\n(bge-m3)", "RRF 融合\n(默认)", "融合+\n词面重排"]
    old_mrr = [0.370, 0.426, 0.426, 0.370]
    new_mrr = [0.667, 0.889, 0.944, 0.593]
    x = np.arange(len(modes))
    w = 0.34

    b1 = ax.bar(x - w / 2, old_mrr, w, label="普通切块索引（11月20日实测）", color="#94A3B8", edgecolor="#64748B", lw=0.9)
    b2 = ax.bar(x + w / 2, new_mrr, w, label="标题上下文索引（11月21日终版）", color="#1F7A8C", edgecolor="#134E5E", lw=0.9)
    b2[2].set_facecolor("#1B365D")
    b2[2].set_edgecolor("#0F2342")

    for r in b1:
        h = r.get_height()
        ax.text(r.get_x() + r.get_width() / 2, h + 0.02, f"{h:.3f}", ha="center", va="bottom", fontsize=12.5, color="#475569")
    for idx, r in enumerate(b2):
        h = r.get_height()
        ax.text(
            r.get_x() + r.get_width() / 2, h + 0.02, f"{h:.3f}", ha="center", va="bottom",
            fontsize=13.5 if idx == 2 else 12.5, fontweight="bold" if idx == 2 else "normal",
            color="#1B365D" if idx == 2 else "#134E5E",
        )

    ax.set_ylim(0, 1.32)
    ax.set_ylabel("MRR@3（乐理 9 题）", fontsize=13.0, fontweight="bold", color="#1E293B")
    ax.set_xticks(x)
    ax.set_xticklabels(modes, fontsize=13.0, fontweight="bold", color="#1E293B")
    ax.tick_params(axis="y", labelsize=12.5)
    ax.grid(axis="y", linestyle="--", alpha=0.45, color="#CBD5E1")
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend(frameon=False, fontsize=12.5, loc="upper right")

    ax.text(
        0.02, 0.92, "29 题前三命中：29 / 29",
        transform=ax.transAxes, fontsize=13.0, fontweight="bold", color="#15803D",
        bbox=dict(boxstyle="round,pad=0.35", facecolor="#ECFDF5", edgecolor="#15803D", lw=1.4),
    )

    plt.tight_layout(pad=0.4)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_exp2() -> Path:
    out = ASSETS_DIR / "s11_qa_exp.png"
    fig, ax = plt.subplots(figsize=(8.8, 5.2), dpi=300)

    metrics = ["有据可核验\n答对率", "库外 / 冲突\n规范拒答率", "原文精确行号\n定位准确率"]
    v2_both = [100.0, 100.0, 100.0]

    x = np.arange(len(metrics))
    w = 0.20

    r0 = ax.bar(x - 1.5 * w, [4.0, 36.4, 0.0], w, label="裸模型对照（无库）", color="#DC2626", edgecolor="#991B1B", lw=0.8)
    r1 = ax.bar(x - 0.5 * w, [72.0, 100.0, 72.0], w, label="简单提示词（附文档·4096）", color="#0284C7", edgecolor="#0369A1", lw=0.8)
    r2 = ax.bar(x + 0.5 * w, [2.0, 100.0, 88.6], w, label="第二代初版（11月20日）", color="#94A3B8", edgecolor="#64748B", lw=0.8)
    r3 = ax.bar(x + 1.5 * w, v2_both, w, label="最终版本·本地8B/云端（11月21日）", color="#1B365D", edgecolor="#0F2342", lw=0.8)

    for idx, (rect, lbl) in enumerate(zip(r0, ["1/25", "4/11", "—\n无库"])):
        h = rect.get_height()
        ax.text(
            rect.get_x() + rect.get_width() / 2, h + 2.2, lbl, ha="center", va="bottom",
            fontsize=11.0 if idx == 2 else 11.6, fontweight="bold",
            color="#64748B" if idx == 2 else "#991B1B",
        )
    for rects, lbls, col in [
        (r1, ["18/25", "11/11", "18/25"], "#0369A1"),
        (r2, ["0/6", "1/1", "62/70"], "#475569"),
        (r3, ["25/25", "11/11", "52/52"], "#1B365D"),
    ]:
        for rect, lbl in zip(rects, lbls):
            h = rect.get_height()
            ax.text(rect.get_x() + rect.get_width() / 2, h + 2.2, lbl, ha="center", va="bottom", fontsize=11.6, fontweight="bold", color=col)

    ax.set_ylim(0, 154)
    ax.set_yticks([0, 20, 40, 60, 80, 100])
    ax.set_ylabel("通过率 (%)", fontsize=13.0, fontweight="bold", color="#1E293B")
    ax.set_xticks(x)
    ax.set_xticklabels(metrics, fontsize=12.8, fontweight="bold", color="#1E293B")
    ax.tick_params(axis="y", labelsize=12.5)
    ax.grid(axis="y", linestyle="--", alpha=0.45, color="#CBD5E1")
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.legend(frameon=False, fontsize=11.2, loc="upper left", ncol=2, columnspacing=0.8)
    ax.text(
        1.0, 120.5,
        "注：行号列按公平预标 L 行号计（不预标仅 0/25）；扩至 8192 达 23/25 但全合规仅 19/25",
        ha="center", va="center", fontsize=10.2, color="#334155",
        bbox=dict(boxstyle="round,pad=0.28", facecolor="#F8FAFC", edgecolor="#CBD5E1", lw=1.0),
    )

    plt.tight_layout(pad=0.4)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_quality() -> Path:
    out = ASSETS_DIR / "s12_quality.png"
    fig, ax = plt.subplots(figsize=(8.8, 5.2), dpi=300)
    ax.set_xlim(0, 88)
    ax.set_ylim(0, 52)
    ax.axis("off")

    kpis = [
        (2, 33, 26.5, 16.5, "1,578", "Python 测试零失败", "#1B365D", "#FFFFFF"),
        (30.8, 33, 26.5, 16.5, "541 + 5", "前端与 SDK 测试全通", "#1F7A8C", "#FFFFFF"),
        (59.6, 33, 26.5, 16.5, "8 / 8 高档", "任务三八项全达标", "#15803D", "#FFFFFF"),
    ]
    for x, y, w, h, big, sub, bg, fg in kpis:
        patch = FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.25,rounding_size=1.0", facecolor=bg, edgecolor=bg)
        ax.add_patch(patch)
        ax.text(x + w / 2, y + h * 0.64, big, ha="center", va="center", fontsize=22, fontweight="bold", color=fg)
        ax.text(x + w / 2, y + h * 0.24, sub, ha="center", va="center", fontsize=12.5, color="#E2E8F0")

    items = [
        "1. 多格式建库 · 高", "2. 知识库管理 · 高", "3. 增量问答对 · 高", "4. 插件多轮 ★ · 高",
        "5. 准确溯源 ★ · 高", "6. 融合流式 · 高", "7. 反馈闭环 · 高", "8. 真宿主集成 · 高",
    ]
    for idx, text in enumerate(items):
        row = idx // 4
        col = idx % 4
        x = 2 + col * 21.5
        y = 17.5 if row == 0 else 4.0
        is_core = "★" in text
        _draw_box(
            ax, x, y, 20.0, 10.5, text, "",
            fc="#EFF6FF" if is_core else "#F8FAFC",
            ec="#1B365D" if is_core else "#94A3B8",
            tc="#1B365D" if is_core else "#1E293B",
            lw=2.0 if is_core else 1.3, ts=12.5,
        )

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


def make_ppt_fig_roadmap() -> Path:
    out = ASSETS_DIR / "s13_roadmap.png"
    fig, ax = plt.subplots(figsize=(8.6, 5.1), dpi=300)
    ax.set_xlim(0, 86)
    ax.set_ylim(0, 51)
    ax.axis("off")

    _draw_box(
        ax, 2, 28, 82, 20,
        "本次实践完成的核心目标",
        "① 本地 8B 小模型做到 25/25 有据答对、11/11 拒答、零错引\n"
        "② 问答插件无侵入集成进 Agent Insight 0.9.0 真实工作区\n"
        "③ 1,578 + 541 项自动化回归守护，八项验收全部高档",
        "#EBF3FA", "#1B365D", "#1B365D", lw=2.0, ts=14.5, ss=12.5,
    )

    steps = [
        (2, 4, 25.5, 18, "后续一 · 多租户", "补齐 RBAC 权限\n支持公网多用户", "#F8FAFC", "#2B5B84", "#1B365D"),
        (30.2, 4, 25.5, 18, "后续二 · 语义重排", "轻量交叉编码器\n替代本地词面重排", "#E6F4F5", "#1F7A8C", "#134E5E"),
        (58.5, 4, 25.5, 18, "后续三 · 回馈上游", "整理标准插件形态\n向开源社区提 PR", "#ECFDF5", "#15803D", "#14532D"),
    ]
    for x, y, w, h, t, s, fc, ec, tc in steps:
        _draw_box(ax, x, y, w, h, t, s, fc=fc, ec=ec, tc=tc, lw=1.7, ts=13.5, ss=12.5)
        _arrow(ax, x + w / 2, 27.8, x + w / 2, 22.3, ec, lw=1.6)

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out


# ---------------------------------------------------------------------------
# PPTX Builder (STRICT: body_lines <= 5, ZERO line wrap, 14pt cards)
# ---------------------------------------------------------------------------
def set_slide_bg(slide, color: RGBColor) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = color


def add_rect(slide, left: float, top: float, width: float, height: float, fill_color: RGBColor, line_color: RGBColor | None = None):
    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(left), Inches(top), Inches(width), Inches(height))
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill_color
    if line_color is None:
        shape.line.fill.background()
    else:
        shape.line.color.rgb = line_color
        shape.line.width = Pt(1.0)
    return shape


def add_rounded_card(slide, left: float, top: float, width: float, height: float, fill_color: RGBColor, line_color: RGBColor):
    shape = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(left), Inches(top), Inches(width), Inches(height))
    shape.adjustments[0] = 0.08
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill_color
    shape.line.color.rgb = line_color
    shape.line.width = Pt(1.25)
    return shape


def add_single_line_text(
    slide, left: float, top: float, width: float, height: float, text: str,
    size_pt: float, color: RGBColor = C_TEXT, bold: bool = False, align: PP_ALIGN = PP_ALIGN.LEFT,
) -> None:
    tb = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = tb.text_frame
    tf.word_wrap = False
    tf.margin_left = Pt(2)
    tf.margin_right = Pt(2)
    tf.margin_top = Pt(2)
    tf.margin_bottom = Pt(2)
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    p = tf.paragraphs[0]
    p.alignment = align
    r = p.add_run()
    r.text = text
    r.font.name = FONT_CN
    r.font.size = Pt(size_pt)
    r.font.bold = bold
    r.font.color.rgb = color


def add_single_line_mixed(
    slide, left: float, top: float, width: float, height: float,
    lead: str, detail: str, size_pt: float = 14.0,
) -> None:
    tb = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = tb.text_frame
    tf.word_wrap = False
    tf.margin_left = Pt(2)
    tf.margin_right = Pt(2)
    tf.margin_top = Pt(2)
    tf.margin_bottom = Pt(2)
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.LEFT

    r1 = p.add_run()
    r1.text = f"{lead} · "
    r1.font.name = FONT_CN
    r1.font.size = Pt(size_pt)
    r1.font.bold = True
    r1.font.color.rgb = C_NAVY

    r2 = p.add_run()
    r2.text = detail
    r2.font.name = FONT_CN
    r2.font.size = Pt(size_pt)
    r2.font.bold = False
    r2.font.color.rgb = C_TEXT


def add_chrome(slide, section_tag: str, title: str, page_num: int, total_pages: int = 13) -> None:
    set_slide_bg(slide, C_WHITE)
    add_rect(slide, 0, 0, 13.333, 0.12, C_NAVY)

    pill = add_rounded_card(slide, 10.65, 0.28, 2.35, 0.38, C_LIGHT_TEAL, C_TEAL)
    tf = pill.text_frame
    tf.word_wrap = False
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    r = p.add_run()
    r.text = section_tag
    r.font.name = FONT_CN
    r.font.size = Pt(12.5)
    r.font.bold = True
    r.font.color.rgb = C_TEAL

    add_single_line_text(slide, 0.55, 0.24, 10.0, 0.55, title, size_pt=24, color=C_NAVY, bold=True)
    add_rect(slide, 0.55, 0.88, 12.23, 0.02, C_BORDER)

    add_rect(slide, 0, 7.12, 13.333, 0.38, C_BG)
    add_rect(slide, 0, 7.10, 13.333 * (page_num / total_pages), 0.04, C_TEAL)
    add_single_line_text(slide, 0.55, 7.14, 9.0, 0.32, "开源社区实践作业 · 任务三：面向开源知识库的可嵌入有据问答小助手", size_pt=11, color=C_MUTED)
    add_single_line_text(slide, 11.4, 7.14, 1.4, 0.32, f"{page_num} / {total_pages}", size_pt=11.5, color=C_NAVY, bold=True, align=PP_ALIGN.RIGHT)


def add_visual_and_side_points(
    slide, img_path: Path, points: list[tuple[str, str]], img_left: float = 0.45, img_width: float = 8.05,
) -> None:
    with Image.open(img_path) as im:
        iw, ih = im.size
    ratio = ih / iw
    w_in = img_width
    h_in = w_in * ratio
    max_h = 5.55
    if h_in > max_h:
        h_in = max_h
        w_in = h_in / ratio
    top_in = 1.12 + (5.75 - h_in) / 2.0
    slide.shapes.add_picture(str(img_path), Inches(img_left), Inches(top_in), width=Inches(w_in))

    rx = img_left + img_width + 0.28
    rw = 12.88 - rx
    n = len(points)
    card_h = 0.96
    gap = 0.32
    total_h = n * card_h + (n - 1) * gap
    start_y = 1.12 + (5.75 - total_h) / 2.0

    for i, (lead, detail) in enumerate(points):
        cy = start_y + i * (card_h + gap)
        add_rounded_card(slide, rx, cy, rw, card_h, C_BG, C_BORDER)
        add_rect(slide, rx, cy + 0.16, 0.08, card_h - 0.32, C_TEAL if i % 2 == 0 else C_NAVY)
        add_single_line_mixed(slide, rx + 0.18, cy + 0.12, rw - 0.26, card_h - 0.24, lead, detail, size_pt=14.0)


def build_deck(figs: dict[str, Path]) -> Path:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]

    # Slide 1: Cover (5 lines)
    s1 = prs.slides.add_slide(blank)
    set_slide_bg(s1, C_NAVY_DARK)
    add_rect(s1, 0, 0, 0.28, 7.5, C_TEAL)
    add_rect(s1, 0.28, 5.75, 13.053, 0.03, C_TEAL)

    add_single_line_text(s1, 0.95, 1.05, 8.0, 0.45, "开源社区实践作业 · 课程任务三答辩", size_pt=16.5, color=RGBColor(0x7D, 0xD3, 0xFC), bold=True)
    add_single_line_text(s1, 0.95, 1.85, 11.5, 0.85, "面向开源知识库的可嵌入有据问答小助手", size_pt=38, color=C_WHITE, bold=True)
    add_single_line_text(s1, 0.95, 2.85, 11.5, 0.55, "从零构建多格式知识库 · 防幻觉有据问答 · Agent Insight 真实集成", size_pt=19.0, color=RGBColor(0xCB, 0xD5, 0xE1))

    add_rounded_card(s1, 0.95, 4.00, 11.4, 0.95, C_NAVY, C_TEAL)
    add_single_line_text(
        s1, 1.15, 4.18, 11.0, 0.58,
        "29/29 检索全命中    |    25/25 零错引零幻觉    |    1,578+541 测试全通过",
        size_pt=18, color=RGBColor(0xFB, 0xBF, 0x24), bold=True, align=PP_ALIGN.CENTER,
    )
    add_single_line_text(
        s1, 0.95, 6.12, 11.4, 0.42,
        "汇报人：范亦胥 / 陈嘉民    |    2026 年 12 月    |    github.com/fanmm01/grounded-kb-qa",
        size_pt=15, color=RGBColor(0xCB, 0xD5, 0xE1),
    )

    # Slides 2-13 (natural, plain-spoken Chinese, strictly 4 single-line 14pt cards each!)
    s2 = prs.slides.add_slide(blank)
    add_chrome(s2, "01 · 问题背景", "为什么只靠大模型或简单提示词还不够？", 2)
    add_visual_and_side_points(s2, figs["pain"], [
        ("裸模型无库", "私有题 1/25，7/11 乱编"),
        ("同窗仍受限", "4096 有据与行号均 18/25"),
        ("扩窗仍错行", "8192 预标全合规 19/25"),
        ("难扩百万字", "缺多格式快照与网站嵌入"),
    ])

    s3 = prs.slides.add_slide(blank)
    add_chrome(s3, "01 · 总体方案", "从零构建：四大核心工程与技术模块", 3)
    add_visual_and_side_points(s3, figs["contrib"], [
        ("清晰架构", "四层解耦，接口不跑偏"),
        ("知识库管理", "多格式解析与版本回滚"),
        ("有据问答", "防幻觉校验与混合检索"),
        ("开源集成", "无侵入接入 Agent Insight"),
    ])

    s4 = prs.slides.add_slide(blank)
    add_chrome(s4, "02 · 系统架构", "契约优先的四层单向依赖架构", 4)
    add_visual_and_side_points(s4, figs["arch"], [
        ("接口统一", "前后端自动校验防错位"),
        ("集中装配", "服务层统一接存储模型"),
        ("模型可选", "本地与云端随时切换"),
        ("轻量嵌入", "一行脚本即可挂载插件"),
    ])

    s5 = prs.slides.add_slide(blank)
    add_chrome(s5, "03 · 创新一", "让 8B 小模型稳答不胡编：五阶段有据问答", 5)
    add_visual_and_side_points(s5, figs["pipeline"], [
        ("先引后文", "校验通过再流式输出"),
        ("双重核验", "查是否答问与核对原文"),
        ("如实拒答", "没依据就不附无关原文"),
        ("服务端计算", "支持多步百分比与跨表"),
    ])

    s6 = prs.slides.add_slide(blank)
    add_chrome(s6, "03 · 创新二", "融合章节标题的混合检索与邻块补充", 6)
    add_visual_and_side_points(s6, figs["retrieval"], [
        ("检索归检索", "索引拼标题，原文不改动"),
        ("双路融合", "关键词与向量 RRF 排序"),
        ("补充邻块", "命中标题自动带代码块"),
        ("全量命中", "29 道测试题全进前三"),
    ])

    s7 = prs.slides.add_slide(blank)
    add_chrome(s7, "03 · 创新三", "多轮对话指代补全与反馈补库闭环", 7)
    add_visual_and_side_points(s7, figs["loops"], [
        ("安全读历史", "近 8 轮按权限快照过滤"),
        ("主动反问", "指代不清时不胡乱猜测"),
        ("自动登记", "点踩和拒答自动记清单"),
        ("复测把关", "没复测通过不让关单"),
    ])

    s8 = prs.slides.add_slide(blank)
    add_chrome(s8, "04 · 开源集成", "落地真实开源项目：Agent Insight 0.9.0", 8)
    add_visual_and_side_points(s8, figs["agent_insight"], [
        ("零侵入补丁", "不改宿主业务和数据库"),
        ("精准溯源", "定位到第 46 与 50 行"),
        ("切换不丢", "切菜单仍保留三轮对话"),
        ("一键复现", "配套脚本自动拉起验收"),
    ])

    s9 = prs.slides.add_slide(blank)
    add_chrome(s9, "04 · 知识库", "多格式建库、增量同步与不可变快照", 9)
    add_visual_and_side_points(s9, figs["kb"], [
        ("双端建库", "命令行和网页支持 7 格式"),
        ("保留位置", "记录行号、页码与表头"),
        ("增量同步", "没改文档不重复导入"),
        ("版本回滚", "快照锁定引用不跑偏"),
    ])

    s10 = prs.slides.add_slide(blank)
    add_chrome(s10, "05 · 实验一", "检索对比：加入标题上下文后 MRR@3 达 0.944", 10)
    add_visual_and_side_points(s10, figs["exp1"], [
        ("同快照对比", "四种方式共用 29 题集"),
        ("融合最好", "MRR@3 从 0.426 升到 0.944"),
        ("实验发现", "词面重排反而掉分故弃用"),
        ("流式实测", "25 题先引后文，中位 8.69s"),
    ])

    s11 = prs.slides.add_slide(blank)
    add_chrome(s11, "05 · 实验二", "问答对比：从基线对照到最终版本的实测演进", 11)
    add_visual_and_side_points(s11, figs["exp2"], [
        ("裸模型无库", "仅常识 1/25，7/11 乱编"),
        ("简单提示词", "4096 有据与预标行号 18/25"),
        ("第二代初版", "5/6 只列原文没给直答"),
        ("最终版本", "双模型 25/25，52/52 准引"),
    ])

    s12 = prs.slides.add_slide(blank)
    add_chrome(s12, "05 · 工程质量", "八项课程验收全高档与自动化测试保障", 12)
    add_visual_and_side_points(s12, figs["quality"], [
        ("全项高档", "任务三八大维度全达标"),
        ("全栈回归", "1,578 + 541 项测试零失败"),
        ("契约校验", "前后端接口零错位"),
        ("真机验收", "双站点与真宿主全通过"),
    ])

    s13 = prs.slides.add_slide(blank)
    add_chrome(s13, "06 · 总结展望", "总结、工程边界与后续计划", 13)
    add_visual_and_side_points(s13, figs["roadmap"], [
        ("小模型可用", "本地 8B 做到零幻觉错引"),
        ("真实落地", "成功集成进 Agent Insight"),
        ("后续方向", "补多租户与交叉重排模型"),
        ("欢迎提问", "感谢各位老师与同学聆听！"),
    ])

    candidates = [
        OUT_PPTX,
        OUT_PPTX.with_name(OUT_PPTX.stem + "-含公平基线版.pptx"),
        OUT_PPTX.with_name(OUT_PPTX.stem + "-含行号实测终版.pptx"),
        OUT_PPTX.with_name(OUT_PPTX.stem + "-含行号实测终版v2.pptx"),
    ]
    for path in candidates:
        try:
            prs.save(str(path))
            return path
        except PermissionError:
            continue
    raise PermissionError("All target PPTX paths are locked")


def main() -> None:
    ensure_dirs()
    figs = {
        "pain": make_ppt_fig_pain(),
        "contrib": make_ppt_fig_contrib(),
        "arch": make_ppt_fig_arch(),
        "pipeline": make_ppt_fig_pipeline(),
        "retrieval": make_ppt_fig_retrieval(),
        "loops": make_ppt_fig_loops(),
        "agent_insight": make_ppt_fig_agent_insight(),
        "kb": make_ppt_fig_kb_lifecycle(),
        "exp1": make_ppt_fig_exp1(),
        "exp2": make_ppt_fig_exp2(),
        "quality": make_ppt_fig_quality(),
        "roadmap": make_ppt_fig_roadmap(),
    }
    out = build_deck(figs)
    print(f"Generated {len(figs)} humanized large-font PPT figures in {ASSETS_DIR}")
    print(f"Generated PPTX: {out}")


if __name__ == "__main__":
    main()
