/**
 * Widget state: UI lifecycle, knowledge catalog, next-turn selection and the
 * submit request. P1 has no answer stream, so no answer events are reduced here;
 * the server rejects session creation with 501 before any event could exist.
 */

import {
  QAError,
  type Answer,
  type AnswerEventV2,
  type AnswerTerminal,
  type CitationDetail,
  type InferenceSelection,
  type RetrievalSelection,
} from "@qa/client";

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
  /**
   * A failure from a background load (the profile list). It is shown alongside
   * the status until the operator acts, and a new submit does not clear it: the
   * reader must still see why the configuration is missing.
   */
  backgroundError: ErrorView | null;
  /** Current answer being streamed. */
  answer: AnswerState | null;
  history: AnswerState[];
}

export interface AnswerCitation {
  citation_id: string;
  quote: string;
  kb_id: string;
  version_id: string;
  revision_id: string;
  revision_digest: string;
  content_hash: string;
  locator: string | null;
  detail: CitationDetail | null;
  detailLoading: boolean;
  detailError: string | null;
}

export interface AnswerState {
  answerId: string;
  sessionId: string;
  question: string;
  sentences: string[];
  citations: AnswerCitation[];
  status: AnswerTerminal;
  refusalReason: string | null;
  errorCode: string | null;
  incomplete: boolean;
  scope: Array<{ kb_id: string; version_id: string }>;
  inference: { profileRevision: string | null; roles: string[] } | null;
  feedback: { rating: "like" | "dislike"; feedbackId: string } | null;
  feedbackPending: boolean;
  feedbackKey: string | null;
  /** Rating the retained key belongs to; a different rating needs a new key. */
  feedbackRating: "like" | "dislike" | null;
}

