import { expect, test } from "vitest";
import { QAError } from "@qa/client";
import {
  canSubmit,
  createState,
  describeError,
  describeLocator,
  reduce,
  type WidgetState,
} from "../../WebWidget/src/state.js";

const BASE = withAnswer(createState({}));

function withAnswer(state: WidgetState, patch: Partial<WidgetState> = {}): WidgetState {
  return {
    ...state,
    sessionId: "session_1",
    scopeRevision: 1,
    answer: {
      answerId: "answer_1",
      sessionId: "session_1",
      question: "第一问",
      sentences: ["完成"],
      citations: [],
      status: "pending",
      refusalReason: null,
      errorCode: null,
      incomplete: false,
      scope: [],
      inference: null,
      feedback: null,
      feedbackPending: false,
      feedbackKey: null,
      feedbackRating: null,
    },
    ...patch,
  };
}

function ev(event: Record<string, unknown>): any {
  return {
    schema_version: 2,
    answer_id: "answer_1",
    session_id: "session_1",
    seq: 1,
    ...event,
  } as any;
}

function citationFixture(overrides: Record<string, unknown> = {}) {
  return {
    citation_id: "cit1",
    chunk_id: "chunk1",
    kb_id: "kb1",
    version_id: "ver1",
    revision_id: "rev1",
    revision_digest: "sha256:" + "d".repeat(64),
    quote: "引用片段",
    content_hash: "sha256:" + "c".repeat(64),
    locator: { kind: "markdown_lines", start_line: 1, end_line: 2 },
    ...overrides,
  } as any;
}

test("submit/session and submit/accepted update the pending turn, or just the session", () => {
  const pending = withAnswer(createState({}));
  expect(reduce(pending, { type: "submit/session", sessionId: "session_9" }).answer?.sessionId).toBe("session_9");
  const withoutAnswer = reduce(createState({}), { type: "submit/session", sessionId: "session_9" });
  expect(withoutAnswer.sessionId).toBe("session_9");
  expect(withoutAnswer.answer).toBeNull();
  expect(reduce(pending, { type: "submit/accepted", answerId: "answer_2" }).answer?.answerId).toBe("answer_2");
  expect(reduce(createState({}), { type: "submit/accepted", answerId: "answer_2" }).answer).toBeNull();
});

test("stream events for unknown answers are ignored and unknown event types change nothing visible", () => {
  const idle = createState({});
  expect(reduce(idle, { type: "stream/event", event: ev({ event: "answer.delta", data: { text: "x" } }) })).toBe(idle);
  const pending = withAnswer(createState({}));
  const unknown = reduce(pending, { type: "stream/event", event: ev({ event: "answer.accepted", data: {} }) });
  expect(unknown.answer?.status).toBe("pending");
  expect(unknown.answer?.sentences).toEqual(pending.answer?.sentences);
  expect(unknown.submitting).toBe(pending.submitting);
});

test("a recovered delta clears an earlier transient stream error", () => {
  const failed = reduce(BASE, {
    type: "request/failed",
    error: { title: "读取失败", message: "网络中断", notImplemented: false },
  });
  expect(failed.error).not.toBeNull();
  const recovered = reduce(failed, {
    type: "stream/event",
    event: ev({ event: "answer.delta", data: { text: "继续" } }),
  });
  expect(recovered.error).toBeNull();
  const stillFailed = reduce(failed, {
    type: "stream/event",
    event: ev({ event: "citation.ready", data: { citation: citationFixture() } }),
  });
  expect(stillFailed.error).not.toBeNull();
});

test("stream/ended ignores an unknown answer and fails a pending turn", () => {
  const idle = createState({});
  expect(reduce(idle, { type: "stream/ended", answerId: "answer_missing" })).toBe(idle);
  const ended = reduce(BASE, { type: "stream/ended", answerId: "answer_1" });
  expect(ended.answer).toBeNull();
  expect(ended.history.at(-1)?.status).toBe("failed");
});

