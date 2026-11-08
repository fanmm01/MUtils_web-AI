/**
 * Widget state: UI lifecycle, knowledge catalog, next-turn selection and the
 * submit request. P1 has no answer stream, so no answer events are reduced here;
 * the server rejects session creation with 501 before any event could exist.
 */

import { QAError, type AnswerEventV2, type AnswerTerminal, type InferenceSelection, type RetrievalSelection } from "@qa/client";

export interface ErrorView {
  title: string;
  message: string;
  code?: string;
  requestId?: string;
  notImplemented: boolean;
}

/** Only the catalog fields this widget displays. */
export interface CatalogItem {
  kb_id: string;
  name: string;
}

export type CatalogState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "loaded"; items: CatalogItem[] }
  | { status: "failed"; error: ErrorView };

export interface WidgetState {
  open: boolean;
  destroyed: boolean;
  catalog: CatalogState;
  /** Selection used by the next question; never null. */
  selection: RetrievalSelection;
  sessionId: string | null;
  scopeRevision: number | null;
  /** Inference the next question uses; null means the server default. */
  inference: InferenceSelection | null;
  inferenceRevision: number | null;
  submitting: boolean;
  info: string | null;
  error: ErrorView | null;
  /** Current answer being streamed. */
  answer: AnswerState | null;
}

export interface AnswerCitation {
  citation_id: string;
  quote: string;
  kb_id: string;
  revision_id: string;
  locator: string | null;
}

export interface AnswerState {
  answerId: string;
  question: string;
  sentences: string[];
  citations: AnswerCitation[];
  status: AnswerTerminal;
  refusalReason: string | null;
  errorCode: string | null;
  incomplete: boolean;
}

export type WidgetEvent =
  | { type: "open" }
  | { type: "close" }
  | { type: "destroy" }
  | { type: "catalog/loading" }
  | { type: "catalog/loaded"; items: CatalogItem[] }
  | { type: "catalog/failed"; error: ErrorView }
  | { type: "selection/set"; selection: RetrievalSelection; scopeRevision?: number }
  | { type: "selection/incomplete" }
  | { type: "inference/set"; inference: InferenceSelection; inferenceRevision: number }
  | { type: "request/failed"; error: ErrorView }
  | { type: "submit/start"; question: string }
  | { type: "session/created"; sessionId: string; scopeRevision: number }
  | { type: "submit/accepted"; answerId: string }
  | { type: "stream/event"; event: AnswerEventV2 }
  | { type: "submit/failed"; error: ErrorView };

export function createState(options: { initialSelection?: RetrievalSelection | null }): WidgetState {
  return {
    open: false,
    destroyed: false,
    catalog: { status: "idle" },
    selection: options.initialSelection ?? { mode: "auto" },
    sessionId: null,
    scopeRevision: null,
    inference: null,
    inferenceRevision: null,
    submitting: false,
    info: null,
    error: null,
    answer: null,
  };
}

export function reduce(state: WidgetState, event: WidgetEvent): WidgetState {
  if (state.destroyed) return state;
  switch (event.type) {
    case "open":
      return { ...state, open: true };
    case "close":
      return { ...state, open: false };
    case "destroy":
      return { ...state, open: false, destroyed: true };
    case "catalog/loading":
      return { ...state, catalog: { status: "loading" } };
    case "catalog/loaded":
      return { ...state, catalog: { status: "loaded", items: event.items } };
    case "catalog/failed":
      return { ...state, catalog: { status: "failed", error: event.error } };
    case "selection/set":
      return {
        ...state,
        selection: event.selection,
        scopeRevision: event.scopeRevision ?? state.scopeRevision,
        error: null,
        info: state.sessionId ? "已更新会话默认范围，下一轮生效。" : null,
      };
    case "selection/incomplete":
      return { ...state, info: "请先选择知识库；在选定前，下一次提问仍使用上方显示的范围。" };
    case "inference/set":
      return {
        ...state,
        inference: event.inference,
        inferenceRevision: event.inferenceRevision,
        error: null,
        info: "已更新会话推理配置，下一轮生效。",
      };
    case "request/failed":
      return { ...state, info: null, error: event.error };
    case "submit/start":
      return {
        ...state,
        submitting: true,
        info: null,
        error: null,
        answer: {
          answerId: "",
          question: event.question,
          sentences: [],
          citations: [],
          status: "pending",
          refusalReason: null,
          errorCode: null,
          incomplete: false,
        },
      };
    case "session/created":
      return { ...state, sessionId: event.sessionId, scopeRevision: event.scopeRevision };
    case "submit/accepted":
      return {
        ...state,
        submitting: false,
        answer: state.answer ? { ...state.answer, answerId: event.answerId } : null,
      };
    case "stream/event":
      return applyAnswerEvent(state, event.event);
    case "submit/failed":
      return { ...state, submitting: false, info: null, error: event.error, answer: null };
  }
}

