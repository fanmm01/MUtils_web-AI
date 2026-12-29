"""Generate minimalist editorial-style high-DPI diagrams matching the v3 PPT palette."""

from __future__ import annotations

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "docs" / "course" / "ppt_assets_v3" / "diagrams"

# Exact palette extracted from 开源社区实践任务三答辩-优化版.pptx
NAVY = "#0C2844"
TEAL = "#00796F"
TEAL_LIGHT = "#E4F4F1"
SLATE_BG = "#F4F7FA"
SLATE_BORDER = "#CBD5E1"
TEXT = "#263E54"
MUTED = "#5A7086"
WHITE = "#FFFFFF"

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False


def _box(
    ax,
    x: float,
    y: float,
    w: float,
    h: float,
    title: str,
    sub: str = "",
    fc: str = SLATE_BG,
    ec: str = SLATE_BORDER,
    tc: str = NAVY,
    sc: str = TEXT,
    lw: float = 1.4,
    ts: float = 13.0,
    ss: float = 10.6,
    accent_left: str | None = None,
    radius: float = 0.8,
) -> None:
    patch = FancyBboxPatch(
        (x, y),
        w,
        h,
        boxstyle=f"round,pad=0.15,rounding_size={radius}",
        facecolor=fc,
        edgecolor=ec,
        linewidth=lw,
    )
    ax.add_patch(patch)
    if accent_left:
        bar = FancyBboxPatch(
            (x + 0.15, y + 0.65),
            0.55,
            h - 1.3,
            boxstyle="round,pad=0.05,rounding_size=0.25",
            facecolor=accent_left,
            edgecolor="none",
        )
        ax.add_patch(bar)
    cx = x + w / 2 + (0.35 if accent_left else 0.0)
    if sub:
        ax.text(cx, y + h * 0.65, title, ha="center", va="center", fontsize=ts, fontweight="bold", color=tc)
        ax.text(cx, y + h * 0.28, sub, ha="center", va="center", fontsize=ss, color=sc, linespacing=1.35)
    else:
        ax.text(cx, y + h / 2, title, ha="center", va="center", fontsize=ts, fontweight="bold", color=tc)


def _arrow(ax, x1: float, y1: float, x2: float, y2: float, color: str = "#64748B", lw: float = 1.6) -> None:
    ax.annotate(
        "",
        xy=(x2, y2),
        xytext=(x1, y1),
        arrowprops=dict(arrowstyle="-|>,head_width=0.32,head_length=0.48", color=color, lw=lw),
    )


def make_arch_diagram() -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "s04_arch_v3.png"
    fig, ax = plt.subplots(figsize=(12.0, 4.45), dpi=300)
    ax.set_xlim(0, 120)
    ax.set_ylim(0, 44.5)
    ax.axis("off")

    # Left tier labels
    tiers = [
        (34.5, 8.8, "接入层", "多端复用"),
        (24.0, 7.6, "服务层", "统一装配"),
        (12.0, 9.2, "功能与\n基础设施", "业务解耦"),
        (1.2, 8.0, "公共契约层", "独立零依赖"),
    ]
    for y, h, lbl, sub in tiers:
        fc = TEAL_LIGHT if "契约" in lbl else "#EAF0F6"
        tc = TEAL if "契约" in lbl else NAVY
        _box(ax, 0.5, y, 13.5, h, lbl, sub, fc=fc, ec="none", tc=tc, sc=MUTED, ts=12.5, ss=9.8, radius=0.7)

    # Tier 1: 5 access cards
    t1_cards = [
        ("Agent Insight", "零侵入补丁挂载", TEAL_LIGHT, TEAL, TEAL),
        ("WebWidget", "一行脚本悬浮球", SLATE_BG, SLATE_BORDER, NAVY),
        ("WebUI 管理端", "建库 · 快照 · 反馈", SLATE_BG, SLATE_BORDER, NAVY),
        ("CLI 命令行", "目录与增量同步", SLATE_BG, SLATE_BORDER, NAVY),
        ("Python / TS SDK", "自动生成接口类型", SLATE_BG, SLATE_BORDER, NAVY),
    ]
    x0 = 16.0
    gap = 1.8
    cw = (119.2 - x0 - 4 * gap) / 5.0
    for i, (t, s, fc, ec, tc) in enumerate(t1_cards):
        cx = x0 + i * (cw + gap)
        _box(ax, cx, 34.5, cw, 8.8, t, s, fc=fc, ec=ec, tc=tc, lw=1.6 if i == 0 else 1.2, ts=12.2, ss=10.0)
        _arrow(ax, cx + cw / 2, 34.2, cx + cw / 2, 31.9, color=TEAL if i == 0 else "#64748B")

    # Tier 2: ServiceAPI
    _box(
        ax,
        16.0,
        24.0,
        103.2,
        7.6,
        "ServiceAPI（基于 FastAPI 的统一服务与异步装配层）",
        "统一流式 SSE 推送  ·  后台异步导入 Worker  ·  本机回环安全与跨域白名单  ·  错误码与追踪号",
        fc=NAVY,
        ec=NAVY,
        tc=WHITE,
        sc="#D6E7F3",
        ts=13.5,
        ss=10.8,
        radius=0.8,
    )

    # Tier 3: 3 domain/infra cards
    t3_cards = [
        ("Q&A_Assistant · 问答核心", "混合检索 · 五阶段核验 · 受控计算 · 规范拒答", "#F8FAFC", SLATE_BORDER, NAVY, NAVY),
        ("KBManagement · 知识库核心", "7 格式解析 · 哈希增量同步 · 不可变快照与回滚", "#F8FAFC", SLATE_BORDER, NAVY, TEAL),
        ("Infrastructure · 基础设施", "SQLite 存储 · 本地 Ollama · 云端兼容网关", "#F8FAFC", SLATE_BORDER, NAVY, "#475569"),
    ]
    g3 = 2.2
    w3 = (103.2 - 2 * g3) / 3.0
    for i, (t, s, fc, ec, tc, acc) in enumerate(t3_cards):
        cx = 16.0 + i * (w3 + g3)
        _arrow(ax, cx + w3 / 2, 23.8, cx + w3 / 2, 21.5, color=NAVY)
        _box(ax, cx, 12.0, w3, 9.2, t, s, fc=fc, ec=ec, tc=tc, ts=12.0, ss=9.4, accent_left=acc)
        _arrow(ax, cx + w3 / 2, 11.8, cx + w3 / 2, 9.5, color=TEAL)

    # Tier 4: Contracts
    _box(
        ax,
        16.0,
        1.2,
        103.2,
        8.0,
        "Contracts（公共契约层 · 完全独立于 Web 框架与数据库）",
        "统一数据模型、错误码与流式事件定义  ·  CI 自动校验 OpenAPI 与流式 Schema，前后端零错位",
        fc=TEAL_LIGHT,
        ec=TEAL,
        tc=TEAL,
        sc=NAVY,
        lw=1.7,
        ts=13.2,
        ss=10.8,
        accent_left=TEAL,
    )

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor=WHITE)
    plt.close(fig)
    return out


