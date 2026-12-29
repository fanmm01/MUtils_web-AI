/**
 * WidgetController wires the view, selector and state to the shared SDK.
 * Every server call goes through @qa/client; nothing here fabricates a response.
 */

import { subscribeAnswer } from "@qa/client";
import type { AnswerEventV2, Client, InferenceSelection, RetrievalSelection } from "@qa/client";
import { createKnowledgeSelector, type KnowledgeSelector } from "./selector.js";
import { createPreviewController, type PreviewController, type PreviewData } from "./preview.js";
import {
  canSubmit,
  createState,
  describeError,
  reduce,
  type CatalogItem,
  type ErrorView,
  type WidgetEvent,
  type WidgetState,
} from "./state.js";
import {
  createInferenceSelector,
  createWidgetView,
  type InferenceSelector,
  type PreviewAnchors,
  type WidgetPosition,
  type WidgetView,
} from "./view.js";

export interface ControllerOptions {
  client: Client;
  title: string;
  position: WidgetPosition;
  container: HTMLElement;
  initialSelection: RetrievalSelection | null;
  initialInference?: InferenceSelection | null;
  showKnowledgeSelector: boolean;
  showInferenceSelector: boolean;
  showRetrievalDiagnostics?: boolean;
}

export class WidgetController {
  private state: WidgetState;
  private readonly client: Client;
  private readonly view: WidgetView;
  private readonly preview: PreviewController;
  private readonly previewAnchors: PreviewAnchors;
  private readonly selector: KnowledgeSelector | null;
  private readonly inference: InferenceSelector | null;
  private readonly cleanups: Array<() => void> = [];
  private readonly lifetime = new AbortController();
  private catalogRequested = false;
  private inferenceLoaded = false;
  /** idle until the first profile request starts; only "loading" is optimistic. */
  private profilesState: "idle" | "loading" | "done" = "idle";
  /** True only when listProfiles succeeded; a failed list proves nothing. */
  private profileListLoaded = false;
  private answerAbort: AbortController | null = null;
  /** In-flight profile load; a submit must not race it or the server sees no profile. */
  private profilesReady: Promise<void> = Promise.resolve();
  /** In-flight session scope/inference patches; a submit must wait for them. */
  private pendingChanges: Promise<unknown>[] = [];
  private failedSelectionChange = false;
  private failedInferenceChange = false;
  private lastChangeError: ErrorView | null = null;
  private selectionGeneration = 0;
  private inferenceGeneration = 0;
  /** Reserve a submit before awaiting patches to prevent concurrent Enter presses. */
  private startingSend = false;

