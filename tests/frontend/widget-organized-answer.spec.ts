import { afterEach, expect, test, vi } from "vitest";
import { mount, type WidgetHandle } from "@qa/widget";
import type { Answer, AnswerEventV2, Citation, SourceEvidence, Turn } from "@qa/client";
import { createState, reduce, type WidgetState } from "../../WebWidget/src/state.js";
import { createWidgetView } from "../../WebWidget/src/view.js";
import { createFakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];
afterEach(() => {
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

function citation(index = 1): Citation {
  return {
    citation_id: `citation_${index}`, chunk_id: `immutable_chunk_${index}`,
    kb_id: "kb1", version_id: "version_pinned", revision_id: `revision_${index}`,
    revision_digest: `sha256:${"d".repeat(64)}`, content_hash: `sha256:${"c".repeat(64)}`,
    quote: index === 1 ? "办理需要15个工作日。<script>原文</script>" : "额外候选原文。",
    locator: { kind: "markdown_lines", start_line: index, end_line: index + 1 },
    detail_path: `/v1/answers/answer_1/citations/immutable_chunk_${index}`,
  };
}

function evidence(index = 1, selected = true): SourceEvidence {
  return {
    evidence_id: `evidence_${index}`, ref: index * 3, citation: citation(index),
    kb_name: "办事知识库", document_title: `办理说明 ${index}`, selected,
    selection_reason: selected ? "用于核验办理时间" : "未覆盖问题中的条件",
  };
}

function answer(patch: Partial<Answer> = {}): Answer {
  return {
    answer_id: "answer_1", session_id: "session_1", question: "需要多久？", status: "completed",
    text: "需要15个工作日。", answer_mode: "partial", coverage_note: "已覆盖时间，费用未找到依据。",
    trace_id: "trace_1", incomplete: false,
    answer_points: [{ point_id: "p1", text: "需要15个工作日。", citation_ids: ["immutable_chunk_1"], status: "verified" }],
    citations: [citation()], source_evidence: [evidence(), evidence(2, false)],
    ...patch,
  };
}

function pending(): WidgetState {
  let state = reduce(createState({}), { type: "submit/start", question: "需要多久？" });
  state = reduce(state, { type: "submit/accepted", answerId: "answer_1" });
  return state;
}

function event(name: AnswerEventV2["event"], data: unknown, seq: number): AnswerEventV2 {
  return {
    schema_version: 2, answer_id: "answer_1", session_id: "session_1", seq,
    timestamp: "2026-11-11T00:00:00Z", scope_revision: 1, inference_revision: 1,
    binding_id: "binding_1", scope_id: "scope_1", event: name, data,
  } as AnswerEventV2;
}

function stream(state: WidgetState, name: AnswerEventV2["event"], data: unknown, seq: number): WidgetState {
  return reduce(state, { type: "stream/event", event: event(name, data, seq) });
}

function historyTurn(snapshot: Answer): Turn {
  return {
    turn_id: "turn_1", answer_id: snapshot.answer_id, question: snapshot.question,
    terminal: snapshot.status, answer_text: snapshot.text, answer_points: snapshot.answer_points,
    source_evidence: snapshot.source_evidence, answer_mode: snapshot.answer_mode,
    coverage_note: snapshot.coverage_note, trace_id: snapshot.trace_id, incomplete: snapshot.incomplete,
  };
}

test("retrieval originals survive cancellation before any generated point", () => {
  const candidates = [evidence(1, false), evidence(2, false)];
  let state = stream(pending(), "retrieval.completed", { hit_count: 2, source_evidence: candidates }, 1);
  state = stream(state, "retrieval.completed", { hit_count: 2, source_evidence: candidates }, 1);
  expect(state.answer?.sources).toHaveLength(2);
  expect(state.answer?.citations).toHaveLength(2);
  expect(state.answer?.sentences).toEqual([]);
  expect(state.answer?.points).toEqual([]);
  state = stream(state, "answer.cancelled", { reason: "cancelled", incomplete: false }, 2);
  expect(state.history[0]?.status).toBe("cancelled");
  expect(state.history[0]?.sources).toHaveLength(2);
  const view = createWidgetView({ title: "测试", position: "bottom-right" }, document.body);
  view.renderAnswers(state.history, null);
  expect(view.messages.querySelectorAll(".qa-citations > li")).toHaveLength(2);
  expect(view.messages.textContent).toContain("检索原文（2）");
  expect(view.messages.textContent).toContain("回答已取消");
  expect(view.messages.textContent).not.toContain("已被整理采用");
  view.remove();
});

test("a refusal clears historical retrieval candidates and explains the reason", () => {
  let state = stream(pending(), "retrieval.completed", {
    hit_count: 1, source_evidence: [evidence(2, false)],
  }, 1);
  state = stream(state, "answer.refused", { reason: "conflicting_evidence" }, 2);
  expect(state.history[0]?.sources).toEqual([]);
  expect(state.history[0]?.citations).toEqual([]);
  const view = createWidgetView({ title: "测试", position: "bottom-right" }, document.body);
  view.renderAnswers(state.history, null);
  expect(view.messages.textContent).toContain("当前资料存在冲突");
  expect(view.messages.textContent).not.toContain("额外候选原文");
  view.remove();
});

test("provider failure explains retry without hiding an already verified point", () => {
  const state = stream(pending(), "answer.failed", {
    reason: "answer_execution_failed", incomplete: true,
    answer: answer({ status: "failed", error_code: "PROVIDER_UNAVAILABLE", incomplete: true }),
  }, 1);
  const view = createWidgetView({ title: "测试", position: "bottom-right" }, document.body);
  view.renderAnswers(state.history, null);
  expect(view.messages.textContent).toContain("模型服务暂时不可用");
  expect(view.messages.textContent).toContain("请稍后重试");
  expect(view.messages.textContent).toContain("已保留中断前核验的内容");
  expect(view.messages.textContent).toContain("需要15个工作日");
  expect(view.messages.textContent).not.toContain("PROVIDER_UNAVAILABLE");
  view.remove();
});

test("final selection replaces retrieval candidates and stays authoritative on replay", () => {
  let state = stream(pending(), "retrieval.completed", {
    hit_count: 2, source_evidence: [evidence(1, false), evidence(2, false)],
  }, 1);
  state = stream(state, "answer.completed", { answer: answer() }, 2);
  expect(state.history[0]?.sources?.[0]?.selected).toBe(true);
  const replayed = stream(state, "retrieval.completed", {
    hit_count: 2, source_evidence: [evidence(1, false), evidence(2, false)],
  }, 1);
  expect(replayed).toBe(state);
  expect(replayed.history[0]?.sources?.[0]?.selected).toBe(true);
});

test("legacy retrieval events without source snapshots remain readable", () => {
  const state = pending();
  expect(stream(state, "retrieval.completed", { hit_count: 2 }, 1)).toBe(state);
});

test("source_only completes without a delta and renders all originals with an empty AI body", () => {
  const snapshot = answer({ text: "", answer_mode: "source_only", answer_points: [], citations: [] });
  const state = stream(pending(), "answer.completed", { answer: snapshot }, 1);
  expect(state.answer).toBeNull();
  expect(state.submitting).toBe(false);
  expect(state.history[0]?.sentences).toEqual([]);
  expect(state.history[0]?.points).toEqual([]);
  expect(state.history[0]?.sources).toHaveLength(2);
  const view = createWidgetView({ title: "测试", position: "bottom-right" }, document.body);
  view.renderAnswers(state.history, null);
  expect(view.messages.textContent).toContain("AI 整理");
  expect(view.messages.textContent).toContain("仅提供检索原文");
  expect(view.messages.textContent).toContain("检索原文（2）");
  expect(view.messages.textContent).toContain("额外候选原文");
  expect(view.messages.textContent).toContain("已选资料（尚无通过的整理引用）");
  expect(view.messages.textContent).not.toContain("已被整理采用");
  expect(view.messages.textContent).toContain(snapshot.coverage_note);
  expect(view.messages.querySelectorAll(".qa-answer-points li")).toHaveLength(0);
  expect(view.messages.querySelector<HTMLDetailsElement>("details")?.open).toBe(false);
  expect(view.messages.querySelectorAll("script")).toHaveLength(0);
  view.remove();
});

test("an authoritative source_only snapshot clears an earlier streamed prefix", () => {
  let state = stream(pending(), "answer.delta", {
    sentence_id: "s1", point_id: "p1", text: "过时前缀", citation_ids: ["immutable_chunk_1"],
  }, 1);
  state = reduce(state, { type: "answer/received", answer: answer({ text: "", answer_mode: "source_only", answer_points: [] }) });
  expect(state.history[0]?.sentences).toEqual([]);
  expect(state.history[0]?.points).toEqual([]);
});

test("partial points use real chunk IDs and display selected and candidate originals safely", () => {
  const snapshot = answer({ answer_points: [{ point_id: "p1", text: "<img src=x onerror=alert(1)>15天", citation_ids: ["immutable_chunk_1", "immutable_chunk_1"], status: "verified" }] });
  const state = reduce(pending(), { type: "answer/received", answer: snapshot });
  const view = createWidgetView({ title: "测试", position: "bottom-right" }, document.body);
  view.renderAnswers(state.history, null);
  expect(view.messages.textContent).toContain("部分整理");
  expect(view.messages.textContent).toContain("已被整理采用");
  expect(view.messages.textContent).toContain("检索候选（未采用）");
  expect(view.messages.textContent).toContain("办理说明 2");
  expect(view.messages.textContent).toContain("version_pinned");
  expect(view.messages.textContent).toContain("第 2–3 行");
  expect(view.messages.querySelectorAll(".qa-answer-points [data-control=citation-jump]")).toHaveLength(1);
  expect(view.messages.querySelector(".qa-answer-points button")?.textContent).toBe("[3]");
  expect(view.messages.querySelectorAll("img, script")).toHaveLength(0);
  const marker = view.messages.querySelector<HTMLButtonElement>(".qa-answer-points button")!;
  view.setOpen(true);
  marker.focus();
  view.renderAnswers(state.history, null);
  expect(view.root.activeElement?.getAttribute("data-control")).toBe("citation-jump");
  view.remove();
});

test("each citation number immediately shows only its own original without expanding all candidates", () => {
  const snapshot = answer({ answer_points: [
    { point_id: "p1", text: "时间说明", citation_ids: ["immutable_chunk_1"], status: "verified" },
    { point_id: "p2", text: "补充说明", citation_ids: ["immutable_chunk_2"], status: "verified" },
  ] });
  const state = reduce(pending(), { type: "answer/received", answer: snapshot });
  const view = createWidgetView({ title: "测试", position: "bottom-right" }, document.body);
  view.renderAnswers(state.history, null);
  const allCandidates = view.messages.querySelector<HTMLDetailsElement>(".qa-citation-box")!;
  expect(allCandidates.open).toBe(false);
  const points = view.messages.querySelectorAll(".qa-answer-points > li");
  expect(points).toHaveLength(2);
  for (const [index, item] of [...points].entries()) {
    const marker = item.querySelector<HTMLButtonElement>("[data-control=citation-jump]")!;
    const quote = item.querySelector<HTMLElement>(".qa-point-source-quote")!;
    expect(marker.nextElementSibling).toBe(quote);
    expect(quote.textContent).toBe(citation(index + 1).quote);
    expect(quote.closest("details")).toBeNull();
    expect(quote.hasAttribute("hidden")).toBe(false);
  }
  expect(points[0]?.textContent).not.toContain(citation(2).quote);
  expect(view.messages.querySelectorAll("script")).toHaveLength(0);
  view.remove();
});

test("citation location is a pinned reader link with a hover context preview", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("预览");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const getCitation = vi.fn(async () => ({
    citation: citation(1),
    kb_name: "预览库",
    document_title: "办理说明",
    document_path: "/v1/answers/answer_1/citations/citation_1/document",
    document_markdown_path: (
      "/v1/answers/answer_1/citations/citation_1/document?format=markdown"
    ),
    context: {
      projection_version: "reading-v1",
      status: "mapped",
      basis: "fixed-revision-normalized-text",
      message: "",
      reading_format: "text",
      cited_ranges: [[1, 1]],
      windows: [{
        start_line: 1,
        end_line: 2,
        cited_ranges: [[1, 1]],
        lines: [
          { line: 1, text: citation(1).quote, cited: true },
          { line: 2, text: "下一行", cited: false },
        ],
      }],
      total_lines: 2,
      truncated: false,
    },
  }));
  const client = {
    ...fake.client,
    getHistory: async () => [],
    submitAnswer: async () => ({ answer: answer(), handle: null }),
    getCitation,
    getCitationDocumentUrl: (answerId: string, citationId: string) =>
      `http://api.test/v1/answers/${answerId}/citations/${citationId}/document#citation`,
    getCitationMarkdownUrl: (answerId: string, citationId: string) =>
      `http://api.test/v1/answers/${answerId}/citations/${citationId}/document?format=markdown`,
  };
  const handle = mount({ client: client as never, showInferenceSelector: false, showKnowledgeSelector: false });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")!.shadowRoot!;
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea")!;
  input.value = "需要多久？";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  const location = await vi.waitFor(() => {
    const link = shadow.querySelector<HTMLAnchorElement>(".qa-point-source .qa-citation-location");
    expect(link).not.toBeNull();
    return link!;
  });
  expect(location.href).toBe(
    "http://api.test/v1/answers/answer_1/citations/citation_1/document#citation",
  );
  expect(location.target).toBe("_blank");
  expect(location.rel).toBe("noopener noreferrer");
  expect(location.href).not.toContain("token");
  // The verified original still sits immediately after the numeric marker.
  const marker = shadow.querySelector<HTMLButtonElement>(".qa-point-source [data-control=citation-jump]")!;
  expect(marker.nextElementSibling?.classList.contains("qa-point-source-quote")).toBe(true);

  location.dispatchEvent(new PointerEvent("pointerover", { bubbles: true }));
  await vi.waitFor(() => expect(getCitation).toHaveBeenCalled());
  await vi.waitFor(() =>
    expect(shadow.querySelector(".qa-hover-preview")?.textContent).toContain(citation(1).quote),
  );
  expect(shadow.querySelector(".qa-hover-preview .cited")).not.toBeNull();
});

test("replayed deltas, final snapshots and history never duplicate points or original sources", () => {
  let state = stream(pending(), "citation.ready", { citation: citation() }, 1);
  const first = { sentence_id: "s1", point_id: "p1", text: "相同文字", citation_ids: ["immutable_chunk_1"] };
  state = stream(state, "answer.delta", first, 2);
  state = stream(state, "answer.delta", first, 2);
  state = stream(state, "answer.delta", first, 3);
  // Equal text with a distinct identity is a separate verified point.
  state = stream(state, "answer.delta", { ...first, sentence_id: "s2", point_id: "p2" }, 4);
  expect(state.answer?.sentences).toEqual(["相同文字", "相同文字"]);
  expect(state.answer?.points).toHaveLength(2);
  const snapshot = answer({ text: "相同文字相同文字", answer_points: state.answer?.points,
    source_evidence: [evidence(), evidence(), evidence(2, false)] });
  state = stream(state, "answer.completed", { answer: snapshot }, 5);
  state = stream(state, "answer.completed", { answer: snapshot }, 5);
  state = stream(state, "answer.delta", first, 2);
  state = reduce(state, { type: "history/loaded", turns: [historyTurn(snapshot), historyTurn(snapshot)] });
  expect(state.history).toHaveLength(1);
  expect(state.history[0]?.sentences).toEqual(["相同文字相同文字"]);
  expect(state.history[0]?.points).toHaveLength(2);
  expect(state.history[0]?.sources).toHaveLength(2);
  expect(state.history[0]?.citations).toHaveLength(2);
});

test("history reload restores structured source_only and partial answers with provenance", () => {
  for (const snapshot of [answer(), answer({ text: "", answer_mode: "source_only", answer_points: [], incomplete: true })]) {
    const loaded = reduce(createState({}), { type: "history/loaded", turns: [historyTurn(snapshot)] });
    const turn = loaded.history[0]!;
    expect(turn.answerMode).toBe(snapshot.answer_mode);
    expect(turn.points).toEqual(snapshot.answer_points);
    expect(turn.sources).toHaveLength(2);
    expect(turn.citations[0]?.chunk_id).toBe("immutable_chunk_1");
    expect(turn.citations[1]?.revision_id).toBe("revision_2");
    expect(turn.coverageNote).toBe(snapshot.coverage_note);
    expect(turn.traceId).toBe(snapshot.trace_id);
    expect(turn.incomplete).toBe(snapshot.incomplete);
  }
});

test.each(["answer.failed", "answer.cancelled"] as const)("%s keeps the server verified snapshot after interruption", (terminal) => {
  const snapshot = answer({ status: terminal === "answer.failed" ? "failed" : "cancelled", incomplete: true });
  const state = stream(pending(), terminal, { answer: snapshot, reason: "provider_timeout", incomplete: true }, 1);
  expect(state.history[0]?.sentences).toEqual([snapshot.text]);
  expect(state.history[0]?.points).toEqual(snapshot.answer_points);
  expect(state.history[0]?.sources).toHaveLength(2);
  expect(state.history[0]?.incomplete).toBe(true);
});

test("late history cannot replace a local final's verified points or coverage", () => {
  const final = answer();
  let state = reduce(pending(), { type: "answer/received", answer: final });
  state = reduce(state, { type: "history/loaded", turns: [historyTurn(answer({
    answer_points: [{ point_id: "old", text: "旧快照", citation_ids: ["immutable_chunk_1"], status: "verified" }],
    coverage_note: "旧覆盖说明", source_evidence: [evidence()],
  }))] });
  expect(state.history[0]?.points).toEqual(final.answer_points);
  expect(state.history[0]?.sources).toHaveLength(2);
  expect(state.history[0]?.coverageNote).toBe(final.coverage_note);
});

test("history enrichment preserves loaded details and feedback", () => {
  let state = reduce(pending(), { type: "answer/received", answer: answer() });
  state = reduce(state, { type: "feedback/sent", answerId: "answer_1", rating: "like", feedbackId: "f1" });
  state = reduce(state, { type: "citation/loaded", answerId: "answer_1", citationId: "citation_1",
    detail: { citation: citation(), kb_name: "已读取知识库", document_title: "已读取文档" } });
  state = reduce(state, { type: "history/loaded", turns: [historyTurn(answer())] });
  expect(state.history).toHaveLength(1);
  expect(state.history[0]?.feedback?.feedbackId).toBe("f1");
  expect(state.history[0]?.citations[0]?.detail?.kb_name).toBe("已读取知识库");
});

test("controller jumps to the matching original and fetches candidate details with the real chunk ID", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("展示知识库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const getCitation = vi.fn(async () => ({ citation: citation(2), kb_name: "候选库", document_title: "候选详情" }));
  const client = { ...fake.client,
    getHistory: async () => [],
    submitAnswer: async () => ({ answer: answer(), handle: null }),
    getCitation,
  };
  const handle = mount({ client: client as never, showInferenceSelector: false, showKnowledgeSelector: false });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")!.shadowRoot!;
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea")!;
  input.value = "需要多久？";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  const marker = await vi.waitFor(() => {
    const marker = shadow.querySelector<HTMLButtonElement>("[data-control=citation-jump]");
    expect(marker).not.toBeNull();
    return marker!;
  });
  shadow.querySelector<HTMLDetailsElement>(".qa-citation-box")!.open = false;
  marker.click();
  expect(shadow.querySelector<HTMLDetailsElement>(".qa-citation-box")?.open).toBe(false);
  expect(shadow.activeElement?.classList.contains("qa-point-source")).toBe(true);
  expect(shadow.activeElement?.getAttribute("data-citation-id")).toBe("citation_1");
  expect(getCitation).not.toHaveBeenCalled();
  const candidate = shadow.querySelector<HTMLButtonElement>(
    '.qa-citations li[data-citation-id="citation_2"] [data-control="citation"]',
  )!;
  candidate.click();
  await vi.waitFor(() => expect(getCitation).toHaveBeenCalledWith("answer_1", "immutable_chunk_2", expect.anything()));
  await vi.waitFor(() => expect(shadow.textContent).toContain("候选详情"));
});

test("controller reconnect resumes after the last event without repeating points or originals", async () => {
  const fake = createFakeApi();
  const snapshot = answer();
  const requests: Array<Record<string, string> | undefined> = [];
  const client = { ...fake.client,
    getHistory: async () => [],
    submitAnswer: async () => ({ answer: null, handle: { answer_id: "answer_1" } }),
    async stream(_path: string, options?: { headers?: Record<string, string> }) {
      requests.push(options?.headers);
      const prefix = [event("citation.ready", { citation: citation() }, 1), event("answer.delta", {
        sentence_id: "s1", point_id: "p1", text: snapshot.text, citation_ids: ["immutable_chunk_1"],
      }, 2)];
      const events = requests.length === 1 ? prefix : [...prefix, event("answer.completed", { answer: snapshot }, 3)];
      const frames = events.map((entry) => `id: ${entry.seq}\ndata: ${JSON.stringify(entry)}\n\n`).join("");
      return new Response(new TextEncoder().encode(frames), { headers: { "content-type": "text/event-stream" } });
    },
  };
  const handle = mount({ client: client as never, showInferenceSelector: false, showKnowledgeSelector: false });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")!.shadowRoot!;
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea")!;
  input.value = "需要多久？";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(shadow.querySelectorAll(".qa-citations > li")).toHaveLength(2), { timeout: 8_000 });
  expect(requests).toHaveLength(2);
  expect(requests[1]?.["Last-Event-ID"]).toBe("2");
  expect(shadow.querySelectorAll(".qa-turn")).toHaveLength(1);
  expect(shadow.querySelectorAll(".qa-answer-points > li")).toHaveLength(1);
  expect(shadow.querySelector(".qa-answer-point-text")?.textContent).toBe("需要15个工作日。");
  expect(shadow.querySelector(".qa-point-source-quote")?.textContent).toBe(citation().quote);
}, 10_000);