export type WidgetEvent =
  | { type: "open" }
  | { type: "close" }
  | { type: "destroy" }
  | { type: "catalog/loading" }
  | { type: "catalog/loaded"; items: CatalogItem[] }
  | { type: "catalog/failed"; error: ErrorView }
  | { type: "selection/set"; selection: RetrievalSelection; scopeRevision?: number }
  | { type: "selection/incomplete"; info?: string }
  | { type: "inference/set"; inference: InferenceSelection; inferenceRevision: number }
  | { type: "inference/select"; inference: InferenceSelection }
  | { type: "request/failed"; error: ErrorView }
  /** A failure that must survive the next submit (e.g. the profile list). */
  | { type: "background/failed"; error: ErrorView }
  /** A submit was refused because a pending scope/model update failed; nothing was sent. */
  | { type: "send/blocked"; error: ErrorView }
  | { type: "submit/start"; question: string }
  | { type: "session/created"; sessionId: string; scopeRevision: number }
  | { type: "submit/session"; sessionId: string }
  | { type: "submit/accepted"; answerId: string }
  | { type: "stream/event"; event: AnswerEventV2 }
  /** The event stream ended without a terminal event; the answer stays unknown. */
  | { type: "stream/ended"; answerId: string }
  | { type: "answer/received"; answer: Answer }
  | { type: "citation/loading"; answerId: string; citationId: string }
  | { type: "citation/loaded"; answerId: string; citationId: string; detail: CitationDetail }
  | { type: "citation/failed"; answerId: string; citationId: string; message: string }
  | { type: "feedback/loading"; answerId: string; key: string; rating: "like" | "dislike" }
  | { type: "feedback/sent"; answerId: string; rating: "like" | "dislike"; feedbackId: string }
  /** The key is released only when the rating changed; a same-rating retry replays it. */
  | { type: "feedback/failed"; answerId: string; key: string; rating: "like" | "dislike" }
  | { type: "history/loaded"; turns: Array<{ answer_id: string; session_id?: string; question: string; answer_text?: string; terminal?: AnswerTerminal }> }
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
    backgroundError: null,
    answer: null,
    history: [],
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
      return { ...state, info: event.info ?? "请先选择知识库；在选定前，下一次提问仍使用上方显示的范围。" };
    case "inference/select":
      // Binding a profile proves the load succeeded; clear the background error.
      return { ...state, inference: event.inference, error: null, info: null, backgroundError: null };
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
    case "background/failed":
      // Kept until a later successful load clears it: a new submit must not
      // erase the reason the widget has no configuration.
      return { ...state, backgroundError: event.error };
    case "send/blocked":
      return { ...state, info: null, error: event.error };
    case "submit/start":
      return {
        ...state,
        submitting: true,
        info: null,
        error: null,
        answer: {
          answerId: "",
          sessionId: state.sessionId ?? "",
          question: event.question,
          sentences: [],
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
      };
    case "session/created":
      return {
        ...state,
        sessionId: event.sessionId,
        scopeRevision: event.scopeRevision,
        // Do not assume the server's inference revision is 1: the session
        // response may carry a different value, and a guessed revision makes the
        // first inference change fail its CAS. Keep null so the controller reads
        // the real revision before patching.
        inferenceRevision: state.inferenceRevision,
      };
    case "submit/accepted":
      return { ...state, answer: state.answer ? { ...state.answer, answerId: event.answerId } : null };
    case "submit/session":
      return state.answer ? {
        ...state,
        answer: { ...state.answer, sessionId: event.sessionId },
      } : { ...state, sessionId: event.sessionId };
    case "stream/event": {
      const reduced = applyAnswerEvent(state, event.event);
      if (reduced === state) return state;
      // A delta or terminal event proves the stream recovered; an earlier
      // transient stream error must not stay on screen as the answer completes.
      const eventName = event.event.event;
      const recovered = eventName === "answer.delta"
        || eventName === "answer.completed"
        || eventName === "answer.refused"
        || eventName === "answer.cancelled";
      return recovered && reduced.error ? { ...reduced, error: null } : reduced;
    }
    case "stream/ended": {
      // The stream stopped (permanent 4xx, retry budget exhausted or a clean
      // EOF) without a terminal event. Keeping the turn "pending" forever would
      // leave the composer disabled, so record the honest unknown state.
      const current = state.answer?.answerId === event.answerId
        ? state.answer
        : state.history.find((answer) => answer.answerId === event.answerId);
      if (!current || current.status !== "pending") return state;
      const ended: AnswerState = { ...current, status: "failed", errorCode: "STREAM_DISCONNECTED" };
      return {
        ...state,
        history: [...state.history.filter((answer) => answer.answerId !== event.answerId), ended],
        answer: state.answer?.answerId === event.answerId ? null : state.answer,
        submitting: false,
      };
    }
    case "answer/received": {
      const answer = state.answer;
      if (!answer || answer.answerId !== event.answer.answer_id || event.answer.status === "pending") return state;
      const final: AnswerState = {
        ...answer,
        status: event.answer.status ?? "failed",
        sentences: event.answer.text ? [event.answer.text] : answer.sentences,
        citations: (event.answer.citations ?? []).map((citation) => {
          const prior = answer.citations.find((item) => item.citation_id === citation.citation_id);
          return { ...toCitation(citation), detail: prior?.detail ?? null, detailError: prior?.detailError ?? null, detailLoading: prior?.detailLoading ?? false };
        }),
        scope: (event.answer.resolved_scope?.targets ?? []).map(({ kb_id, version_id }) => ({ kb_id, version_id })),
        inference: event.answer.binding ? {
          profileRevision: event.answer.binding.profile_revision ?? null,
          roles: (event.answer.binding.roles ?? []).map((role) => `${role.role}: ${role.identity.exact_tag}`),
        } : answer.inference,
        refusalReason: event.answer.refusal_reason ?? answer.refusalReason,
        errorCode: event.answer.error_code ?? answer.errorCode,
      };
      return { ...state, history: [...state.history, final], answer: null, submitting: false };
    }
    case "citation/loading":
    case "citation/loaded":
    case "citation/failed":
      return updateAnswer(state, event.answerId, (answer) => ({
        ...answer,
        citations: answer.citations.map((citation) => {
          if (citation.citation_id !== event.citationId) return citation;
          if (event.type === "citation/loading") return { ...citation, detailLoading: true, detailError: null };
          if (event.type === "citation/loaded") return { ...citation, detail: event.detail, detailLoading: false, detailError: null };
          return { ...citation, detailLoading: false, detailError: event.message };
        }),
      }));
    case "feedback/loading":
      // A different rating must get a fresh key: the server compares the request
      // hash for the same key and answers 409 for a changed rating.
      return updateAnswer(state, event.answerId, (answer) => ({
        ...answer,
        feedbackPending: true,
        feedbackKey: event.key,
        feedbackRating: event.rating,
      }));
    case "feedback/sent":
      return updateAnswer(state, event.answerId, (answer) => ({
        ...answer, feedbackPending: false, feedback: { rating: event.rating, feedbackId: event.feedbackId },
      }));
    case "feedback/failed":
      return updateAnswer(state, event.answerId, (answer) => ({
        ...answer,
        feedbackPending: false,
        // Keep the key only for a retry of the same rating (a true replay); a
        // different rating needs a new key or the server reports a 409.
        feedbackKey: answer.feedbackKey === event.key && answer.feedbackRating === event.rating
          ? answer.feedbackKey
          : null,
      }));
    case "history/loaded": {
      // Merge, never replace: a history response can arrive after a turn this
      // widget already completed, and dropping local turns would erase it.
      const byId = new Map(state.history.map((answer) => [answer.answerId, answer]));
      for (const turn of event.turns) {
        if (turn.answer_id === state.answer?.answerId) continue;
        const prior = byId.get(turn.answer_id);
        if (prior) continue;
        byId.set(turn.answer_id, {
          answerId: turn.answer_id,
          sessionId: turn.session_id ?? state.sessionId ?? "",
          question: turn.question,
          sentences: turn.answer_text ? [turn.answer_text] : [],
          citations: [],
          status: turn.terminal ?? "completed",
          refusalReason: null,
          errorCode: null,
          incomplete: false,
          scope: [],
          inference: null,
          feedback: null,
          feedbackPending: false,
          feedbackKey: null,
          feedbackRating: null,
        } satisfies AnswerState);
      }
      const history = [...byId.values()].filter((answer) => answer.answerId !== state.answer?.answerId);
      return { ...state, history };
    }
    case "submit/failed":
      return {
        ...state,
        submitting: false,
        info: null,
        error: event.error,
        answer: null,
      };
  }
}

