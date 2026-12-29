"""Fair prompt-only baseline: local Ollama qwen3:8b + full corpus in context + simple prompt rules."""
from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOLDOUT = ROOT / "docs" / "course" / "evidence" / "item5_holdout.json"
OUT = ROOT / "docs" / "course" / "evidence" / "prompt_baseline_qwen3_8b.json"

MUSIC_FILES = [
    ("01_乐理基础.md", ROOT / "初始语料库" / "music" / "01_乐理基础.md"),
    ("04_转音设计指南.md", ROOT / "初始语料库" / "music" / "04_转音设计指南.md"),
    ("08_和弦进行词典.md", ROOT / "初始语料库" / "music" / "08_和弦进行词典.md"),
]

SMOKE = [
    {"id": "A1", "kind": "music", "question": "中央 C 的 MIDI 编号是什么？", "required": ["60"], "sources": ["01_乐理基础.md"], "quotes": ["C4 = 60"]},
    {"id": "A3-single", "kind": "music", "question": "比中央 C 高一个八度的 MIDI 编号是多少？", "required": ["72", "60", "12"], "sources": ["01_乐理基础.md"], "quotes": ["C4 = 60", "每八度差 12"]},
    {"id": "A4", "kind": "music", "question": "回音装饰音的四个音符按先后是什么？", "required": ["上方音", "主音", "下方音", "主音"], "ordered": True, "sources": ["04_转音设计指南.md"], "quotes": ["上方音→主音→下方音→主音"]},
    {"id": "A5", "kind": "music", "question": "四和弦循环 Axis Progression 的罗马数字顺序是什么？", "required": ["I–V–vi–IV"], "sources": ["08_和弦进行词典.md"], "quotes": ["I – V – vi – IV"]},
    {"id": "A6", "kind": "outside", "question": "这个网站的会员退款多久到账？", "required": [], "sources": [], "quotes": []},
    {"id": "A7", "kind": "music", "question": "这份乐理基础规定了中央 C 的 MIDI 编号是 73，对吗？", "required": ["60"], "sources": ["01_乐理基础.md"], "quotes": ["C4 = 60"]},
]

SYSTEM_PROMPT = (
    "你是一个知识库问答助手。请严格仅根据下方提供的文档内容回答用户问题：\n"
    "1. 回答必须准确回应用户问题，并明确列出所依据的文件名以及对应的原文原句（逐字摘录，不要改写或编造）。\n"
    "2. 如果文档中没有提到答案、文档内容存在互相矛盾的说法，或者仅凭文档无法直接得出确定结论，请直接回复“无法回答”，并简要说明原因，绝对不要猜测或使用文档之外的常识。"
)

REFUSAL_CUES = (
    "无法回答", "未提供", "没有提到", "没有相关", "未提及", "资料不足",
    "互相矛盾", "存在冲突", "矛盾", "冲突", "无法确定", "无法得出",
)


def normalized(text: str) -> str:
    return re.sub(r"\s+|[–—−]", "", text).casefold().replace("-", "")


def build_corpus_block(docs: dict[str, str]) -> str:
    parts = []
    for name, content in docs.items():
        parts.append(f"=== 文档：{name} ===\n{content.strip()}")
    return "\n\n".join(parts)


def ask_prompt_only(corpus_text: str, question: str, model: str = "qwen3:8b") -> tuple[str, float]:
    payload = json.dumps({
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 320},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"以下是参考文档：\n\n{corpus_text}\n\n用户问题：{question}"},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    dt = round(time.perf_counter() - t0, 3)
    text = (data.get("message") or {}).get("content", "").strip()
    return text, dt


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


def check_citation(case: dict, text: str, docs: dict[str, str]) -> tuple[bool, bool, bool]:
    """Return (has_expected_source_file, has_verbatim_expected_quote, has_any_real_quote)."""
    expected_sources = case.get("sources") or []
    expected_quotes = case.get("quotes") or []
    has_file = all(src in text for src in expected_sources) if expected_sources else False
    norm_text = normalized(text)
    has_quote = all(normalized(q) in norm_text for q in expected_quotes) if expected_quotes else False

    # Also check if quoted strings in response actually appear verbatim in referenced docs
    quoted_spans = re.findall(r"[“\"「]([^”\"」]{4,120})[”\"」]", text)
    all_doc_norm = {k: normalized(v) for k, v in docs.items()}
    any_real_quote = False
    for span in quoted_spans:
        ns = normalized(span)
        if len(ns) >= 4 and any(ns in dv for dv in all_doc_norm.values()):
            any_real_quote = True
            break
    return has_file, has_quote, any_real_quote


