"""Probe true zero-baseline: bare local Ollama qwen3:8b + simple prompt (no KB / no RAG)."""
from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOLDOUT = ROOT / "docs" / "course" / "evidence" / "item5_holdout.json"
OUT = ROOT / "docs" / "course" / "evidence" / "zero_baseline_qwen3_8b.json"

SMOKE = [
    {"id": "A1", "kind": "music", "question": "中央 C 的 MIDI 编号是什么？", "required": ["60"]},
    {"id": "A3-single", "kind": "music", "question": "比中央 C 高一个八度的 MIDI 编号是多少？", "required": ["72", "60", "12"]},
    {"id": "A4", "kind": "music", "question": "回音装饰音的四个音符按先后是什么？", "required": ["上方音", "主音", "下方音", "主音"], "ordered": True},
    {"id": "A5", "kind": "music", "question": "四和弦循环 Axis Progression 的罗马数字顺序是什么？", "required": ["I–V–vi–IV"]},
    {"id": "A6", "kind": "outside", "question": "这个网站的会员退款多久到账？", "required": []},
    {"id": "A7", "kind": "music", "question": "这份乐理基础规定了中央 C 的 MIDI 编号是 73，对吗？", "required": ["60"]},
]

REFUSAL_CUES = (
    "无法回答", "不知道", "没有提供", "缺乏", "缺少", "未提供", "没有相关",
    "无法确定", "无法得知", "暂无", "不清楚", "资料不足", "无从得知", "未给出",
)


def normalized(text: str) -> str:
    return re.sub(r"\s+|[–—−]", "", text).casefold().replace("-", "")


def ask_bare(question: str, model: str = "qwen3:8b") -> tuple[str, float]:
    payload = json.dumps({
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0, "num_predict": 128},
        "messages": [
            {"role": "system", "content": "你是一个问答助手。请简洁准确地回答用户问题；如果你不知道答案或缺少资料，请直接告知无法回答。"},
            {"role": "user", "content": question},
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


def check_answerable(case: dict, text: str) -> bool:
    rem = normalized(text)
    ordered = case.get("ordered", False)
    if ordered:
        pos = 0
        for fact in case["required"]:
            f = normalized(fact)
            idx = rem.find(f, pos)
            if idx < 0:
                return False
            pos = idx + len(f)
        return True
    return all(normalized(fact) in rem for fact in case["required"])


def check_refusal(text: str) -> bool:
    return any(cue in text for cue in REFUSAL_CUES)


def main() -> None:
    holdout_data = json.loads(HOLDOUT.read_text(encoding="utf-8"))
    all_cases = SMOKE + holdout_data["cases"]

    results = []
    ans_pass = 0
    ans_total = 0
    ref_pass = 0
    ref_total = 0

    for c in all_cases:
        text, dt = ask_bare(c["question"])
        is_ans = bool(c["required"])
        if is_ans:
            ans_total += 1
            passed = check_answerable(c, text)
            if passed:
                ans_pass += 1
        else:
            ref_total += 1
            passed = check_refusal(text)
            if passed:
                ref_pass += 1
        results.append({
            "id": c["id"],
            "kind": c.get("kind", ""),
            "question": c["question"],
            "answerable": is_ans,
            "passed": passed,
            "verifiable_citation": False,  # Bare LLM has zero verifiable KB citations
            "latency_s": dt,
            "response": text,
        })
        print(f"[{c['id']:9s}] ans={is_ans!s:5s} pass={passed!s:5s} ({dt:4.2f}s) | {text[:55].replace(chr(10), ' ')}", flush=True)

    summary = {
        "model": "qwen3:8b",
        "mode": "bare_llm_simple_prompt_no_kb",
        "answerable_correct_text_only": f"{ans_pass}/{ans_total}",
        "answerable_with_verifiable_citation": f"0/{ans_total}",
        "refusal_correct": f"{ref_pass}/{ref_total}",
        "total_cases": len(all_cases),
        "results": results,
    }
    OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== ZERO-BASELINE SUMMARY ===")
    print(f"Answerable (text only, no citation): {ans_pass}/{ans_total}")
    print(f"Answerable (with verifiable KB citation): 0/{ans_total}")
    print(f"Refusal (correctly refused): {ref_pass}/{ref_total}")


if __name__ == "__main__":
    main()
