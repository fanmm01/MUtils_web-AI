/**
 * WidgetController wires the view, selector and state to the shared SDK.
 * Every server call goes through @qa/client; nothing here fabricates a response.
 */

import { subscribeAnswer } from "@qa/client";
import type { AnswerEventV2, Client, InferenceSelection, RetrievalSelection } from "@qa/client";
import { createKnowledgeSelector, type KnowledgeSelector } from "./selector.js";
import {
  canSubmit,
  createState,
  describeError,
  reduce,
  type CatalogItem,
  type WidgetEvent,
  type WidgetState,
} from "./state.js";
import {
  createInferenceSelector,
  createWidgetView,
  type InferenceSelector,
  type WidgetPosition,
  type WidgetView,
} from "./view.js";

export interface ControllerOptions {
  client: Client;
  title: string;
  position: WidgetPosition;
  container: HTMLElement;
  initialSelection: RetrievalSelection | null;
  showKnowledgeSelector: boolean;
  showInferenceSelector: boolean;
}

export class WidgetController {
  private state: WidgetState;
  private readonly client: Client;
  private readonly view: WidgetView;
  private readonly selector: KnowledgeSelector | null;
  private readonly inference: InferenceSelector | null;
  private readonly cleanups: Array<() => void> = [];
  private readonly lifetime = new AbortController();
  private catalogRequested = false;
  private inferenceLoaded = false;
  private answerAbort: AbortController | null = null;

  constructor(options: ControllerOptions) {
    this.client = options.client;
    this.state = createState({ initialSelection: options.initialSelection });
    this.view = createWidgetView(
      { title: options.title, position: options.position },
      options.container,
    );
    this.selector = options.showKnowledgeSelector
      ? createKnowledgeSelector(this.state.catalog, this.state.selection, (selection) => {
          void this.applySelection(selection, false);
        })
      : null;
    if (this.selector) this.view.scope.append(this.selector.element);
    this.inference = options.showInferenceSelector ? createInferenceSelector() : null;
    if (this.inference) {
      this.view.scope.append(this.inference.element);
      this.inference.onChange(() => void this.applyInference());
    }
    this.bind();
    this.render();
  }

  open(options: { focus?: boolean } = {}): void {
    if (this.state.destroyed || this.state.open) return;
    this.dispatch({ type: "open" });
    if (options.focus ?? true) this.view.input.focus();
    if (this.selector && !this.catalogRequested) {
      this.catalogRequested = true;
      void this.loadKnowledgeCatalog();
    }
    if (this.inference && !this.inferenceLoaded) {
      this.inferenceLoaded = true;
      void this.loadInferenceProfiles();
    }
  }

  close(): void {
    if (this.state.destroyed || !this.state.open) return;
    const focusInside = this.view.root.activeElement !== null;
    this.dispatch({ type: "close" });
    if (focusInside) this.view.launcher.focus();
  }

  async loadKnowledgeCatalog(): Promise<void> {
    if (this.state.destroyed) return;
    this.dispatch({ type: "catalog/loading" });
    try {
      const page = await this.client.getKnowledgeCatalog({ signal: this.lifetime.signal });
      this.dispatch({ type: "catalog/loaded", items: toCatalogItems(page.items) });
    } catch (error) {
      this.dispatch({ type: "catalog/failed", error: describeError(error) });
    }
  }

  /** Host API: also moves the selector UI to the given selection. */
  async setSelection(selection: RetrievalSelection): Promise<void> {
    await this.applySelection(selection, true);
  }

  getSelection(): RetrievalSelection {
    return copySelection(this.state.selection);
  }