/** Reduce one v2 answer event into the visible answer. */
function applyAnswerEvent(state: WidgetState, event: AnswerEventV2): WidgetState {
  const current = state.answer;
  if (!current) return state;
  const next: AnswerState = { ...current, answerId: event.answer_id };
  switch (event.event) {
    case "citation.ready": {
      const citation = event.data.citation;
      next.citations = [...current.citations, toCitation(citation)];
      break;
    }
    case "answer.delta": {
      const { text } = event.data;
      if (text) next.sentences = [...current.sentences, text];
      break;
    }
    case "answer.completed": {
      const answer = event.data.answer;
      next.status = "completed";
      next.sentences = answer?.text ? [answer.text] : current.sentences;
      if (answer?.citations) next.citations = answer.citations.map(toCitation);
      break;
    }
    case "answer.refused":
      next.status = "refused";
      next.refusalReason = event.data.reason;
      break;
    case "answer.failed":
      next.status = "failed";
      next.errorCode = event.data.reason;
      next.incomplete = event.data.incomplete ?? false;
      break;
    case "answer.cancelled":
      next.status = "cancelled";
      next.incomplete = event.data.incomplete ?? false;
      break;
    default:
      break;
  }
  const terminal = next.status !== "pending";
  return { ...state, answer: next, submitting: terminal ? false : state.submitting };
}

function toCitation(citation: {
  citation_id: string;
  quote: string;
  kb_id: string;
  revision_id: string;
  locator?: {
    kind: string;
    page?: number | null;
    heading?: string | null;
    start_line?: number | null;
    end_line?: number | null;
    paragraph?: number | null;
    sheet?: string | null;
    cell_range?: string | null;
  } | null;
}): AnswerCitation {
  const locator = citation.locator ?? null;
  return {
    citation_id: citation.citation_id,
    quote: citation.quote,
    kb_id: citation.kb_id,
    revision_id: citation.revision_id,
    locator: locator ? describeLocator(locator) : null,
  };
}

function describeLocator(locator: {
  kind: string;
  page?: number | null;
  heading?: string | null;
  start_line?: number | null;
  end_line?: number | null;
  paragraph?: number | null;
  sheet?: string | null;
  cell_range?: string | null;
}): string {
  switch (locator.kind) {
    case "pdf_page":
      return locator.page ? `第 ${locator.page} 页` : "PDF 页";
    case "markdown_lines":
    case "text_lines":
      return locator.start_line
        ? `第 ${locator.start_line}${locator.end_line && locator.end_line !== locator.start_line ? `–${locator.end_line}` : ""} 行`
        : "行定位";
    case "word_paragraph":
      return locator.paragraph ? `第 ${locator.paragraph} 段` : (locator.heading ?? "Word 段落");
    case "word_table":
      return locator.heading ?? "Word 表格";
    case "excel_range":
      return [locator.sheet, locator.cell_range].filter(Boolean).join(" · ") || "Excel 区域";
    case "qa_fields":
      return "问答条目";
    default:
      return locator.heading ?? "原文位置";
  }
}

export function canSubmit(state: WidgetState, text: string): boolean {
  return !state.destroyed && !state.submitting && text.trim().length > 0;
}

const TITLE_BY_STATUS: Record<number, string> = {
  400: "请求无效",
  401: "未认证",
  403: "无权限",
  404: "资源不存在",
  409: "状态冲突",
  410: "资源已清理",
  422: "参数错误",
  429: "请求过于频繁",
  503: "依赖服务不可用",
};

/** Map an SDK error to display text without hiding the server's code or request id. */
export function describeError(error: unknown): ErrorView {
  if (error instanceof QAError) {
    const notImplemented = error.code === "FEATURE_NOT_IMPLEMENTED";
    const view: ErrorView = {
      title: notImplemented ? "尚未实现" : (TITLE_BY_STATUS[error.status] ?? "请求失败"),
      message: notImplemented ? `服务端尚未实现该功能（${error.message}）。` : error.message,
      code: error.code,
      notImplemented,
    };
    if (error.requestId) view.requestId = error.requestId;
    return view;
  }
  if (error instanceof DOMException && error.name === "AbortError") {
    return { title: "请求已中止", message: "请求超时或已被取消。", notImplemented: false };
  }
  if (error instanceof TypeError) {
    return { title: "无法连接问答服务", message: error.message, notImplemented: false };
  }
  return { title: "请求失败", message: String(error), notImplemented: false };
}