def make_retrieval_anatomy() -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "s06_retrieval_v3.png"
    fig, ax = plt.subplots(figsize=(5.6, 4.3), dpi=300)
    ax.set_xlim(0, 56)
    ax.set_ylim(0, 43)
    ax.axis("off")

    # Top: Raw markdown document snippet
    _box(
        ax,
        1.5,
        31.2,
        53.0,
        10.8,
        "原始文档：08_和弦进行词典.md",
        "L159   ## 四和弦循环（Axis Progression）\nL160   ```  I – V – vi – IV  ```",
        fc=NAVY,
        ec=NAVY,
        tc="#48E3D3",
        sc=WHITE,
        ts=11.8,
        ss=10.6,
        radius=0.9,
    )

    # Split arrows
    _arrow(ax, 17.0, 31.0, 17.0, 27.6, color=TEAL, lw=1.8)
    _arrow(ax, 42.5, 31.0, 42.5, 27.6, color=NAVY, lw=1.8)

    # Left column: Indexing path (Title injected)
    _box(
        ax,
        1.5,
        18.2,
        30.5,
        9.1,
        "检索视图（拼入章节标题）",
        "[四和弦循环]  I – V – vi – IV",
        fc=TEAL_LIGHT,
        ec=TEAL,
        tc=TEAL,
        sc=NAVY,
        lw=1.6,
        ts=11.2,
        ss=10.4,
    )
    _arrow(ax, 10.0, 18.0, 10.0, 15.2, color=TEAL, lw=1.4)
    _arrow(ax, 23.5, 18.0, 23.5, 15.2, color=TEAL, lw=1.4)

    _box(ax, 1.5, 9.6, 14.3, 5.4, "BM25", "精确术语", fc=SLATE_BG, ec=SLATE_BORDER, tc=NAVY, ts=11.0, ss=9.6)
    _box(ax, 17.7, 9.6, 14.3, 5.4, "bge-m3", "语义换说法", fc=SLATE_BG, ec=SLATE_BORDER, tc=NAVY, ts=11.0, ss=9.6)

    _arrow(ax, 8.6, 9.4, 14.0, 6.9, color=TEAL, lw=1.4)
    _arrow(ax, 24.8, 9.4, 19.4, 6.9, color=TEAL, lw=1.4)

    _box(
        ax,
        1.5,
        0.8,
        30.5,
        5.9,
        "RRF 融合 + 同节补 ≤2 邻块",
        "命中标题自动带回代码块",
        fc=TEAL,
        ec=TEAL,
        tc=WHITE,
        sc="#E4F4F1",
        ts=11.0,
        ss=9.6,
    )

    # Right column: Grounded provenance path (Untouched!)
    _box(
        ax,
        34.2,
        12.0,
        20.3,
        15.3,
        "溯源视图\n（原封不动）",
        "原文内容零改动\n内容哈希零变化\n精确锁定 L160",
        fc=SLATE_BG,
        ec=NAVY,
        tc=NAVY,
        sc=TEXT,
        lw=1.5,
        ts=11.4,
        ss=10.1,
    )
    _arrow(ax, 44.3, 11.8, 44.3, 6.9, color=NAVY, lw=1.5)
    _box(
        ax,
        34.2,
        0.8,
        20.3,
        5.9,
        "引用直达原文",
        "点击行号精准高亮",
        fc="#EAF0F6",
        ec=NAVY,
        tc=NAVY,
        sc=TEXT,
        ts=10.8,
        ss=9.5,
    )

    plt.tight_layout(pad=0.1)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor=WHITE)
    plt.close(fig)
    return out