  async send(text: string): Promise<void> {
    const question = text.trim();
    if (!canSubmit(this.state, question)) return;
    const profile = this.state.inference ?? undefined;
    const requestedSelection = this.state.selection;
    this.dispatch({ type: "submit/start", question });
    try {
      let { sessionId } = this.state;
      if (!sessionId) {
      const session = await this.client.createSession(
        { selection: requestedSelection, ...(profile ? { inference: profile } : {}) },
          { signal: this.lifetime.signal },
        );
        if (this.state.destroyed) return;
        sessionId = session.session_id;
        this.dispatch({ type: "session/created", sessionId, scopeRevision: session.scope_revision });
        if (session.inference_revision !== undefined) {
          this.dispatch({ type: "inference/set", inference: session.inference, inferenceRevision: session.inference_revision });
        }
        this.dispatch({ type: "submit/session", sessionId });
        void this.client.getHistory(sessionId, { signal: this.lifetime.signal }).then((turns) => {
          this.dispatch({ type: "history/loaded", turns });
        }).catch(() => undefined);
      }
      this.dispatch({ type: "submit/session", sessionId });
      const response = await this.client.submitAnswer(
        sessionId,
        {
          question,
          ...(profile ? { inference: profile } : {}),
        },
        { idempotencyKey: newIdempotencyKey(), signal: this.lifetime.signal },
      );
      if (this.state.destroyed) return;
      const answerId = response.handle?.answer_id ?? response.answer?.answer_id;
      if (!answerId) throw new Error("服务响应缺少 answer_id");
      this.view.input.value = "";
      this.dispatch({ type: "submit/accepted", answerId });
      if (response.answer && response.answer.status !== "pending") {
        this.dispatch({ type: "answer/received", answer: response.answer });
      } else {
        await this.subscribe(answerId);
      }
    } catch (error) {
      this.dispatch({ type: "submit/failed", error: describeError(error) });
    }
  }

  /** Cancel the in-flight answer on the server, then stop streaming locally. */
  async cancelAnswer(): Promise<void> {
    const answerId = this.state.answer?.answerId;
    if (!answerId || !this.state.submitting) return;
    this.view.cancel.disabled = true;
    let cancellationConfirmed = false;
    try {
      const response = await this.client.cancelAnswer(answerId, { signal: this.lifetime.signal });
      cancellationConfirmed = response.status !== "pending";
      if (cancellationConfirmed) this.dispatch({ type: "answer/received", answer: response });
    } catch (error) {
      this.dispatch({ type: "request/failed", error: describeError(error) });
    } finally {
      if (cancellationConfirmed) {
        this.answerAbort?.abort();
        this.answerAbort = null;
      }
      this.view.cancel.disabled = false;
    }
  }

  private async loadCitation(answerId: string, citationId: string): Promise<void> {
    const answer = this.findAnswer(answerId);
    const citation = answer?.citations.find((item) => item.citation_id === citationId);
    if (!citation || citation.detailLoading) return;
    this.dispatch({ type: "citation/loading", answerId, citationId });
    try {
      const detail = await this.client.getCitation(answerId, citationId, { signal: this.lifetime.signal });
      this.dispatch({ type: "citation/loaded", answerId, citationId, detail });
    } catch (error) {
      if (!this.state.destroyed) this.dispatch({ type: "citation/failed", answerId, citationId, message: describeError(error).message });
    }
  }

  private async sendFeedback(answerId: string, rating: "like" | "dislike"): Promise<void> {
    const answer = this.findAnswer(answerId);
    if (!answer || answer.feedback || answer.feedbackPending || answer.status === "pending") return;
    const key = answer.feedbackKey ?? newIdempotencyKey();
    this.dispatch({ type: "feedback/loading", answerId, key });
    try {
      const result = await this.client.submitFeedback(answerId, {
        rating,
        idempotency_key: key,
      }, { signal: this.lifetime.signal });
      this.dispatch({ type: "feedback/sent", answerId, rating, feedbackId: result.feedback_id });
    } catch (error) {
      this.dispatch({ type: "feedback/failed", answerId });
      this.dispatch({ type: "request/failed", error: describeError(error) });
    }
  }

  private findAnswer(answerId: string) {
    return this.state.answer?.answerId === answerId
      ? this.state.answer
      : this.state.history.find((answer) => answer.answerId === answerId);
  }

