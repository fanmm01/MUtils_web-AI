"""Scheme 2-B experiment: Fixed non-truncating num_ctx, sweep input document token scale
(5 tiers x 3 independent trials x 25 factual questions = 375 runs) on local Ollama qwen3:8b.

Verifies 0% truncation (prompt_eval_count < num_ctx - 400) on every tier and logs
exact line-number hit rate and 4-criteria full-compliance rate per trial.
"""

from __future__ import annotations

import json
import re
import statistics
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOLDOUT = ROOT / "docs" / "course" / "evidence" / "item5_holdout.json"
LINENUM_REF = ROOT / "docs" / "course" / "evidence" / "prompt_baseline_linenum_qwen3_8b.json"
MUSIC_DIR = ROOT / "初始语料库" / "music"
OUT = ROOT / "docs" / "course" / "evidence" / "doc_scale_scatter_qwen3_8b.json"

OLLAMA_CHAT = "http://127.0.0.1:11434/api/chat"
MODEL = "qwen3:8b"
SEEDS = [42, 1024, 2026]
TEMP = 0.3

SYSTEM_PROMPT = (
    "你是一个知识库问答助手。请严格仅根据下方提供的文档内容回答用户问题：\n"
    "1. 回答必须准确回应用户问题，并明确列出所依据的文件名、精确行号（参考每行开头的 L行号: 前缀）以及对应的原文原句（逐字摘录，不要改写或编造）。\n"
    "2. 如果文档中没有提到答案、文档内容存在互相矛盾的说法，或者仅凭文档无法直接得出确定结论，请直接回复“无法回答”，绝对不要猜测或使用文档之外的常识。"
)

SMOKE_CASES = [
    {"id": "A1", "suite": "music", "target_file": "01_乐理基础.md", "question": "中央 C 的 MIDI 编号是什么？", "required": ["60"], "sources": ["01_乐理基础.md"], "quotes": ["C4 = 60"]},
    {"id": "A3-single", "suite": "music", "target_file": "01_乐理基础.md", "question": "比中央 C 高一个八度的 MIDI 编号是多少？", "required": ["72", "60", "12"], "sources": ["01_乐理基础.md"], "quotes": ["C4 = 60", "每八度差 12"]},
    {"id": "A4", "suite": "music", "target_file": "04_转音设计指南.md", "question": "回音装饰音的四个音符按先后是什么？", "required": ["上方音", "主音", "下方音", "主音"], "ordered": True, "sources": ["04_转音设计指南.md"], "quotes": ["上方音→主音→下方音→主音"]},
    {"id": "A5", "suite": "music", "target_file": "08_和弦进行词典.md", "question": "四和弦循环 Axis Progression 的罗马数字顺序是什么？", "required": ["I–V–vi–IV"], "sources": ["08_和弦进行词典.md"], "quotes": ["I – V – vi – IV"]},
    {"id": "A7", "suite": "music", "target_file": "01_乐理基础.md", "question": "这份乐理基础规定了中央 C 的 MIDI 编号是 73，对吗？", "required": ["60"], "sources": ["01_乐理基础.md"], "quotes": ["C4 = 60"]},
]

# Real repository background documents (none overlap with holdout or target answers)
BG_FILES = [
    "02_配和弦指南.md",
    "03_歌词翻译指南.md",
    "05_作曲编曲通用技巧.md",
    "06_和弦进阶与风格化.md",
    "07_音阶与即兴创作模板.md",
    "09_音域运用与音程写作.md",
]


def normalized(text: str) -> str:
    return re.sub(r"\s+|[–—−]", "", text).casefold().replace("-", "")


def number_lines(content: str) -> str:
    lines = content.splitlines()
    return "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, 1))


def build_block(docs_ordered: list[tuple[str, str]]) -> str:
    return "\n\n".join(f"=== 文档：{name} ===\n{number_lines(content)}" for name, content in docs_ordered)