def make_doc_scale_scatter(json_path: Path | None = None) -> Path:
    """Plot Scheme 2-B: Document Token Scale vs Accuracy (3-trial scatter + mean trend)."""
    import json

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    src = json_path or (ROOT / "docs" / "course" / "evidence" / "doc_scale_scatter_qwen3_8b.json")
    data = json.loads(src.read_text(encoding="utf-8"))
    tiers = data["tiers"]
    num_ctx = data["num_ctx"]

    out = OUT_DIR / "s02_doc_scale_scatter.png"
    fig, ax = plt.subplots(figsize=(6.85, 3.35), dpi=300)

    xs_mean = [t["mean_tok"] / 1000.0 for t in tiers]
    line_means = [t["line_mean_pct"] for t in tiers]
    full_means = [t["full_mean_pct"] for t in tiers]

    # Plot individual trial scatter points (3 runs per tier, subtle horizontal jitter for visibility)
    jitter = [-0.15, 0.0, 0.15]
    for t in tiers:
        xk = t["mean_tok"] / 1000.0
        for idx, tr in enumerate(t["trials"]):
            jx = xk + jitter[idx % len(jitter)]
            ax.scatter(jx, tr["line_rate"], color=NAVY, alpha=0.38, s=36, edgecolors="none", zorder=3)
            ax.scatter(jx, tr["full_rate"], color=TEAL, alpha=0.40, s=36, marker="s", edgecolors="none", zorder=3)

    # Plot 3-trial mean trend lines
    ax.plot(xs_mean, line_means, color=NAVY, lw=2.3, marker="o", markersize=6.8, label="精准行号命中率（3次均值）", zorder=5)
    ax.plot(xs_mean, full_means, color=TEAL, lw=2.5, marker="s", markersize=6.5, label="四项全合规率（3次均值）", zorder=6)

    # Reference line for our RAG system (100%)
    ax.axhline(100.0, color="#00796F", linestyle="--", linewidth=1.4, alpha=0.75, zorder=2)
    ax.text(xs_mean[-1], 103.0, "本系统（混合检索+坐标）：100%", ha="right", va="bottom", fontsize=9.8, fontweight="bold", color=TEAL)

    # Annotate mean values cleanly with crisp white halo (no collision with 100% dashed line!)
    halo = dict(facecolor=WHITE, edgecolor="none", pad=0.8, alpha=0.88)
    for xk, lm, fm in zip(xs_mean, line_means, full_means):
        top_off = 2.4 if lm >= 92 else 3.2
        ax.text(xk, lm + top_off, f"{lm:.0f}%", ha="center", va="bottom", fontsize=9.3, fontweight="bold", color=NAVY, bbox=halo, zorder=7)
        ax.text(xk, fm - 4.6, f"{fm:.0f}%", ha="center", va="top", fontsize=9.3, fontweight="bold", color=TEAL, bbox=halo, zorder=7)

    ax.set_ylim(0, 116)
    x_pad = max(0.7, (xs_mean[-1] - xs_mean[0]) * 0.08)
    ax.set_xlim(max(0.0, xs_mean[0] - x_pad), xs_mean[-1] + x_pad)
    ax.set_yticks([0, 20, 40, 60, 80, 100])
    ax.set_yticklabels(["0%", "20%", "40%", "60%", "80%", "100%"], fontsize=9.8, color=MUTED)
    ax.set_xlabel(f"塞入提示词的文档体量（千 tokens，固定窗口 {num_ctx:,} 不截断）", fontsize=10.2, fontweight="bold", color=TEXT, labelpad=6)
    ax.set_ylabel("25 题实测准确率", fontsize=10.2, fontweight="bold", color=TEXT, labelpad=6)
    ax.tick_params(axis="x", labelsize=9.8, colors=MUTED)
    ax.grid(axis="y", linestyle="--", alpha=0.35, color=SLATE_BORDER)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(SLATE_BORDER)
    ax.spines["bottom"].set_color(SLATE_BORDER)
    ax.legend(loc="lower left", frameon=True, facecolor=WHITE, edgecolor=SLATE_BORDER, fontsize=9.2)

    plt.tight_layout(pad=0.2)
    fig.savefig(out, dpi=300, bbox_inches="tight", facecolor=WHITE)
    plt.close(fig)
    return out


if __name__ == "__main__":
    p1 = make_arch_diagram()
    p2 = make_retrieval_anatomy()
    print("Generated:", p1, p2)
    if (ROOT / "docs" / "course" / "evidence" / "doc_scale_scatter_qwen3_8b.json").exists():
        p3 = make_doc_scale_scatter()
        print("Generated scatter:", p3)