  private async subscribe(answerId: string): Promise<void> {
    const local = new AbortController();
    this.answerAbort = local;
    const signal = AbortSignal.any
      ? AbortSignal.any([this.lifetime.signal, local.signal])
      : local.signal;
    await subscribeAnswer(this.client, answerId, {
      signal,
      reconnect: true,
      onEvent: (event) => {
        if (!isAnswerEvent(event)) return;
        this.dispatch({ type: "stream/event", event });
      },
      onError: (error) => {
        if (signal.aborted) return;
        this.dispatch({ type: "request/failed", error: describeError(error) });
      },
    }).catch((error) => {
      if (signal.aborted) return;
      this.dispatch({ type: "request/failed", error: describeError(error) });
    });
    if (this.answerAbort === local) this.answerAbort = null;
  }

  private inferenceProfiles: Array<{ profile_id: string; revision: string; policy_default: string }> = [];

  private async loadInferenceProfiles(): Promise<void> {
    if (this.state.destroyed || !this.inference) return;
    try {
      const page = await this.client.listProfiles({ signal: this.lifetime.signal });
      if (this.state.destroyed) return;
      this.inferenceProfiles = Array.isArray(page.items) ? page.items : [];
      // policy_default is the profile's own default policy, not a placement
      // filter. Keep the operator's chosen policy and bind the first profile;
      // the server needs a profile identity even for local_only.
      const current = this.state.inference ?? { policy: "local_only" as const, profile_id: null };
      const profileId = current.profile_id && this.inferenceProfiles.some((profile) => profile.profile_id === current.profile_id)
        ? current.profile_id
        : this.inferenceProfiles[0]?.profile_id ?? null;
      this.dispatch({ type: "inference/select", inference: { ...current, profile_id: profileId } });
      this.render();
    } catch (error) {
      if (this.state.destroyed) return;
      this.dispatch({ type: "request/failed", error: describeError(error) });
    }
  }

  private async applyInference(): Promise<void> {
    if (!this.inference) return;
    const inference: InferenceSelection | null = this.inference.read();
    if (!inference) {
      this.dispatch({ type: "selection/incomplete" });
      return;
    }
    const { sessionId, inferenceRevision } = this.state;
    if (!sessionId) {
      // Before the first question the selection is used when creating the session.
      this.dispatch({ type: "inference/select", inference });
      return;
    }
    if (inferenceRevision === null) {
      // A session exists but its server revision is not known yet; fetching it
      // keeps the next change CAS-checked instead of silently local.
      try {
        const current = await this.client.getSessionInference(sessionId, { signal: this.lifetime.signal });
        this.dispatch({ type: "inference/set", inference: current.inference, inferenceRevision: current.inference_revision });
      } catch (error) {
        this.dispatch({ type: "request/failed", error: describeError(error) });
        return;
      }
    }
    const revision = this.state.inferenceRevision;
    if (revision === null) return;
    try {
      const updated = await this.client.setSessionInference(
        sessionId,
        { inference, expected_inference_revision: revision },
        { signal: this.lifetime.signal },
      );
      this.dispatch({
        type: "inference/set",
        inference: updated.inference,
        inferenceRevision: updated.inference_revision,
      });
    } catch (error) {
      this.dispatch({ type: "request/failed", error: describeError(error) });
    }
  }

  destroy(): void {
    if (this.state.destroyed) return;
    this.answerAbort?.abort();
    this.dispatch({ type: "destroy" });
    this.lifetime.abort();
    for (const cleanup of this.cleanups.splice(0)) cleanup();
    this.view.remove();
  }

  private async applySelection(
    selection: RetrievalSelection | null,
    syncSelector: boolean,
  ): Promise<void> {
    if (this.state.destroyed) return;
    if (!selection || (selection.mode === "explicit" && selection.targets.length === 0)) {
      this.dispatch({ type: "selection/incomplete" });
      return;
    }
    if (syncSelector) this.selector?.reset(selection);
    const { sessionId, scopeRevision } = this.state;
    if (!sessionId || scopeRevision === null) {
      // No session yet: the selection becomes the new session's default.
      this.dispatch({ type: "selection/set", selection });
      return;
    }
    try {
      const session = await this.client.setSessionSelection(
        sessionId,
        { selection, expected_scope_revision: scopeRevision },
        { signal: this.lifetime.signal },
      );
      this.dispatch({
        type: "selection/set",
        selection: session.selection,
        scopeRevision: session.scope_revision,
      });
    } catch (error) {
      this.dispatch({ type: "request/failed", error: describeError(error) });
    }
  }