test("answer/received ignores pending or mismatched answers and maps finals", () => {
  const pending = withAnswer(createState({}));
  expect(reduce(pending, { type: "answer/received", answer: { answer_id: "other" } as never })).toBe(pending);
  expect(reduce(pending, { type: "answer/received", answer: { answer_id: "answer_1", status: "pending" } as never })).toBe(pending);
  const final = reduce(pending, {
    type: "answer/received",
    answer: {
      answer_id: "answer_1",
      session_id: "session_1",
      question: "第一问",
      status: "completed",
      text: "完整答案",
      citations: [citationFixture()],
      resolved_scope: { targets: [{ kb_id: "kb1", version_id: "ver1" }] },
      binding: { profile_revision: "r2", roles: [{ role: "generator", identity: { exact_tag: "qwen3:8b" } }] },
      refusal_reason: null,
      error_code: null,
    } as never,
  });
  expect(final.answer).toBeNull();
  const turn = final.history.at(-1);
  expect(turn?.sentences.join("")).toBe("完整答案");
  expect(turn?.scope).toEqual([{ kb_id: "kb1", version_id: "ver1" }]);
  expect(turn?.inference?.roles).toEqual(["generator: qwen3:8b"]);
  expect(turn?.citations).toHaveLength(1);
});

test("citation events target one citation and ignore the rest", () => {
  const citation = citationFixture();
  const withCitation = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "citation.ready", data: { citation } }),
  });
  expect(withCitation.answer?.citations).toHaveLength(1);
  // A second identical citation is not duplicated.
  expect(reduce(withCitation, {
    type: "stream/event",
    event: ev({ event: "citation.ready", data: { citation } }),
  }).answer?.citations).toHaveLength(1);
  const loading = reduce(withCitation, { type: "citation/loading", answerId: "answer_1", citationId: citation.citation_id });
  expect(loading.answer?.citations[0]?.detailLoading).toBe(true);
  const loaded = reduce(loading, {
    type: "citation/loaded",
    answerId: "answer_1",
    citationId: citation.citation_id,
    detail: { citation, kb_name: "库", document_title: "文档" } as never,
  });
  expect(loaded.answer?.citations[0]?.detailLoading).toBe(false);
  expect(loaded.answer?.citations[0]?.detail).not.toBeNull();
  const failed = reduce(loaded, {
    type: "citation/failed",
    answerId: "answer_1",
    citationId: citation.citation_id,
    message: "无权读取",
  });
  expect(failed.answer?.citations[0]?.detailError).toBe("无权读取");
});

test("feedback keeps a same-rating key and releases it after a rating change", () => {
  const loading = reduce(BASE, { type: "feedback/loading", answerId: "answer_1", key: "k1", rating: "like" });
  expect(loading.answer?.feedbackKey).toBe("k1");
  expect(loading.answer?.feedbackRating).toBe("like");
  expect(reduce(loading, { type: "feedback/failed", answerId: "answer_1", key: "k1", rating: "like" }).answer?.feedbackKey).toBe("k1");
  expect(reduce(loading, { type: "feedback/failed", answerId: "answer_1", key: "k1", rating: "dislike" }).answer?.feedbackKey).toBeNull();
  expect(reduce(loading, { type: "feedback/sent", answerId: "answer_1", rating: "like", feedbackId: "f1" }).answer?.feedback)
    .toEqual({ rating: "like", feedbackId: "f1" });
});

test("selection/incomplete carries a caller-provided explanation", () => {
  expect(reduce(createState({}), { type: "selection/incomplete", info: "范围或推理配置更新失败，未发送问题。" }).info)
    .toBe("范围或推理配置更新失败，未发送问题。");
  expect(reduce(createState({}), { type: "selection/incomplete" }).info).toContain("请先选择知识库");
});

test("send/blocked records the refusal as an error, not as info", () => {
  const blocked = reduce(BASE, {
    type: "send/blocked",
    error: { title: "未发送问题", message: "更新失败", notImplemented: false },
  });
  expect(blocked.error?.title).toBe("未发送问题");
  expect(blocked.info).toBeNull();
});

