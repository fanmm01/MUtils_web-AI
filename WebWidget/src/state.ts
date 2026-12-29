/** Widget state, retained answer snapshots and replay-safe answer events. */

import {
  QAError,
  type Answer,
  type AnswerEventV2,
  type AnswerPoint,
  type AnswerTerminal,
  type CitationDetail,
  type InferenceSelection,
  type RetrievalSelection,
  type SourceEvidence,
  type Turn,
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
  /** Points carry immutable chunk IDs, which may differ from citation_id. */
  chunk_id?: string;
  quote: string;
  kb_id: string;
  version_id: string;
  revision_id: string;
  revision_digest: string;
  content_hash: string;
  /** Human-readable locator text; the structured value is kept separately. */
  locator: string | null;
  /** Structured source locator, never reverse-parsed from the text above. */
  sourceLocator?: StructuredLocator | null;
  detail: CitationDetail | null;
  detailLoading: boolean;
  detailError: string | null;
}

export interface StructuredLocator {
  kind: string;
  page?: number | null;
  heading?: string | null;
  start_line?: number | null;
  end_line?: number | null;
  paragraph?: number | null;
  table?: number | null;
  sheet?: string | null;
  cell_range?: string | null;
}

export interface AnswerSource {
  evidenceId: string;
  ref: number;
  citationId: string;
  kbName: string;
  documentTitle: string;
  selected: boolean;
  selectionReason: string;
  retrievalScore?: number | null;
  channelScores?: Record<string, number>;
  retrievalSources?: string[];
}

/** Turn's identity fields are optional here for legacy saved conversations. */
type HistoryTurn = Pick<Turn, "answer_id" | "question"> & Partial<Omit<Turn, "answer_id" | "question">> & {
  session_id?: string;
};