  private bind(): void {
    const { launcher, closeButton, form, input, root, cancel } = this.view;
    const close = (): void => {
      const restore = root.activeElement !== null;
      this.close();
      if (restore) launcher.focus();
    };
    this.listen(launcher, "click", () => (this.state.open ? close() : this.open()));
    this.listen(closeButton, "click", close);
    this.listen(cancel, "click", () => void this.cancelAnswer());
    this.listen(root, "click", (event) => {
      const target = event.target instanceof Element ? event.target.closest<HTMLElement>("[data-control]") : null;
      const turn = target?.closest<HTMLElement>("[data-answer-id]");
      const answerId = turn?.dataset.answerId;
      const citationId = target?.closest<HTMLElement>("[data-citation-id]")?.dataset.citationId;
      if (!target || !answerId) return;
      if (target.dataset.control === "like" || target.dataset.control === "dislike") {
        void this.sendFeedback(answerId, target.dataset.control === "like" ? "like" : "dislike");
      } else if (target.dataset.control === "citation" && citationId) {
        void this.loadCitation(answerId, citationId);
      }
    });
    this.listen(form, "submit", (event) => {
      event.preventDefault();
      void this.send(input.value);
    });
    this.listen(input, "keydown", (event) => {
      const key = event as KeyboardEvent;
      if (key.key === "Enter" && !key.shiftKey && !key.isComposing) {
        key.preventDefault();
        void this.send(input.value);
      }
    });
    this.listen(root, "keydown", (event) => {
      if ((event as KeyboardEvent).key === "Escape") this.close();
    });
  }

  private listen(target: EventTarget, type: string, handler: (event: Event) => void): void {
    target.addEventListener(type, handler);
    this.cleanups.push(() => target.removeEventListener(type, handler));
  }

  private dispatch(event: WidgetEvent): void {
    const next = reduce(this.state, event);
    if (next === this.state) return;
    this.state = next;
    this.render();
  }

  private render(): void {
    const { state, view, selector, inference } = this;
    view.setOpen(state.open);
    view.renderStatus(state);
    view.renderAnswers(state.history, state.answer);
    selector?.renderCatalog(state.catalog);
    selector?.renderEffective(state.selection);
    inference?.render(state.inference, this.inferenceProfiles, state.inferenceRevision);
  }
}

function isAnswerEvent(event: unknown): event is AnswerEventV2 {
  if (!event || typeof event !== "object") return false;
  const candidate = event as { answer_id?: unknown; event?: unknown };
  return typeof candidate.answer_id === "string" && typeof candidate.event === "string";
}

/** The SDK types the catalog loosely; keep only well-formed entries. */
function toCatalogItems(items: unknown): CatalogItem[] {
  if (!Array.isArray(items)) return [];
  const result: CatalogItem[] = [];
  for (const item of items) {
    if (item && typeof item === "object") {
      const { kb_id, name } = item as Record<string, unknown>;
      if (typeof kb_id === "string" && typeof name === "string") result.push({ kb_id, name });
    }
  }
  return result;
}

/** Plain copy; avoids structuredClone, which older host pages may lack. */
function copySelection(selection: RetrievalSelection): RetrievalSelection {
  if (selection.mode === "explicit") {
    return { mode: "explicit", targets: selection.targets.map((target) => ({ ...target })) };
  }
  const copy: RetrievalSelection = { ...selection };
  if (selection.candidate_kb_ids) copy.candidate_kb_ids = [...selection.candidate_kb_ids];
  return copy;
}

function newIdempotencyKey(): string {
  // randomUUID exists only in secure contexts; hosts may embed over plain HTTP.
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}