test("every locator kind is described for the citation meta line", () => {
  const kinds: Array<[Record<string, unknown>, string]> = [
    [{ kind: "pdf_page", page: 3 }, "第 3 页"],
    [{ kind: "pdf_page", page: null }, "PDF 页"],
    [{ kind: "markdown_lines", start_line: 4, end_line: 6 }, "第 4–6 行"],
    [{ kind: "text_lines", start_line: 2, end_line: 2 }, "第 2 行"],
    [{ kind: "text_lines" }, "行定位"],
    [{ kind: "word_paragraph", paragraph: 0 }, "第 1 段"],
    [{ kind: "word_paragraph", paragraph: 2 }, "第 3 段"],
    [{ kind: "word_paragraph", heading: "标题" }, "标题"],
    [{ kind: "word_paragraph" }, "Word 段落"],
    [{ kind: "word_table", table: 0 }, "Word 表格 1"],
    [{ kind: "word_table", paragraph: 1, heading: "参数" }, "参数 · 表格 2"],
    [{ kind: "word_table", heading: "表" }, "表"],
    [{ kind: "word_table" }, "Word 表格"],
    [{ kind: "excel_range", sheet: "S1", cell_range: "A1:B2" }, "S1 · A1:B2"],
    [{ kind: "excel_range" }, "Excel 区域"],
    [{ kind: "slide_page", page: 2 }, "第 2 页幻灯片"],
    [{ kind: "slide_page", heading: "概述" }, "概述"],
    [{ kind: "slide_page" }, "幻灯片"],
    [{ kind: "slide_table", page: 2, table: 0 }, "第 2 页幻灯片 · 表格 1"],
    [{ kind: "slide_table", heading: "参数表" }, "参数表"],
    [{ kind: "slide_table" }, "幻灯片表格"],
    [{ kind: "html_block", heading: "安装" }, "安装"],
    [{ kind: "html_block", paragraph: 0 }, "HTML 第 1 段"],
    [{ kind: "html_block" }, "HTML 正文"],
    [{ kind: "html_table", table: 1 }, "HTML 表格 2"],
    [{ kind: "html_table", heading: "配置表" }, "配置表"],
    [{ kind: "html_table" }, "HTML 表格"],
    [{ kind: "epub_section", page: 3, heading: "第三章" }, "第 3 章 · 第三章"],
    [{ kind: "epub_section", page: 1, paragraph: 2 }, "第 1 章 · 第 3 段"],
    [{ kind: "epub_section" }, "电子书章节"],
    [{ kind: "epub_table", page: 2, table: 0 }, "第 2 章 · 表格 1"],
    [{ kind: "epub_table", heading: "书内表" }, "书内表"],
    [{ kind: "epub_table" }, "电子书表格"],
    [{ kind: "help_topic", page: 4, heading: "命令行" }, "帮助主题 4 · 命令行"],
    [{ kind: "help_topic", page: 1, paragraph: 0 }, "帮助主题 1 · 第 1 段"],
    [{ kind: "help_topic" }, "帮助主题"],
    [{ kind: "help_table", page: 2, table: 1 }, "帮助主题 2 · 表格 2"],
    [{ kind: "help_table", heading: "帮助表" }, "帮助表"],
    [{ kind: "help_table" }, "帮助表格"],
    [{ kind: "qa_fields" }, "问答条目"],
    [{ kind: "unknown_kind", heading: "章" }, "章"],
    [{ kind: "unknown_kind" }, "原文位置"],
  ];
  for (const [locator, expected] of kinds) {
    const turn = reduce(BASE, {
      type: "stream/event",
      event: ev({ event: "citation.ready", data: { citation: citationFixture({ locator }) } }),
    });
    expect(turn.answer?.citations[0]?.locator).toBe(expected);
  }
});

test("describeLocator normalizes whitespace headings, suppresses synthetic table N, and keeps table headings", () => {
  const cases: Array<[Record<string, unknown>, string]> = [
    [{ kind: "word_paragraph", heading: "   " }, "Word 段落"],
    [{ kind: "word_paragraph", heading: "" }, "Word 段落"],
    [{ kind: "word_paragraph", heading: "  概述  " }, "概述"],
    [{ kind: "word_table", table: 0, heading: "table 1" }, "Word 表格 1"],
    [{ kind: "word_table", table: null, heading: "table 1" }, "Word 表格"],
    [{ kind: "word_table", table: 1, heading: "Table 2" }, "Word 表格 2"],
    [{ kind: "word_table", table: 0, heading: "  参数表  " }, "参数表 · 表格 1"],
    [{ kind: "html_table", table: 0, heading: "table 1" }, "HTML 表格 1"],
    [{ kind: "html_table", table: null, heading: "table 1" }, "HTML 表格"],
    [{ kind: "html_table", table: 1, heading: "配置项" }, "配置项 · 表格 2"],
    [{ kind: "slide_table", page: 2, table: 0, heading: "table 1" }, "第 2 页幻灯片 · 表格 1"],
    [{ kind: "slide_table", page: 2, table: null, heading: "table 1" }, "第 2 页幻灯片"],
    [{ kind: "slide_table", table: null, heading: "table 1" }, "幻灯片表格"],
    [{ kind: "slide_table", page: 2, table: 0, heading: "规格" }, "第 2 页幻灯片 · 表格 1 · 规格"],
    [{ kind: "slide_table", page: 2, heading: "附表" }, "第 2 页幻灯片 · 附表"],
    [{ kind: "epub_table", page: 3, table: 0, heading: "Table 1" }, "第 3 章 · 表格 1"],
    [{ kind: "epub_table", page: 3, table: null, heading: "table 1" }, "第 3 章"],
    [{ kind: "epub_table", table: null, heading: "table 1" }, "电子书表格"],
    [{ kind: "epub_table", page: 3, table: 1, heading: "索引表" }, "第 3 章 · 表格 2 · 索引表"],
    [{ kind: "epub_table", page: 3, heading: "目录表" }, "第 3 章 · 目录表"],
    [{ kind: "help_table", page: 4, table: 0, heading: "table 3" }, "帮助主题 4 · 表格 1"],
    [{ kind: "help_table", page: 4, table: null, heading: "table 1" }, "帮助主题 4"],
    [{ kind: "help_table", table: null, heading: "table 1" }, "帮助表格"],
    [{ kind: "help_table", page: 4, table: 0, heading: "错误码" }, "帮助主题 4 · 表格 1 · 错误码"],
    [{ kind: "help_table", page: 4, heading: "参数说明" }, "帮助主题 4 · 参数说明"],
    [{ kind: "qa_fields", heading: "   " }, "问答条目"],
    [{ kind: "unknown_kind", heading: "   " }, "原文位置"],
  ];
  for (const [locator, expected] of cases) {
    expect(describeLocator(locator as any)).toBe(expected);
  }
});