export interface AnswerState {
  answerId: string;
  sessionId: string;
  question: string;
  sentences: string[];
  citations: AnswerCitation[];
  /** Optional only so hosts with retained legacy UI state remain readable. */
  points?: AnswerPoint[];
  sources?: AnswerSource[];
  answerMode?: Answer["answer_mode"];
  coverageNote?: string;
  traceId?: string | null;
  /** Replay identities, scoped to this answer; never deduplicate by text. */
  seenEventSeqs?: number[];
  seenSentenceIds?: string[];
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
  | { type: "selection/set"; selection: RetrievalSelection; scopeRevision?: number; preserveError?: boolean }
  | { type: "selection/incomplete"; info?: string }
  | { type: "inference/set"; inference: InferenceSelection; inferenceRevision: number; preserveError?: boolean }
  | { type: "inference/select"; inference: InferenceSelection }
  | { type: "request/failed"; error: ErrorView }
  /** A failure that must survive the next submit (e.g. the profile list). */
  | { type: "background/failed"; error: ErrorView }
  /** A submit was refused because a pending scope/model update failed; nothing was sent. */
  | { type: "send/blocked"; error: ErrorView }
  | { type: "submit/start"; question: string }
  | {
      type: "session/created";
      sessionId: string;
      scopeRevision: number;
      inference?: InferenceSelection | null;
      inferenceRevision?: number | null;
    }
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
  | { type: "history/loaded"; turns: HistoryTurn[] }
  | { type: "submit/failed"; error: ErrorView };

function cloneSelection(selection: RetrievalSelection): RetrievalSelection {
  if (selection.mode === "explicit") {
    return { mode: "explicit", targets: selection.targets.map((target) => ({ ...target })) };
  }
  const copy: RetrievalSelection = { ...selection };
  if (selection.candidate_kb_ids) copy.candidate_kb_ids = [...selection.candidate_kb_ids];
  return copy;
}

export function createState(options: {
  initialSelection?: RetrievalSelection | null;
  initialInference?: InferenceSelection | null;
}): WidgetState {
  return {
    open: false,
    destroyed: false,
    catalog: { status: "idle" },
    selection: options.initialSelection ? cloneSelection(options.initialSelection) : { mode: "auto" },
    sessionId: null,
    scopeRevision: null,
    inference: options.initialInference ? { ...options.initialInference } : null,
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
        selection: cloneSelection(event.selection),
        scopeRevision: event.scopeRevision ?? state.scopeRevision,
        error: event.preserveError ? state.error : null,
        info: event.preserveError
          ? state.info
          : (state.sessionId ? "已更新会话默认范围，下一轮生效。" : null),
      };
    case "selection/incomplete":
      return { ...state, info: event.info ?? "请先选择知识库；在选定前，下一次提问仍使用上方显示的范围。" };
    case "inference/select":
      // Binding a profile proves the load succeeded; clear the background error.
      return { ...state, inference: event.inference, error: null, info: null, backgroundError: null };
    case "inference/set":
      return {
        ...state,
        inference: event.inference ? { ...event.inference } : null,
        inferenceRevision: event.inferenceRevision,
        error: event.preserveError ? state.error : null,
        info: event.preserveError ? state.info : "已更新会话推理配置，下一轮生效。",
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
          points: [],
          sources: [],
          answerMode: null,
          coverageNote: "",
          traceId: null,
          seenEventSeqs: [],
          seenSentenceIds: [],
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
        inference: event.inference !== undefined
          ? (event.inference ? { ...event.inference } : null)
          : state.inference,
        // Do not assume the server's inference revision is 1: the session
        // response may carry a different value, and a guessed revision makes the
        // first inference change fail its CAS. Adopt it only when reported.
        inferenceRevision: event.inferenceRevision !== undefined
          ? event.inferenceRevision
          : state.inferenceRevision,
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
      const ended: AnswerState = {
        ...current, status: "failed", errorCode: "STREAM_DISCONNECTED",
        incomplete: current.incomplete || current.sentences.length > 0 || Boolean(current.points?.length),
      };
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
      const final = applySnapshot(answer, event.answer);
      return {
        ...state,
        history: [...state.history.filter((turn) => turn.answerId !== final.answerId), final],
        answer: null,
        submitting: false,
      };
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
      // Merge, never replace: preserve server turn order first (enriching
      // locally completed turns in place), then append local-only turns.
      const localById = new Map(state.history.map((answer) => [answer.answerId, answer]));
      const merged: AnswerState[] = [];
      const included = new Set<string>();
      for (const turn of event.turns) {
        if (turn.answer_id === state.answer?.answerId || included.has(turn.answer_id)) continue;
        included.add(turn.answer_id);
        const prior = localById.get(turn.answer_id);
        if (prior) {
          // A late history response can be older than a locally finished turn.
          // Enrich missing display fields without replacing newer verified data.
          const enriched = applySnapshot(prior, {
            ...(!prior.points?.length && turn.answer_points?.length ? { answer_points: turn.answer_points } : {}),
            ...(!prior.sources?.length && turn.source_evidence?.length ? { source_evidence: turn.source_evidence } : {}),
            ...(!prior.answerMode && turn.answer_mode ? { answer_mode: turn.answer_mode } : {}),
            ...(!prior.coverageNote && turn.coverage_note ? { coverage_note: turn.coverage_note } : {}),
            ...(!prior.traceId && turn.trace_id ? { trace_id: turn.trace_id } : {}),
          });
          merged.push(enriched);
          continue;
        }
        merged.push(fromHistory(turn, state.sessionId ?? ""));
      }
      for (const local of state.history) {
        if (local.answerId === state.answer?.answerId || included.has(local.answerId)) continue;
        included.add(local.answerId);
        merged.push(local);
      }
      return { ...state, history: merged };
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
  if (!base || base.status !== "pending") return state;
  const data = (event.data && typeof event.data === "object"
    ? event.data
    : {}) as Record<string, unknown>;
  let next: AnswerState = { ...base, answerId: event.answer_id, sessionId: event.session_id };
  switch (event.event) {
    case "retrieval.completed": {
      // Candidates are already verified server originals. Retain them before
      // generation so a legacy cancellation without a final snapshot has them.
      const sourceEvidence = Array.isArray(data.source_evidence)
        ? (data.source_evidence as SourceEvidence[])
        : null;
      if (!sourceEvidence?.length) return state;
      next = applySnapshot(next, { source_evidence: sourceEvidence });
      break;
    }
    case "citation.ready": {
      const citation = data.citation as Parameters<typeof toCitation>[0] | undefined;
      if (!citation || typeof citation !== "object" || typeof citation.citation_id !== "string") {
        return state;
      }
      if (!base.citations.some((item) => item.citation_id === citation.citation_id)) {
        next.citations = [...base.citations, toCitation(citation)];
      }
      break;
    }
    case "selection.resolved": {
      const resolvedScope = data.resolved_scope as { targets?: unknown } | undefined;
      const result = data.result as { targets?: unknown } | undefined;
      const rawTargets = Array.isArray(resolvedScope?.targets)
        ? resolvedScope.targets
        : Array.isArray(result?.targets)
          ? result.targets
          : null;
      if (!rawTargets) return state;
      next.scope = rawTargets
        .filter((target): target is { kb_id: string; version_id: string } =>
          Boolean(
            target
            && typeof target === "object"
            && typeof (target as { kb_id?: unknown }).kb_id === "string"
            && typeof (target as { version_id?: unknown }).version_id === "string",
          ))
        .map(({ kb_id, version_id }) => ({ kb_id, version_id }));
      break;
    }
    case "inference.bound": {
      const binding = data.binding as {
        profile_revision?: unknown;
        roles?: unknown;
      } | undefined;
      if (!binding || typeof binding !== "object") return state;
      const rawRoles = Array.isArray(binding.roles) ? binding.roles : [];
      next.inference = {
        profileRevision: typeof binding.profile_revision === "string" ? binding.profile_revision : null,
        roles: rawRoles
          .filter((role): role is { role: string; identity: { exact_tag: string } } =>
            Boolean(
              role
              && typeof role === "object"
              && typeof (role as { role?: unknown }).role === "string"
              && typeof (role as { identity?: { exact_tag?: unknown } }).identity?.exact_tag === "string",
            ))
          .map((role) => `${role.role}: ${role.identity.exact_tag}`),
      };
      break;
    }
    case "answer.delta": {
      const text = typeof data.text === "string" ? data.text : "";
      const sentenceId = typeof data.sentence_id === "string" ? data.sentence_id : undefined;
      const pointId = typeof data.point_id === "string" ? data.point_id : undefined;
      const citationIds = Array.isArray(data.citation_ids)
        ? data.citation_ids.filter((id): id is string => typeof id === "string")
        : undefined;
      if (!text || base.seenEventSeqs?.includes(event.seq)
        || (sentenceId && base.seenSentenceIds?.includes(sentenceId))) return state;
      next.seenEventSeqs = [...(base.seenEventSeqs ?? []), event.seq];
      next.seenSentenceIds = [...(base.seenSentenceIds ?? []), ...(sentenceId ? [sentenceId] : [])];
      next.sentences = [...base.sentences, text];
      if (citationIds?.length) {
        const id = pointId ?? sentenceId ?? `event-${event.seq}`;
        const prior = base.points?.find((point) => point.point_id === id);
        next.points = uniquePoints([
          ...(base.points ?? []),
          {
            point_id: id,
            text: `${prior?.text ?? ""}${text}`,
            citation_ids: [...new Set([...(prior?.citation_ids ?? []), ...citationIds])],
            status: "verified",
          },
        ]);
      }
      break;
    }
    case "answer.completed": {
      const snapshot = data.answer && typeof data.answer === "object" ? (data.answer as Partial<Answer>) : null;
      next = snapshot ? applySnapshot(next, snapshot) : next;
      next.status = "completed";
      break;
    }
    case "answer.refused":
      next.status = "refused";
      next.refusalReason = typeof data.reason === "string" ? data.reason : null;
      next.sentences = [];
      next.points = [];
      next.coverageNote = "";
      next.sources = [];
      next.citations = [];
      break;
    case "answer.failed": {
      const snapshot = data.answer && typeof data.answer === "object" ? (data.answer as Partial<Answer>) : null;
      if (snapshot) next = applySnapshot(next, snapshot);
      next.status = "failed";
      next.errorCode = snapshot?.error_code ?? (typeof data.reason === "string" ? data.reason : next.errorCode);
      next.incomplete = typeof data.incomplete === "boolean" ? data.incomplete : next.incomplete;
      break;
    }
    case "answer.cancelled": {
      const snapshot = data.answer && typeof data.answer === "object" ? (data.answer as Partial<Answer>) : null;
      if (snapshot) next = applySnapshot(next, snapshot);
      next.status = "cancelled";
      next.incomplete = typeof data.incomplete === "boolean" ? data.incomplete : next.incomplete;
      break;
    }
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

function fromHistory(turn: HistoryTurn, sessionId: string): AnswerState {
  return applySnapshot({
    answerId: turn.answer_id,
    sessionId: turn.session_id ?? sessionId,
    question: turn.question,
    sentences: turn.answer_text ? [turn.answer_text] : [],
    citations: [],
    points: [],
    sources: [],
    status: turn.terminal ?? "completed",
    refusalReason: null,
    errorCode: null,
    incomplete: turn.incomplete ?? false,
    scope: [],
    inference: null,
    feedback: null,
    feedbackPending: false,
    feedbackKey: null,
    feedbackRating: null,
  }, {
    answer_points: turn.answer_points,
    source_evidence: turn.source_evidence,
    answer_mode: turn.answer_mode,
    coverage_note: turn.coverage_note,
    trace_id: turn.trace_id,
  });
}

/** One mapper for GET, terminal SSE snapshots and durable history display. */
function applySnapshot(base: AnswerState, snapshot: Partial<Answer>): AnswerState {
  const status = snapshot.status ?? base.status;
  const mode = snapshot.answer_mode ?? base.answerMode ?? null;
  if (status === "refused") {
    return {
      ...base,
      status: "refused",
      sentences: [],
      citations: [],
      points: [],
      sources: [],
      answerMode: mode,
      coverageNote: "",
      traceId: snapshot.trace_id ?? base.traceId ?? null,
      incomplete: snapshot.incomplete ?? base.incomplete,
      scope: snapshot.resolved_scope
        ? (snapshot.resolved_scope.targets ?? []).map(({ kb_id, version_id }) => ({ kb_id, version_id }))
        : base.scope,
      inference: snapshot.binding ? {
        profileRevision: snapshot.binding.profile_revision ?? null,
        roles: (snapshot.binding.roles ?? []).map((role) => `${role.role}: ${role.identity.exact_tag}`),
      } : base.inference,
      refusalReason: snapshot.refusal_reason ?? base.refusalReason,
      errorCode: snapshot.error_code ?? base.errorCode,
    };
  }
  const sources = snapshot.source_evidence === undefined
    ? base.sources ?? []
    : [...new Map(snapshot.source_evidence.map((source) => [source.evidence_id, source])).values()]
      .map((source: SourceEvidence) => ({
        evidenceId: source.evidence_id,
        ref: source.ref,
        citationId: source.citation.citation_id,
        kbName: source.kb_name ?? "",
        documentTitle: source.document_title ?? "",
        selected: source.selected ?? false,
        selectionReason: source.selection_reason ?? "",
        ...(source.retrieval_score != null ? {
          retrievalScore: source.retrieval_score, channelScores: source.channel_scores,
          retrievalSources: source.retrieval_sources,
        } : {}),
      }));
  const rawCitations = [...(snapshot.citations ?? []),
    ...(snapshot.source_evidence ?? []).map((source) => source.citation)];
  let citations = base.citations;
  if (snapshot.citations !== undefined || snapshot.source_evidence !== undefined) {
    const byId = new Map<string, AnswerCitation>();
    for (const citation of rawCitations) {
      const prior = base.citations.find((item) => item.citation_id === citation.citation_id);
      byId.set(citation.citation_id, {
        ...toCitation(citation),
        detail: prior?.detail ?? null,
        detailLoading: prior?.detailLoading ?? false,
        detailError: prior?.detailError ?? null,
      });
    }
    // When enriching a legacy history row, keep existing citation controls too.
    if (snapshot.citations === undefined) {
      for (const citation of base.citations) if (!byId.has(citation.citation_id)) byId.set(citation.citation_id, citation);
    }
    citations = [...byId.values()];
  }
  const points = mode === "source_only" ? []
    : snapshot.answer_points?.length || (mode && snapshot.answer_points !== undefined)
      ? uniquePoints(snapshot.answer_points ?? [])
      : base.points ?? [];
  return {
    ...base,
    status: snapshot.status ?? base.status,
    // Legacy empty text may omit an already streamed prefix. A structured
    // result, in particular source_only, owns even an explicitly empty body.
    sentences: mode === "source_only" ? []
      : snapshot.text ? [snapshot.text]
        : mode && snapshot.text !== undefined ? [] : base.sentences,
    citations,
    points,
    sources,
    answerMode: mode,
    coverageNote: snapshot.coverage_note ?? base.coverageNote ?? "",
    traceId: snapshot.trace_id ?? base.traceId ?? null,
    incomplete: snapshot.incomplete ?? base.incomplete,
    scope: snapshot.resolved_scope
      ? (snapshot.resolved_scope.targets ?? []).map(({ kb_id, version_id }) => ({ kb_id, version_id }))
      : base.scope,
    inference: snapshot.binding ? {
      profileRevision: snapshot.binding.profile_revision ?? null,
      roles: (snapshot.binding.roles ?? []).map((role) => `${role.role}: ${role.identity.exact_tag}`),
    } : base.inference,
    refusalReason: snapshot.refusal_reason ?? base.refusalReason,
    errorCode: snapshot.error_code ?? base.errorCode,
  };
}

function uniquePoints(points: AnswerPoint[]): AnswerPoint[] {
  return [...new Map(points.map((point) => [point.point_id, {
    ...point, citation_ids: [...new Set(point.citation_ids)],
  }])).values()];
}

function toCitation(citation: {
  citation_id: string;
  chunk_id?: string;
  quote: string;
  kb_id: string;
  version_id: string;
  revision_id: string;
  revision_digest: string;
  content_hash: string;
  locator?: StructuredLocator | null;
}): AnswerCitation {
  const locator = citation.locator ?? null;
  return {
    citation_id: citation.citation_id,
    chunk_id: citation.chunk_id ?? citation.citation_id,
    quote: citation.quote,
    kb_id: citation.kb_id,
    version_id: citation.version_id,
    revision_id: citation.revision_id,
    revision_digest: citation.revision_digest,
    content_hash: citation.content_hash,
    locator: locator ? describeLocator(locator) : null,
    sourceLocator: locator,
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

export function describeLocator(locator: StructuredLocator): string {
  const heading = locator.heading?.trim() || null;
  const tableHeading = heading && /^table\s+\d+$/i.test(heading) ? null : heading;
  switch (locator.kind) {
    case "pdf_page":
      return locator.page ? `第 ${locator.page} 页` : "PDF 页";
    case "markdown_lines":
    case "text_lines":
      return locator.start_line
        ? `第 ${locator.start_line}${locator.end_line && locator.end_line !== locator.start_line ? `–${locator.end_line}` : ""} 行`
        : "行定位";
    case "word_paragraph":
      return locator.paragraph != null ? `第 ${locator.paragraph + 1} 段` : (heading ?? "Word 段落");
    case "word_table": {
      const tableIdx = locator.table ?? locator.paragraph;
      if (tableIdx != null) {
        return tableHeading ? `${tableHeading} · 表格 ${tableIdx + 1}` : `Word 表格 ${tableIdx + 1}`;
      }
      return tableHeading ?? "Word 表格";
    }
    case "excel_range":
      return [locator.sheet?.trim(), locator.cell_range?.trim()].filter(Boolean).join(" · ") || "Excel 区域";
    case "slide_page":
      return locator.page ? `第 ${locator.page} 页幻灯片` : (heading ?? "幻灯片");
    case "slide_table":
      return [
        locator.page ? `第 ${locator.page} 页幻灯片` : null,
        locator.table != null ? `表格 ${locator.table + 1}` : null,
        tableHeading,
      ].filter(Boolean).join(" · ") || "幻灯片表格";
    case "html_block":
      return heading ?? (locator.paragraph != null ? `HTML 第 ${locator.paragraph + 1} 段` : "HTML 正文");
    case "html_table":
      if (locator.table != null) {
        return tableHeading ? `${tableHeading} · 表格 ${locator.table + 1}` : `HTML 表格 ${locator.table + 1}`;
      }
      return tableHeading ?? "HTML 表格";
    case "epub_section":
      return [
        locator.page ? `第 ${locator.page} 章` : null,
        heading ?? (locator.paragraph != null ? `第 ${locator.paragraph + 1} 段` : null),
      ].filter(Boolean).join(" · ") || "电子书章节";
    case "epub_table":
      return [
        locator.page ? `第 ${locator.page} 章` : null,
        locator.table != null ? `表格 ${locator.table + 1}` : null,
        tableHeading,
      ].filter(Boolean).join(" · ") || "电子书表格";
    case "help_topic":
      return [
        locator.page ? `帮助主题 ${locator.page}` : null,
        heading ?? (locator.paragraph != null ? `第 ${locator.paragraph + 1} 段` : null),
      ].filter(Boolean).join(" · ") || "帮助主题";
    case "help_table":
      return [
        locator.page ? `帮助主题 ${locator.page}` : null,
        locator.table != null ? `表格 ${locator.table + 1}` : null,
        tableHeading,
      ].filter(Boolean).join(" · ") || "帮助表格";
    case "qa_fields":
      return "问答条目";
    default:
      return heading ?? "原文位置";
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