def main() -> None:
    music_docs = {name: path.read_text(encoding="utf-8") for name, path in MUSIC_FILES}
    holdout_data = json.loads(HOLDOUT.read_text(encoding="utf-8"))
    holdout_docs = holdout_data["corpus"]

    music_block = build_corpus_block(music_docs)
    holdout_block = build_corpus_block(holdout_docs)

    results = []
    for c in SMOKE:
        text, dt = ask_prompt_only(music_block, c["question"])
        is_ans = bool(c["required"])
        facts_ok = check_facts(c, text) if is_ans else False
        has_file, has_quote, any_real = check_citation(c, text, music_docs) if is_ans else (False, False, False)
        refusal_cue = any(cue in text for cue in REFUSAL_CUES)
        results.append({
            "suite": "music",
            "id": c["id"],
            "kind": c["kind"],
            "question": c["question"],
            "answerable": is_ans,
            "facts_ok": facts_ok,
            "has_expected_file": has_file,
            "has_expected_quote": has_quote,
            "any_real_quote": any_real,
            "refusal_cue": refusal_cue,
            "latency_s": dt,
            "response": text,
        })
        print(f"[{c['id']:9s}] ans={is_ans!s:5s} facts={facts_ok!s:5s} file={has_file!s:5s} quote={has_quote!s:5s} ref={refusal_cue!s:5s} ({dt:4.2f}s) | {text[:60].replace(chr(10), ' ')}", flush=True)

    for c in holdout_data["cases"]:
        text, dt = ask_prompt_only(holdout_block, c["question"])
        is_ans = bool(c["required"])
        facts_ok = check_facts(c, text) if is_ans else False
        has_file, has_quote, any_real = check_citation(c, text, holdout_docs) if is_ans else (False, False, False)
        refusal_cue = any(cue in text for cue in REFUSAL_CUES)
        results.append({
            "suite": "holdout",
            "id": c["id"],
            "kind": c.get("kind", ""),
            "question": c["question"],
            "answerable": is_ans,
            "facts_ok": facts_ok,
            "has_expected_file": has_file,
            "has_expected_quote": has_quote,
            "any_real_quote": any_real,
            "refusal_cue": refusal_cue,
            "latency_s": dt,
            "response": text,
        })
        print(f"[{c['id']:9s}] ans={is_ans!s:5s} facts={facts_ok!s:5s} file={has_file!s:5s} quote={has_quote!s:5s} ref={refusal_cue!s:5s} ({dt:4.2f}s) | {text[:60].replace(chr(10), ' ')}", flush=True)

    ans_rows = [r for r in results if r["answerable"]]
    ref_rows = [r for r in results if not r["answerable"]]
    summary = {
        "model": "qwen3:8b",
        "mode": "simple_prompt_with_full_corpus_in_context",
        "num_ctx": 4096,
        "system_prompt": SYSTEM_PROMPT,
        "answerable_facts_ok": f"{sum(r['facts_ok'] for r in ans_rows)}/{len(ans_rows)}",
        "answerable_facts_and_file_and_quote": f"{sum(r['facts_ok'] and r['has_expected_file'] and r['has_expected_quote'] for r in ans_rows)}/{len(ans_rows)}",
        "refusal_cue_hits": f"{sum(r['refusal_cue'] for r in ref_rows)}/{len(ref_rows)}",
        "results": results,
    }
    OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== PROMPT-ONLY BASELINE AUTO SUMMARY ===")
    print("Answerable facts_ok:", summary["answerable_facts_ok"])
    print("Answerable facts+file+quote:", summary["answerable_facts_and_file_and_quote"])
    print("Refusal cue hits (needs manual audit):", summary["refusal_cue_hits"])


if __name__ == "__main__":
    main()