test("canSubmit is false while submitting, destroyed or blank", () => {
  expect(canSubmit(createState({}), "问题")).toBe(true);
  expect(canSubmit(createState({}), "   ")).toBe(false);
  expect(canSubmit(withAnswer(createState({}), { submitting: true }), "问题")).toBe(false);
  expect(canSubmit({ ...createState({}), destroyed: true }, "问题")).toBe(false);
});

test("describeError keeps the server code, request id and known status titles", () => {
  const withId = describeError(new QAError("CONFLICT", "conflict", 409, [], "req-9"));
  expect(withId.title).toBe("状态冲突");
  expect(withId.requestId).toBe("req-9");
  expect(describeError(new QAError("WEIRD", "huh", 599)).title).toBe("请求失败");
  expect(describeError(new QAError("FEATURE_NOT_IMPLEMENTED", "missing", 501)).title).toBe("尚未实现");
  expect(describeError(new DOMException("aborted", "AbortError")).title).toBe("请求已中止");
  expect(describeError(new TypeError("bad connection")).title).toBe("无法连接问答服务");
  expect(describeError("plain string").title).toBe("请求失败");
});

test("stream/ended keeps a non-current answer untouched", () => {
  const other = withAnswer(createState({}), {
    answer: { ...withAnswer(createState({})).answer!, answerId: "answer_other" },
  });
  const withHistory = {
    ...other,
    history: [{ ...withAnswer(createState({})).answer!, answerId: "answer_1", status: "pending" as const }],
  };
  const ended = reduce(withHistory, { type: "stream/ended", answerId: "answer_1" });
  // The current answer is untouched; only the history turn becomes a failure.
  expect(ended.answer?.answerId).toBe("answer_other");
  expect(ended.history.at(-1)?.status).toBe("failed");
});

test("answer/received keeps the prior citations' loaded detail", () => {
  const citation = citationFixture();
  const withDetail = reduce(
    reduce(BASE, { type: "stream/event", event: ev({ event: "citation.ready", data: { citation } }) }),
    {
      type: "citation/loaded",
      answerId: "answer_1",
      citationId: citation.citation_id,
      detail: { citation, kb_name: "库", document_title: "文档" } as never,
    },
  );
  const final = reduce(withDetail, {
    type: "answer/received",
    answer: {
      answer_id: "answer_1",
      session_id: "session_1",
      question: "第一问",
      status: "completed",
      text: "",
      citations: [citation],
    } as never,
  });
  const turn = final.history.at(-1);
  // Empty text keeps the streamed sentences; the prior detail survives the map.
  expect(turn?.sentences).toEqual(["完成"]);
  expect(turn?.citations[0]?.detail).not.toBeNull();
});

test("history/loaded skips the in-flight answer and keeps existing turns", () => {
  const merged = reduce(BASE, {
    type: "history/loaded",
    turns: [
      { answer_id: "answer_1", question: "正在回答", answer_text: "不应覆盖" },
      { answer_id: "answer_0", question: "更早", terminal: "refused" },
      { answer_id: "answer_00", question: "无文本" },
    ],
  });
  // The current answer is not duplicated into history.
  expect(merged.history.map((turn) => turn.answerId)).toEqual(["answer_0", "answer_00"]);
  expect(merged.history[0]?.status).toBe("refused");
  expect(merged.history[1]?.sentences).toEqual([]);
  expect(merged.history[1]?.status).toBe("completed");
});