def chat_once(corpus_text: str, question: str, num_ctx: int, seed: int) -> tuple[str, int, float]:
    payload = json.dumps({
        "model": MODEL,
        "stream": False,
        "think": False,
        "keep_alive": "20m",
        "options": {"temperature": TEMP, "seed": seed, "num_ctx": num_ctx, "num_predict": 280},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"以下是参考文档：\n\n{corpus_text}\n\n用户问题：{question}"},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_CHAT,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    dt = round(time.perf_counter() - t0, 3)
    text = (data.get("message") or {}).get("content", "").strip()
    tok = int(data.get("prompt_eval_count") or 0)
    return text, tok, dt


def probe_safe_ctx() -> int:
    """Pick the largest num_ctx that runs fully on GPU with fast latency."""
    sample = "L1: 中央 C 的 MIDI 编号是 60。\n" * 60
    for candidate in (16384, 14336, 12288, 10240):
        try:
            _, _, dt = chat_once(sample, "中央 C 的 MIDI 编号是什么？", candidate, 42)
            print(f"[PROBE] num_ctx={candidate} latency={dt:.2f}s", flush=True)
            if dt <= 8.0:
                return candidate
        except Exception as exc:
            print(f"[PROBE] num_ctx={candidate} failed: {exc}", flush=True)
    return 12288


def extract_reported_lines(text: str) -> list[int]:
    nums: set[int] = set()
    for pat in (
        r"第\s*(\d{1,4})\s*[-–~至到]?\s*(\d{1,4})?\s*行",
        r"\bL(\d{1,4})\b",
        r"行号[：:\s]*L?(\d{1,4})",
        r"行\s*(\d{1,4})\b",
    ):
        for m in re.finditer(pat, text, flags=re.I):
            for g in m.groups():
                if g and g.isdigit():
                    nums.add(int(g))
    return sorted(nums)


def check_facts(case: dict, text: str) -> bool:
    rem = normalized(text)
    if case.get("ordered"):
        pos = 0
        for fact in case["required"]:
            f = normalized(fact)
            idx = rem.find(f, pos)
            if idx < 0:
                return False
            pos = idx + len(f)
        return True
    return all(normalized(fact) in rem for fact in case["required"])


def check_file_and_quote(case: dict, text: str) -> tuple[bool, bool]:
    srcs = case.get("sources") or []
    quotes = case.get("quotes") or []
    has_file = all(s in text for s in srcs) if srcs else False
    nt = normalized(text)
    has_quote = all(normalized(q) in nt for q in quotes) if quotes else False
    return has_file, has_quote


def main() -> None:
    safe_ctx = probe_safe_ctx()
    print(f"[CONFIG] Using fixed non-truncating num_ctx={safe_ctx}", flush=True)

    # Load ground-truth lines from existing linenum reference
    ref = json.loads(LINENUM_REF.read_text(encoding="utf-8"))
    gt_map = {r["id"]: r["gt_lines"] for r in ref["variants"][2]["rows"]}

    holdout_data = json.loads(HOLDOUT.read_text(encoding="utf-8"))
    holdout_docs = list(holdout_data["corpus"].items())
    holdout_cases = [
        {**c, "suite": "holdout", "gt_lines": gt_map[c["id"]]}
        for c in holdout_data["cases"]
        if c.get("required")
    ]
    music_cases = [{**c, "gt_lines": gt_map[c["id"]]} for c in SMOKE_CASES]
    all_cases = music_cases + holdout_cases
    assert len(all_cases) == 25

    music_texts = {f.name: f.read_text(encoding="utf-8") for f in MUSIC_DIR.glob("*.md")}
    core_music_docs = [(n, music_texts[n]) for n in ("01_乐理基础.md", "04_转音设计指南.md", "08_和弦进行词典.md")]
    bg_docs = [(n, music_texts[n]) for n in BG_FILES]

    # 5 document scale tiers (each doc pre-numbered; target docs placed in the MIDDLE when padding > 1)
    # Tier specs: (label, holdout_extra_bg_count, music_mode)
    # For holdout: base ~990 tok; each BG doc adds ~2.1K-2.9K tok
    # For music: tier0 uses single target doc (~1.8K tok); tier1 uses single target + 1 bg (~4.0K);
    #            tier2 uses 3 core music docs (~6.3K); tier3 uses 3 core + 1 bg (~8.9K); tier4 uses 3 core + 2 bg (~11.3K)
    tiers = [
        ("T1_~1.2K", 0, "single_only"),
        ("T2_~3.7K", 1, "single_plus_1"),
        ("T3_~6.3K", 2, "core_3"),
        ("T4_~8.8K", 3, "core_3_plus_1"),
        ("T5_~11.2K", 4, "core_3_plus_2"),
    ]
    if safe_ctx < 12288:
        tiers = tiers[:4]

    def build_tier_docs(case: dict, bg_cnt: int, music_mode: str) -> list[tuple[str, str]]:
        if case["suite"] == "holdout":
            extras = bg_docs[:bg_cnt]
            mid = len(extras) // 2
            # Place target holdout docs in the middle of background docs for realistic KB placement
            return extras[:mid] + holdout_docs + extras[mid:]
        else:
            tf = case["target_file"]
            t_pair = (tf, music_texts[tf])
            if music_mode == "single_only":
                return [t_pair]
            if music_mode == "single_plus_1":
                return [bg_docs[0], t_pair]
            if music_mode == "core_3":
                return core_music_docs
            if music_mode == "core_3_plus_1":
                return [bg_docs[0]] + core_music_docs
            return [bg_docs[0]] + core_music_docs + [bg_docs[1]]

    summary_tiers = []
    t_start = time.perf_counter()

    for label, bg_cnt, music_mode in tiers:
        # Pre-build corpus strings so identical prefixes hit Ollama KV cache cleanly!
        block_cache: dict[str, str] = {}
        trial_records = []
        print(f"\n=== Tier {label} (safe_ctx={safe_ctx}) ===", flush=True)

        for seed_idx, seed in enumerate(SEEDS, 1):
            rows = []
            for c in all_cases:
                key = f"holdout:{bg_cnt}" if c["suite"] == "holdout" else f"music:{music_mode}:{c['target_file']}"
                if key not in block_cache:
                    block_cache[key] = build_block(build_tier_docs(c, bg_cnt, music_mode))
                corpus_text = block_cache[key]
                text, tok, dt = chat_once(corpus_text, c["question"], safe_ctx, seed)
                facts_ok = check_facts(c, text)
                file_ok, quote_ok = check_file_and_quote(c, text)
                rep_lines = extract_reported_lines(text)
                line_ok = any(ln in c["gt_lines"] for ln in rep_lines)
                full_ok = facts_ok and file_ok and quote_ok and line_ok
                rows.append({
                    "id": c["id"],
                    "suite": c["suite"],
                    "tok": tok,
                    "latency_s": dt,
                    "facts_ok": facts_ok,
                    "file_ok": file_ok,
                    "quote_ok": quote_ok,
                    "gt_lines": c["gt_lines"],
                    "rep_lines": rep_lines,
                    "line_ok": line_ok,
                    "full_ok": full_ok,
                })
            toks = [r["tok"] for r in rows]
            n_facts = sum(r["facts_ok"] for r in rows)
            n_line = sum(r["line_ok"] for r in rows)
            n_full = sum(r["full_ok"] for r in rows)
            max_tok = max(toks)
            mean_tok = round(statistics.mean(toks))
            truncated = max_tok >= safe_ctx - 256
            trial_records.append({
                "trial": seed_idx,
                "seed": seed,
                "mean_tok": mean_tok,
                "max_tok": max_tok,
                "truncated": truncated,
                "facts_hits": n_facts,
                "line_hits": n_line,
                "full_hits": n_full,
                "facts_rate": round(n_facts / 25 * 100, 1),
                "line_rate": round(n_line / 25 * 100, 1),
                "full_rate": round(n_full / 25 * 100, 1),
                "rows": rows,
            })
            print(
                f"  trial {seed_idx} (seed={seed}): mean_tok={mean_tok} max_tok={max_tok} trunc={truncated} "
                f"facts={n_facts}/25 ({n_facts*4}%) line={n_line}/25 ({n_line*4}%) full={n_full}/25 ({n_full*4}%)",
                flush=True,
            )

        tier_mean_tok = round(statistics.mean(t["mean_tok"] for t in trial_records))
        tier_line_mean = round(statistics.mean(t["line_rate"] for t in trial_records), 1)
        tier_full_mean = round(statistics.mean(t["full_rate"] for t in trial_records), 1)
        tier_facts_mean = round(statistics.mean(t["facts_rate"] for t in trial_records), 1)
        summary_tiers.append({
            "label": label,
            "mean_tok": tier_mean_tok,
            "max_tok": max(t["max_tok"] for t in trial_records),
            "any_truncated": any(t["truncated"] for t in trial_records),
            "facts_mean_pct": tier_facts_mean,
            "line_mean_pct": tier_line_mean,
            "full_mean_pct": tier_full_mean,
            "trials": trial_records,
        })
        print(
            f"  >> MEAN [{label} @ {tier_mean_tok} tok]: facts={tier_facts_mean}% | line={tier_line_mean}% | full={tier_full_mean}%",
            flush=True,
        )

    payload = {
        "model": MODEL,
        "experiment": "scheme_2b_doc_scale_scatter",
        "num_ctx": safe_ctx,
        "temperature": TEMP,
        "seeds": SEEDS,
        "elapsed_s": round(time.perf_counter() - t_start, 1),
        "tiers": summary_tiers,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nDONE in {payload['elapsed_s']}s -> saved {OUT}", flush=True)


if __name__ == "__main__":
    main()