/** Reduce one v2 answer event into the visible answer. */
function applyAnswerEvent(state: WidgetState, event: AnswerEventV2): WidgetState {
  const current = state.answer;
  const previous = state.history.find((answer) => answer.answerId === event.answer_id);
  if (!current && !previous) return state;
  const base = current?.answerId === event.answer_id ? current : previous;
  if (!base) return state;
  const next: AnswerState = { ...base, answerId: event.answer_id, sessionId: event.session_id };
  switch (event.event) {
    case "citation.ready": {
      const citation = event.data.citation;
      if (!base.citations.some((item) => item.citation_id === citation.citation_id)) {
        next.citations = [...base.citations, toCitation(citation)];
      }
      break;
    }
    case "selection.resolved":
      next.scope = (event.data.resolved_scope?.targets ?? event.data.result.targets ?? [])
        .map(({ kb_id, version_id }) => ({ kb_id, version_id }));
      break;
    case "inference.bound": {
      const binding = event.data.binding;
      next.inference = {
        profileRevision: binding.profile_revision ?? null,
        roles: (binding.roles ?? []).map((role) => `${role.role}: ${role.identity.exact_tag}`),
      };
      break;
    }
    case "answer.delta": {
      const { text } = event.data;
      if (text) next.sentences = [...base.sentences, text];
      break;
    }
    case "answer.completed": {
      const answer = event.data.answer;
      next.status = "completed";
      next.sentences = answer?.text ? [answer.text] : base.sentences;
      if (answer?.citations) {
        next.citations = answer.citations.map((citation) => {
          const existing = base.citations.find((item) => item.citation_id === citation.citation_id);
          return existing
            ? { ...toCitation(citation), detail: existing.detail, detailLoading: existing.detailLoading, detailError: existing.detailError }
            : toCitation(citation);
        });
      }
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
  const updated = state.answer?.answerId === event.answer_id
    ? { ...state, answer: next, submitting: terminal ? false : state.submitting }
    : { ...state, history: state.history.map((answer) => answer.answerId === event.answer_id ? next : answer) };
  if (!terminal || updated.answer?.answerId !== event.answer_id) return updated;
  return {
    ...updated,
    history: [...updated.history.filter((answer) => answer.answerId !== event.answer_id), next],
    answer: null,
    submitting: false,
  };
}

function toCitation(citation: {
  citation_id: string;
  quote: string;
  kb_id: string;
  version_id: string;
  revision_id: string;
  revision_digest: string;
  content_hash: string;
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
    version_id: citation.version_id,
    revision_id: citation.revision_id,
    revision_digest: citation.revision_digest,
    content_hash: citation.content_hash,
    locator: locator ? describeLocator(locator) : null,
    detail: null,
    detailLoading: false,
    detailError: null,
  };
}

function updateAnswer(
  state: WidgetState,
  answerId: string,
  update: (answer: AnswerState) => AnswerState,
): WidgetState {
  if (state.answer?.answerId === answerId) return { ...state, answer: update(state.answer) };
  return { ...state, history: state.history.map((answer) => answer.answerId === answerId ? update(answer) : answer) };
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
  return { title: "请求失败", message: safeText(error), notImplemented: false };
}

/**
 * Render an unknown thrown value without ever throwing again.
 *
 * `String(error)` calls the value's own `toString`, which an arbitrary thrown
 * object (or a Proxy) may make throw. Error reporting is the last line of
 * defence, so a failing conversion must degrade to fixed text instead of
 * crashing the caller's catch block.
 */
export function safeText(value: unknown): string {
  try {
    const text = String(value);
    return text.trim() === "" ? "未知错误" : text;
  } catch {
    return "未知错误";
  }
}