test("applyAnswerEvent updates a history turn in place and moves it on terminal", () => {
  const start = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "answer.completed", data: { answer: { text: "完成" } } }),
  });
  const historyTurn = start.history.at(-1)!;
  const pendingHistory = { ...start, history: [{ ...historyTurn, status: "pending" as const }], answer: null };
  const delta = reduce(pendingHistory, {
    type: "stream/event",
    event: ev({ event: "answer.delta", data: { text: "续写" } }),
  });
  expect(delta.history.at(-1)?.sentences).toEqual(["完成", "续写"]);
  const terminal = reduce(delta, {
    type: "stream/event",
    event: ev({ event: "answer.completed", data: { answer: { text: "最终" } } }),
  });
  expect(terminal.history.at(-1)?.status).toBe("completed");
  expect(terminal.history.at(-1)?.sentences).toEqual(["最终"]);
});

test("terminal variants record refusal, failure and cancellation with their flags", () => {
  const populated = withAnswer(createState({}), {
    answer: {
      ...withAnswer(createState({})).answer!,
      sentences: ["旧句"],
      points: [{ point_id: "p1", text: "旧要点", citation_ids: ["cit1"], status: "verified" }],
      coverageNote: "旧覆盖说明",
      sources: [{ evidenceId: "e1", ref: 1, citationId: "cit1", kbName: "kb", documentTitle: "doc", selected: true, selectionReason: "r" }],
      citations: [{
        citation_id: "cit1", quote: "q", kb_id: "kb1", version_id: "v1", revision_id: "r1",
        revision_digest: "d", content_hash: "h", locator: null, detail: null, detailLoading: false, detailError: null,
      }],
    },
  });
  const refused = reduce(populated, { type: "stream/event", event: ev({ event: "answer.refused", data: { reason: "EVIDENCE_INSUFFICIENT" } }) });
  expect(refused.history.at(-1)?.status).toBe("refused");
  expect(refused.history.at(-1)?.refusalReason).toBe("EVIDENCE_INSUFFICIENT");
  expect(refused.history.at(-1)?.sentences).toEqual([]);
  expect(refused.history.at(-1)?.points).toEqual([]);
  expect(refused.history.at(-1)?.coverageNote).toBe("");
  expect(refused.history.at(-1)?.sources).toEqual([]);
  expect(refused.history.at(-1)?.citations).toEqual([]);
  const failed = reduce(BASE, { type: "stream/event", event: ev({ event: "answer.failed", data: { reason: "FORMAT_INVALID", incomplete: true } }) });
  expect(failed.history.at(-1)?.errorCode).toBe("FORMAT_INVALID");
  expect(failed.history.at(-1)?.incomplete).toBe(true);
  const failedDefault = reduce(BASE, { type: "stream/event", event: ev({ event: "answer.failed", data: { reason: "X" } }) });
  expect(failedDefault.history.at(-1)?.incomplete).toBe(false);
  const cancelled = reduce(BASE, { type: "stream/event", event: ev({ event: "answer.cancelled", data: { incomplete: true } }) });
  expect(cancelled.history.at(-1)?.status).toBe("cancelled");
  expect(cancelled.history.at(-1)?.incomplete).toBe(true);
});

test("selection.resolved and inference.bound read both frozen event shapes", () => {
  const viaResult = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "selection.resolved", data: { result: { status: "resolved", mode: "explicit", targets: [{ kb_id: "kb1", version_id: "ver1" }] } } }),
  });
  expect(viaResult.answer?.scope).toEqual([{ kb_id: "kb1", version_id: "ver1" }]);
  const viaScope = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "selection.resolved", data: { resolved_scope: { targets: [{ kb_id: "kb2", version_id: "ver2" }] }, result: { targets: [] } } }),
  });
  expect(viaScope.answer?.scope).toEqual([{ kb_id: "kb2", version_id: "ver2" }]);
  const bound = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "inference.bound", data: { binding: { binding_id: "b1", policy: "local_only" } } }),
  });
  expect(bound.answer?.inference).toEqual({ profileRevision: null, roles: [] });
});