test("legacy answers still display their text and references", () => {
  const state = reduce(pending(), { type: "answer/received", answer: answer({ answer_mode: null,
    answer_points: [], source_evidence: [], text: "旧式正文", coverage_note: "" }) });
  const view = createWidgetView({ title: "测试", position: "bottom-right" }, document.body);
  view.renderAnswers(state.history, null);
  expect(view.messages.textContent).toContain("旧式正文");
  expect(view.messages.textContent).toContain("引用（1）");
  expect(view.messages.querySelector(".qa-citations blockquote")?.textContent).toContain("15个工作日");
  view.remove();
});


test("admin retrieval diagnostics show saved channel scores and keep old entries readable", () => {
  const state = stream(pending(), "retrieval.completed", {
    hit_count: 2,
    source_evidence: [{
      ...evidence(1),
      retrieval_score: 0.625,
      retrieval_sources: ["keyword", "dense"],
      channel_scores: { keyword: 2.25, dense: 0.85, rerank: 0.625 },
    }, evidence(2, false)],
  }, 1);
  const view = createWidgetView({
    title: "试问", position: "bottom-right", showRetrievalDiagnostics: true,
  }, document.body);
  view.renderAnswers([], state.answer);
  const sources = [...view.messages.querySelectorAll(".qa-citations > li")];
  expect(sources[0]?.textContent).toContain(
    "检索得分 0.6250 · BM25 2.2500 · Dense 0.8500 · Rerank 0.6250",
  );
  expect(sources[1]?.textContent).not.toContain("检索得分");
  expect(sources[1]?.textContent).toContain("额外候选原文");
  view.remove();
});