  constructor(options: ControllerOptions) {
    this.client = options.client;
    this.state = createState(options);
    this.preview = createPreviewController();
    this.previewAnchors = {
      citationUrl: (answerId, citationId) =>
        this.client.getCitationDocumentUrl(answerId, citationId),
      citationMarkdownUrl: (answerId, citationId) =>
        this.client.getCitationMarkdownUrl(answerId, citationId),
      citationKey: (answerId, citationId) => `${answerId}:${citationId}`,
    };
    this.view = createWidgetView(
      {
        title: options.title,
        position: options.position,
        previewAnchors: this.previewAnchors,
        showRetrievalDiagnostics: options.showRetrievalDiagnostics,
      },
      options.container,
    );
    this.view.root.append(this.preview.element);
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
      this.profilesState = "loading";
      this.profilesReady = this.loadInferenceProfiles();
      // A submit may await this promise; without a listener here a rejection
      // would surface as an unhandled rejection when no send is in flight.
      void this.profilesReady.catch(() => undefined);
    }
  }

  close(): void {
    if (this.state.destroyed || !this.state.open) return;
    const focusInside = this.view.root.activeElement !== null;
    this.preview.hide(undefined, { immediate: true });
    this.dispatch({ type: "close" });
    if (focusInside) this.view.launcher.focus();
  }

  async loadKnowledgeCatalog(): Promise<void> {
    if (this.state.destroyed) return;
    this.dispatch({ type: "catalog/loading" });
    const items: CatalogItem[] = [];
    const seen = new Set<string>();
    let cursor: string | null = null;
    try {
      do {
        const page = await this.client.getKnowledgeCatalog({
          signal: this.lifetime.signal,
          ...(cursor ? { query: { cursor } } : {}),
        });
        if (this.state.destroyed || this.lifetime.signal.aborted) return;
        items.push(...toCatalogItems(page.items));
        cursor = page.next_cursor ?? null;
        if (cursor && seen.has(cursor)) throw new Error("知识库目录返回了重复分页游标。");
        if (cursor) seen.add(cursor);
      } while (cursor);
      this.dispatch({ type: "catalog/loaded", items });
    } catch (error) {
      if (!this.state.destroyed && !this.lifetime.signal.aborted) {
        this.dispatch({ type: "catalog/failed", error: describeError(error) });
      }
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
    if (this.startingSend || !canSubmit(this.state, question)) return;
    this.startingSend = true;
    try {
      // Wait until every in-flight profile/scope/model update settles. A failed
      // update must not silently send using the old server-side binding. A
      // failed *profile load* is different: it tells us nothing about what the
      // server will accept, so it is reported and the submit still goes out —
      // the server's own answer (e.g. 501 in scaffold mode) is authoritative.
      if (this.inferenceLoaded) {
        try {
          await this.profilesReady;
        } catch (error) {
          if (this.state.destroyed) return;
          // Background failure: a later submit must not clear it.
          this.dispatch({ type: "background/failed", error: describeError(error) });
        }
      }
      while (this.pendingChanges.length > 0) {
        // allSettled never rejects; a rejected change is surfaced by the
        // failedSelectionChange/failedInferenceChange guards below.
        await Promise.allSettled([...this.pendingChanges]);
      }
      if (this.state.destroyed) return;
      if (this.failedSelectionChange || this.failedInferenceChange) {
        // The status area shows the error, so the guard must replace it with an
        // error that names the actual consequence: nothing was sent.
        const cause = this.lastChangeError;
        this.dispatch({
          type: "send/blocked",
          error: {
            title: "未发送问题",
            message: "范围或推理配置更新失败，问题未发送；请重新选择并确认更新成功后重试。",
            ...(cause?.code ? { code: cause.code } : {}),
            ...(cause?.requestId ? { requestId: cause.requestId } : {}),
            notImplemented: false,
          },
        });
        return;
      }
      if (!canSubmit(this.state, question)) return;
      const profile = this.state.inference ?? undefined;
      // A successful list lets the widget report an unavailable profile before
      // submitting. If the list request failed, let the server decide.
      if (this.inference && this.profileListLoaded &&
        !this.inferenceProfiles.some((item) => item.profile_id === profile?.profile_id)) {
        this.dispatch({
          type: "send/blocked",
          error: {
            title: "未发送问题",
            message: this.inferenceProfiles.length
              ? "当前推理配置不可用；请选择可用的配置后再提问。"
              : "服务端没有可用的推理配置；请先在管理端创建配置后再提问。",
            notImplemented: false,
          },
        });
        return;
      }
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
          this.dispatch({
            type: "session/created",
            sessionId,
            scopeRevision: session.scope_revision,
            ...(session.inference_revision !== undefined
              ? { inference: session.inference, inferenceRevision: session.inference_revision }
              : {}),
          });
          this.dispatch({ type: "submit/session", sessionId });
          void this.client.getHistory(sessionId, { signal: this.lifetime.signal }).then((turns) => {
            this.dispatch({ type: "history/loaded", turns });
          }).catch(() => undefined);
        }
        this.dispatch({ type: "submit/session", sessionId });
        const response = await this.client.submitAnswer(
          sessionId,
          { question, ...(profile ? { inference: profile } : {}) },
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
        // A cancelled request is not a failure the reader can act on: the answer
        // was either destroyed with the widget or cancelled by the operator.
        if (!this.state.destroyed && !isAbortError(error)) {
          this.dispatch({ type: "submit/failed", error: describeError(error) });
        }
      }
    } finally {
      this.startingSend = false;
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
      const detail = await this.client.getCitation(answerId, citation.citation_id, { signal: this.lifetime.signal });
      this.dispatch({ type: "citation/loaded", answerId, citationId, detail });
    } catch (error) {
      if (!this.state.destroyed) this.dispatch({ type: "citation/failed", answerId, citationId, message: describeError(error).message });
    }
  }

  private async sendFeedback(answerId: string, rating: "like" | "dislike"): Promise<void> {
    const answer = this.findAnswer(answerId);
    if (!answer || answer.feedback || answer.feedbackPending || answer.status === "pending") return;
    // Reuse the key only for a retry of the same rating; the server treats the
    // same key with a different rating as a conflicting request.
    const key = answer.feedbackKey && answer.feedbackRating === rating ? answer.feedbackKey : newIdempotencyKey();
    this.dispatch({ type: "feedback/loading", answerId, key, rating });
    try {
      const result = await this.client.submitFeedback(answerId, {
        rating,
        idempotency_key: key,
      }, { signal: this.lifetime.signal });
      this.dispatch({ type: "feedback/sent", answerId, rating, feedbackId: result.feedback_id });
    } catch (error) {
      this.dispatch({ type: "feedback/failed", answerId, key, rating });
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
    let sawTerminal = false;
      await subscribeAnswer(this.client, answerId, {
        signal,
        reconnect: true,
        // A stream that keeps ending early or failing must eventually give up;
        // otherwise the turn stays "pending" and the composer stays disabled.
        maxRetries: 5,
      onEvent: (event) => {
        if (!isAnswerEvent(event)) return;
        if (TERMINAL_EVENTS.has(event.event)) sawTerminal = true;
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
    if (!sawTerminal && !signal.aborted) {
      // The stream gave up (permanent error or retry budget) without a terminal
      // event; leaving the turn pending would keep the composer disabled.
      this.dispatch({ type: "stream/ended", answerId });
    }
  }

  private inferenceProfiles: Array<{ profile_id: string; revision: string; policy_default: string }> = [];

  private async loadInferenceProfiles(): Promise<void> {
    if (this.state.destroyed || !this.inference) return;
    try {
      this.render();
      const page = await this.client.listProfiles({ signal: this.lifetime.signal });
      if (this.state.destroyed) return;
      this.inferenceProfiles = Array.isArray(page.items) ? page.items : [];
      this.profileListLoaded = true;
      // Keep an explicit host or operator choice even if it is unavailable.
      const current = this.state.inference ?? { policy: "local_only" as const, profile_id: null };
      const profileId = current.profile_id ?? this.inferenceProfiles[0]?.profile_id ?? null;
      this.dispatch({ type: "inference/select", inference: { ...current, profile_id: profileId } });
      this.render();
    } catch (error) {
      if (this.state.destroyed) return;
      this.dispatch({ type: "background/failed", error: describeError(error) });
      // Also propagate so a submit waiting on this load learns nothing usable
      // arrived; the send path reports it as "nothing was sent" instead of
      // proceeding with an empty profile list.
      throw error;
    } finally {
      this.profilesState = "done";
      if (!this.state.destroyed) this.render();
    }
  }

  private trackChange(promise: Promise<unknown>): Promise<void> {
    this.pendingChanges.push(promise);
    const forget = (): void => {
      const index = this.pendingChanges.indexOf(promise);
      if (index >= 0) this.pendingChanges.splice(index, 1);
    };
    void promise.then(forget, forget);
    return promise.then(() => undefined);
  }

  private async applyInference(): Promise<void> {
    if (!this.inference) return;
    const inference: InferenceSelection | null = this.inference.read();
    if (!inference) {
      this.failedInferenceChange = true;
      this.dispatch({ type: "selection/incomplete", info: "请先选择可用的推理配置；在选定前不会发送问题。" });
      return;
    }
    await this.trackChange(this.applyInferenceNow(inference));
  }

  private async applyInferenceNow(inference: InferenceSelection): Promise<void> {
    const generation = ++this.inferenceGeneration;
    const { sessionId, inferenceRevision } = this.state;
    if (!sessionId) {
      // Before the first question the selection is used when creating the session.
      this.failedInferenceChange = false;
      this.lastChangeError = null;
      this.dispatch({ type: "inference/select", inference });
      return;
    }
    // The visible choice is pending until a server CAS succeeds. If it fails,
    // keep a guard in place rather than submitting with the previous binding.
    this.failedInferenceChange = true;
    if (inferenceRevision === null) {
      try {
        const current = await this.client.getSessionInference(sessionId, { signal: this.lifetime.signal });
        if (this.state.destroyed || generation !== this.inferenceGeneration) return;
        this.dispatch({ type: "inference/set", inference: current.inference, inferenceRevision: current.inference_revision });
      } catch (error) {
        if (!this.state.destroyed && generation === this.inferenceGeneration) {
          this.failedInferenceChange = true;
          this.lastChangeError = describeError(error);
          this.dispatch({ type: "request/failed", error: this.lastChangeError });
        }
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
      // Same rule as the scope patch: an accepted inference revision is the
      // server's truth even if a newer request superseded this one. Keep the
      // displayed revision monotonic instead of dropping a confirmed update,
      // but only clear the failure guard when this is still the latest request.
      if (this.state.destroyed) return;
      const revisionNow = this.state.inferenceRevision;
      if (revisionNow !== null && updated.inference_revision < revisionNow) return;
      const isLatest = generation === this.inferenceGeneration;
      if (isLatest) {
        this.failedInferenceChange = false;
        this.lastChangeError = null;
      }
      this.dispatch({
        type: "inference/set",
        inference: updated.inference,
        inferenceRevision: updated.inference_revision,
        ...(isLatest ? {} : { preserveError: true }),
      });
    } catch (error) {
      if (!this.state.destroyed && generation === this.inferenceGeneration) {
        this.failedInferenceChange = true;
        this.lastChangeError = describeError(error);
        this.dispatch({ type: "request/failed", error: this.lastChangeError });
      }
    }
  }

  destroy(): void {
    if (this.state.destroyed) return;
    this.answerAbort?.abort();
    this.preview.destroy();
    this.dispatch({ type: "destroy" });
    this.lifetime.abort();
    for (const cleanup of this.cleanups.splice(0)) cleanup();
    this.view.remove();
  }

  private async applySelection(
    selection: RetrievalSelection | null,
    syncSelector: boolean,
  ): Promise<void> {
    return this.trackChange(this.applySelectionNow(selection, syncSelector));
  }

  private async applySelectionNow(
    selection: RetrievalSelection | null,
    syncSelector: boolean,
  ): Promise<void> {
    if (this.state.destroyed) return;
    const generation = ++this.selectionGeneration;
    if (!selection || (selection.mode === "explicit" && selection.targets.length === 0)) {
      this.dispatch({ type: "selection/incomplete" });
      return;
    }
    const nextSelection = copySelection(selection);
    if (syncSelector) this.selector?.reset(nextSelection);
    const { sessionId, scopeRevision } = this.state;
    if (!sessionId || scopeRevision === null) {
      // No session yet: the selection becomes the new session's default.
      this.failedSelectionChange = false;
      this.lastChangeError = null;
      this.dispatch({ type: "selection/set", selection: nextSelection });
      return;
    }
    // A new requested scope is not effective until the server confirms its CAS.
    this.failedSelectionChange = true;
    try {
      const session = await this.client.setSessionSelection(
        sessionId,
        { selection: nextSelection, expected_scope_revision: scopeRevision },
        { signal: this.lifetime.signal },
      );
      // The server is authoritative even when a newer request superseded this
      // one: adopt a monotonic revision, but only clear the failure guard when
      // this response still belongs to the latest requested generation.
      if (this.state.destroyed) return;
      const revisionNow = this.state.scopeRevision;
      if (revisionNow !== null && session.scope_revision < revisionNow) return;
      const isLatest = generation === this.selectionGeneration;
      if (isLatest) {
        this.failedSelectionChange = false;
        this.lastChangeError = null;
      }
      this.dispatch({
        type: "selection/set",
        selection: copySelection(session.selection),
        scopeRevision: session.scope_revision,
        ...(isLatest ? {} : { preserveError: true }),
      });
    } catch (error) {
      if (!this.state.destroyed && generation === this.selectionGeneration) {
        this.failedSelectionChange = true;
        this.lastChangeError = describeError(error);
        this.dispatch({ type: "request/failed", error: this.lastChangeError });
      }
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
      if (target.dataset.control === "citation-preview" && target.dataset.previewKey) {
        // A link performs native navigation (including middle/Ctrl click); only
        // the explicit touch/keyboard button opens the inline preview.
        if (target instanceof HTMLAnchorElement) return;
        event.preventDefault();
        void this.openCitationPreview(answerId, target);
      } else if (
        target.dataset.control === "citation-preview-open"
        && target.dataset.previewKey
      ) {
        event.preventDefault();
        void this.openCitationPreview(answerId, target);
      } else if (target.dataset.control === "citation-jump" && citationId) {
        const source = target.closest<HTMLElement>(".qa-point-source")
          ?? [...(turn?.querySelectorAll<HTMLElement>(".qa-citations > li[data-citation-id]") ?? [])]
            .find((item) => item.dataset.citationId === citationId);
        const box = source?.closest<HTMLDetailsElement>("details");
        if (box) box.open = true;
        source?.focus();
        source?.scrollIntoView?.({ block: "nearest" });
      } else if (target.dataset.control === "like" || target.dataset.control === "dislike") {
        void this.sendFeedback(answerId, target.dataset.control === "like" ? "like" : "dislike");
      } else if (target.dataset.control === "citation" && citationId) {
        void this.loadCitation(answerId, citationId);
      }
    });
    // Hover and keyboard focus share one delayed lifecycle. Delegation keeps it
    // working after renderAnswers replaces a turn node.
    this.listen(root, "pointerover", (event) => {
      const target = event.target instanceof Element
        ? event.target.closest<HTMLElement>('[data-control="citation-preview"]')
        : null;
      if (!(target instanceof HTMLAnchorElement) || !target.dataset.previewKey) return;
      const answerId = target.closest<HTMLElement>("[data-answer-id]")?.dataset.answerId;
      if (!answerId) return;
      this.preview.show(target, () => this.fetchCitationPreview(answerId, target));
    });
    this.listen(root, "pointerout", (event) => {
      const target = event.target instanceof Element
        ? event.target.closest<HTMLElement>('[data-control="citation-preview"]')
        : null;
      if (target instanceof HTMLAnchorElement) this.preview.hide(target);
    });
    this.listen(root, "focusin", (event) => {
      const target = event.target instanceof Element
        ? event.target.closest<HTMLElement>('[data-control="citation-preview"]')
        : null;
      if (!(target instanceof HTMLAnchorElement) || !target.dataset.previewKey) return;
      const answerId = target.closest<HTMLElement>("[data-answer-id]")?.dataset.answerId;
      if (!answerId) return;
      this.preview.show(target, () => this.fetchCitationPreview(answerId, target));
    });
    this.listen(root, "focusout", (event) => {
      const target = event.target instanceof Element
        ? event.target.closest<HTMLElement>('[data-control="citation-preview"]')
        : null;
      if (target instanceof HTMLAnchorElement) this.preview.hide(target);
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
      if ((event as KeyboardEvent).key !== "Escape") return;
      if (!this.preview.element.hidden) {
        event.stopPropagation();
        this.preview.hide(undefined, { immediate: true });
        return;
      }
      this.close();
    });
  }

  private async openCitationPreview(answerId: string, anchor: HTMLElement): Promise<void> {
    this.preview.show(anchor, () => this.fetchCitationPreview(answerId, anchor));
  }

  private async fetchCitationPreview(
    answerId: string,
    anchor: HTMLElement,
  ): Promise<PreviewData> {
    const key = anchor.dataset.previewKey ?? "";
    const citationId =
      anchor.closest<HTMLElement>("[data-citation-id]")?.dataset.citationId
      ?? (key.startsWith(`${answerId}:`) ? key.slice(answerId.length + 1) : key.slice(key.indexOf(":") + 1));
    const citation = this.findAnswer(answerId)?.citations.find(
      (item) => item.citation_id === citationId,
    );
    if (!citation) throw new Error("引用已不在当前回答中。");
    const detail = await this.client.getCitation(answerId, citation.citation_id, {
      signal: this.lifetime.signal,
    });
    const context = detail.context;
    if (!context) {
      return { status: "unavailable", message: "服务端未提供该引用的阅读上下文。" };
    }
    return context as PreviewData;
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
    view.renderStatus({ info: state.info, error: state.error, backgroundError: state.backgroundError, submitting: state.submitting });
    view.renderAnswers(state.history, state.answer);
    selector?.renderCatalog(state.catalog);
    selector?.renderEffective(state.selection);
    inference?.render(state.inference, this.inferenceProfiles, state.inferenceRevision, this.profilesState);
  }
}

function isAnswerEvent(event: unknown): event is AnswerEventV2 {
  if (!event || typeof event !== "object") return false;
  const candidate = event as { answer_id?: unknown; event?: unknown };
  return typeof candidate.answer_id === "string" && typeof candidate.event === "string";
}

const TERMINAL_EVENTS: ReadonlySet<string> = new Set([
  "answer.completed",
  "answer.refused",
  "answer.failed",
  "answer.cancelled",
]);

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

/** A cancelled request surfaces as an AbortError from the SDK or the platform. */
function isAbortError(error: unknown): boolean {
  // Reading `.name` runs a getter on an arbitrary thrown value, which may throw;
  // a failed classification must be "not an abort", never a second crash.
  try {
    return typeof error === "object" && error !== null
      && (error as { name?: unknown }).name === "AbortError";
  } catch {
    return false;
  }
}