test("a delta with empty text does not append a sentence", () => {
  const delta = reduce(BASE, { type: "stream/event", event: ev({ event: "answer.delta", data: { text: "" } }) });
  expect(delta.answer?.sentences).toEqual(["完成"]);
});

test("answer.completed without a payload keeps the streamed sentences and citations", () => {
  const withCitation = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "citation.ready", data: { citation: citationFixture() } }),
  });
  const completed = reduce(withCitation, { type: "stream/event", event: ev({ event: "answer.completed", data: {} }) });
  expect(completed.history.at(-1)?.sentences).toEqual(["完成"]);
  expect(completed.history.at(-1)?.citations).toHaveLength(1);
});

test("completed payload with an unknown citation adds it without detail", () => {
  const completed = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "answer.completed", data: { answer: { text: "答", citations: [citationFixture({ citation_id: "cit_new" })] } } }),
  });
  const citations = completed.history.at(-1)?.citations ?? [];
  expect(citations).toHaveLength(1);
  expect(citations[0]?.citation_id).toBe("cit_new");
  expect(citations[0]?.detail).toBeNull();
});

test("history turns keep an explicit session id and fall back to the state session", () => {
  const merged = reduce(withAnswer(createState({}), { sessionId: "session_local" }), {
    type: "history/loaded",
    turns: [
      { answer_id: "answer_a", session_id: "session_server", question: "A", answer_text: "a" },
      { answer_id: "answer_b", question: "B" },
    ],
  });
  expect(merged.history[0]?.sessionId).toBe("session_server");
  expect(merged.history[1]?.sessionId).toBe("session_local");
});

test("a citation event for a different answer is a no-op", () => {
  const other = withAnswer(createState({}), {
    answer: { ...withAnswer(createState({})).answer!, answerId: "answer_other" },
  });
  expect(reduce(other, {
    type: "citation/loading",
    answerId: "answer_other",
    citationId: "cit_missing",
  }).answer?.citations).toEqual([]);
  // The current answer has no such citation, so the mapper returns it unchanged.
  const withCitation = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "citation.ready", data: { citation: citationFixture() } }),
  });
  const untouched = reduce(withCitation, {
    type: "citation/loading",
    answerId: "answer_1",
    citationId: "cit_other",
  });
  expect(untouched.answer?.citations[0]?.detailLoading).toBe(false);
});

test("applyAnswerEvent returns early when the answer exists only in history under a different id", () => {
  const historyOnly = {
    ...createState({}),
    answer: null,
    history: [{ ...withAnswer(createState({})).answer!, answerId: "answer_prev", status: "pending" as const }],
  };
  const delta = reduce(historyOnly, {
    type: "stream/event",
    event: ev({ answer_id: "answer_prev", event: "answer.delta", data: { text: "追加" } }),
  });
  expect(delta.history[0]?.sentences).toEqual(["完成", "追加"]);
  // An event for an id with no current and no history turn returns the state itself.
  const untouched = reduce(historyOnly, {
    type: "stream/event",
    event: ev({ answer_id: "answer_absent", event: "answer.delta", data: { text: "x" } }),
  });
  expect(untouched).toBe(historyOnly);
});

test("inference.bound without roles records an empty role list", () => {
  const bound = reduce(BASE, {
    type: "stream/event",
    event: ev({ event: "inference.bound", data: { binding: { binding_id: "b1" } } }),
  });
  expect(bound.answer?.inference?.roles).toEqual([]);
});

test("an event whose id matches neither the current nor a history turn changes nothing", () => {
  // The current answer exists but under a different id, and no history turn has
  // the event's id: applyAnswerEvent must return the state unchanged.
  const other = withAnswer(createState({}), {
    answer: { ...withAnswer(createState({})).answer!, answerId: "answer_current" },
  });
  const result = reduce(other, {
    type: "stream/event",
    event: ev({ answer_id: "answer_absent", event: "answer.delta", data: { text: "x" } }),
  });
  expect(result).toBe(other);
});

test("inference.bound maps a non-empty role list", () => {
  const bound = reduce(BASE, {
    type: "stream/event",
    event: ev({
      event: "inference.bound",
      data: {
        binding: {
          binding_id: "b1",
          profile_revision: "r7",
          roles: [
            { role: "generator", identity: { exact_tag: "qwen3:8b" } },
            { role: "embedder", identity: { exact_tag: "bge-m3" } },
          ],
        },
      },
    }),
  });
  expect(bound.answer?.inference).toEqual({
    profileRevision: "r7",
    roles: ["generator: qwen3:8b", "embedder: bge-m3"],
  });
});
