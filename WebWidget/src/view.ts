/**
 * Widget DOM: floating launcher, dialog panel and messages, all inside an open
 * shadow root so host-page CSS cannot restyle the widget and the widget's CSS
 * cannot leak into the host page.
 */

import { h, renderSafeText } from "./render.js";
import type { AnswerState, ErrorView } from "./state.js";
import css from "./styles.css?inline";

export type MessageRole = "notice" | "user" | "assistant" | "refusal";
export type WidgetPosition = "bottom-right" | "bottom-left";

/** DOM hooks for the citation/document preview; no request is made here. */
export interface PreviewAnchors {
  /** URL for one citation's fixed-revision reader. */
  citationUrl(answerId: string, citationId: string): string | null;
  /** URL for the full Markdown of that citation (not shown as a link by default). */
  citationMarkdownUrl(answerId: string, citationId: string): string | null;
  /** Stable identity used by the preview cache and late-response guard. */
  citationKey(answerId: string, citationId: string): string;
}

export interface PanelParts {
  panel: HTMLElement;
  /** The scrolling region that holds scope, messages and status. */
  body: HTMLElement;
  scope: HTMLElement;
  messages: HTMLElement;
  status: HTMLElement;
  form: HTMLFormElement;
  input: HTMLTextAreaElement;
  send: HTMLButtonElement;
  cancel: HTMLButtonElement;
  closeButton: HTMLButtonElement;
}

export interface StatusView {
  info: string | null;
  error: ErrorView | null;
  /** A background-load failure that survives new submits. */
  backgroundError?: ErrorView | null;
  submitting: boolean;
}

export interface WidgetView extends PanelParts {
  host: HTMLElement;
  root: ShadowRoot;
  launcher: HTMLButtonElement;
  setOpen(open: boolean): void;
  appendMessage(role: MessageRole, text: string): void;
  /** Render retained turns and the current turn; keep feedback/citation focus stable. */
  renderAnswers(history: AnswerState[], current: AnswerState | null): void;
  resetMessages(): void;
  renderStatus(status: StatusView): void;
  remove(): void;
}

let uid = 0;

export function createLauncher(title: string): HTMLButtonElement {
  return h(
    "button",
    {
      type: "button",
      class: "qa-launcher",
      "aria-label": title,
      "aria-haspopup": "dialog",
      "aria-expanded": "false",
    },
    "问",
  );
}

export function createPanel(id: string, title: string): PanelParts {
  const titleId = `${id}-title`;
  const inputId = `${id}-input`;
  const closeButton = h("button", { type: "button", class: "qa-close", "aria-label": "关闭" }, "×");
  const scope = h("section", { class: "qa-scope", "aria-label": "检索与推理范围" });
  // No live region on the container: it is rebuilt as answers stream, which
  // would make a screen reader announce the whole transcript on every delta.
  // The current turn's answer body is the live region instead (renderTurn).
  const messages = h("div", {
    class: "qa-messages",
    role: "log",
    "aria-label": "对话消息",
  });
  const status = h("div", { class: "qa-status", role: "status", "aria-live": "polite" });
  const input = h("textarea", {
    id: inputId,
    class: "qa-input",
    rows: "2",
    placeholder: "输入问题，Enter 发送，Shift+Enter 换行",
  });
  const send = h("button", { type: "submit", class: "qa-send" }, "发送");
  const cancel = h("button", { type: "button", class: "qa-cancel", hidden: true }, "取消回答");
  const form = h(
    "form",
    { class: "qa-composer" },
    h("label", { class: "qa-sr-only", for: inputId }, "问题"),
    input,
    send,
    cancel,
  );
  const body = h("div", { class: "qa-body" }, scope, messages, status);
  const panel = h(
    "section",
    { id, class: "qa-panel", role: "dialog", "aria-labelledby": titleId, hidden: true },
    h(
      "header",
      { class: "qa-header" },
      h("h2", { id: titleId, class: "qa-title" }, title),
      closeButton,
    ),
    body,
    form,
  );
  return { panel, body, scope, messages, status, form, input, send, cancel, closeButton };
}

/** Inference selector: local-only default or a server profile; next turn only. */
export interface InferenceSelector {
  element: HTMLElement;
  render(
    current: { policy?: string; profile_id?: string | null } | null,
    profiles: Array<{ profile_id: string; revision: string; policy_default: string }>,
    revision: number | null,
    /** Profile request state; only "loading" with an empty list shows a pending note. */
    state?: "idle" | "loading" | "done",
  ): void;
  read(): { policy: "local_only" | "configured"; profile_id: string | null } | null;
  onChange(handler: () => void): void;
}

export function createInferenceSelector(): InferenceSelector {
  const policy = h(
    "select",
    { name: "inference_policy", "aria-label": "推理策略" },
    h("option", { value: "local_only" }, "仅本地（local_only）"),
    h("option", { value: "configured" }, "按配置（configured）"),
  );
  const profile = h("select", { name: "inference_profile", "aria-label": "推理配置" });
  const note = h("p", { class: "qa-note", role: "note" });
  const element = h(
    "fieldset",
    { class: "qa-inference" },
    h("legend", {}, "推理配置"),
    h("label", {}, "策略 ", policy),
    h("label", {}, "配置 ", profile),
    note,
  );
  let change: (() => void) | null = null;
  let availableProfiles: Array<{ profile_id: string; revision: string; policy_default: string }> = [];
  const emit = (): void => {
    // Both controls are operator choices; remember them so a rebuild does not
    // reset a hand-picked policy or profile.
    policy.dataset.touched = "true";
    profile.dataset.touched = "true";
    change?.();
  };
  policy.addEventListener("change", emit);
  profile.addEventListener("change", emit);
  const sync = (): void => {
    const configured = policy.value === "configured";
    // The widget cannot see why the server has no profile (no runtime, nothing
    // discovered, nothing bound). Say what is observed and what to do, instead of
    // asserting a cause such as "the server does not provide one".
    note.textContent = availableProfiles.length === 0
      ? "尚未检测到可用的推理配置；请让管理员先检测运行时并创建/绑定推理配置。"
      : configured
        ? "此配置可使用外接模型生成回答；切换对下一轮问答生效。"
        : "仅使用本地运行时；所选配置的模型仍在本机执行，服务端不允许回退到远程。";
  };
  return {
    element,
    render(current, profiles, revision, state = "done") {
      availableProfiles = profiles;
      if (!policy.dataset.touched) {
        policy.value = current?.policy === "configured" ? "configured" : "local_only";
      }
      // A profile the operator picked by hand must survive rebuilds: once the
      // select has been touched, a still-listed choice wins over the state the
      // controller derived from the server.
      const knownProfile = profiles.some((item) => item.profile_id === profile.value);
      const touched = profile.dataset.touched === "true";
      const wanted = touched && knownProfile
        ? profile.value
        : current?.profile_id ?? (profiles.length === 1 ? profiles[0]?.profile_id ?? "" : "");
      const listed = profiles.some((item) => item.profile_id === wanted);
      profile.replaceChildren(
        ...(profiles.length === 0
          ? [h("option", { value: "" }, "（无可用配置）")]
          : [
            ...(!listed ? [h("option", { value: "", disabled: true }, "请选择推理配置")] : []),
            ...profiles.map((item) => h("option", { value: item.profile_id }, `${item.profile_id} @ ${item.revision}`)),
          ]),
      );
      profile.value = listed ? wanted : "";
      note.dataset.revision = revision === null ? "" : String(revision);
      if (state === "loading" && profiles.length === 0) {
        note.textContent = "正在读取服务端推理配置…";
        return;
      }
      sync();
    },
    read() {
      const selectedPolicy: "configured" | "local_only" = policy.value === "configured" ? "configured" : "local_only";
      // Policy and model identity are orthogonal: the server requires a
      // profile even for local_only, so switching policy must not drop it.
      const profile_id = profile.value || null;
      if (!profile_id) return null;
      return { policy: selectedPolicy, profile_id };
    },
    onChange(handler) {
      change = handler;
    },
  };
}

export function renderMessage(role: MessageRole, text: string): HTMLElement {
  return h("div", { class: `qa-message qa-message-${role}` }, renderSafeText(text));
}

export function createWidgetView(
  options: {
    title: string;
    position: WidgetPosition;
    previewAnchors?: PreviewAnchors;
    showRetrievalDiagnostics?: boolean;
  },
  container: HTMLElement,
): WidgetView {
  const id = `qa-widget-${++uid}`;
  const host = document.createElement("qa-widget");
  host.setAttribute("data-qa-widget", "");
  const root = host.attachShadow({ mode: "open" });
  adoptStyles(root);

  const launcher = createLauncher(options.title);
  const parts = createPanel(id, options.title);
  launcher.setAttribute("aria-controls", id);
  root.append(h("div", { class: "qa-root", "data-position": options.position }, launcher, parts.panel));
  container.append(host);

  const resetMessages = (): void => {
    parts.messages.replaceChildren(
      renderMessage("notice", "向我提问知识库中的内容；回答会附带引用，证据不足时会明确拒答。"),
    );
  };
  resetMessages();

  /** Whether the reader is already at the bottom; only then may a render scroll. */
  const nearBottom = (): boolean =>
    parts.body.scrollHeight - parts.body.scrollTop - parts.body.clientHeight < 40;
  /** Keep the newest turn visible without yanking a reader who scrolled back. */
  const scrollToLatest = (): void => {
    parts.body.scrollTop = parts.body.scrollHeight;
  };

  return {
    ...parts,
    host,
    root,
    launcher,
    setOpen(open) {
      parts.panel.hidden = !open;
      launcher.setAttribute("aria-expanded", String(open));
      if (open) scrollToLatest();
    },
    appendMessage(role, text) {
      parts.messages.append(renderMessage(role, text));
      scrollToLatest();
    },
    renderAnswers(history, current) {
      const active = root.activeElement;
      const answerId = active?.closest<HTMLElement>("[data-answer-id]")?.dataset.answerId;
      const citationId = active?.closest<HTMLElement>("[data-citation-id]")?.dataset.citationId;
      const pointId = active?.closest<HTMLElement>("[data-point-id]")?.dataset.pointId;
      const control = active instanceof HTMLElement ? active.dataset.control : undefined;
      // A streamed answer appends one render per delta; rebuild only the turn
      // that changed and leave the finished history alone.
      const keep = nearBottom();
      const openAnswers = new Set(
        [...parts.messages.querySelectorAll<HTMLDetailsElement>(".qa-turn[data-answer-id]")]
          .filter((turn) => turn.querySelector<HTMLDetailsElement>(".qa-citation-box")?.open)
          .map((turn) => turn.dataset.answerId ?? ""),
      );
      const wanted = [...history, ...(current ? [current] : [])];
      const wantedIds = new Set(wanted.map((answer) => answer.answerId));
      // Drop turns the state no longer has (e.g. a cancelled placeholder).
      for (const node of [...parts.messages.querySelectorAll<HTMLElement>(".qa-turn")]) {
        if (node.dataset.answerId === undefined || !wantedIds.has(node.dataset.answerId)) node.remove();
      }
      let previous: HTMLElement | null = null;
      for (const answer of wanted) {
        const existing = [...parts.messages.querySelectorAll<HTMLElement>(".qa-turn")]
          .find((node) => node.dataset.answerId === answer.answerId);
        const fresh = renderTurn(answer, options.previewAnchors, options.showRetrievalDiagnostics);
        if (openAnswers.has(answer.answerId)) {
          const box = fresh.querySelector<HTMLDetailsElement>(".qa-citation-box");
          if (box) box.open = true;
        }
        if (existing) existing.replaceWith(fresh);
        else if (previous) previous.after(fresh);
        else parts.messages.append(fresh);
        previous = fresh;
      }
      if (answerId && control) {
        const turn = [...parts.messages.querySelectorAll<HTMLElement>("[data-answer-id]")]
          .find((node) => node.dataset.answerId === answerId);
        [...(turn?.querySelectorAll<HTMLElement>("[data-control]") ?? [])]
          .find((node) => node.dataset.control === control
            && (!citationId || node.closest<HTMLElement>("[data-citation-id]")?.dataset.citationId === citationId)
            && (!pointId || node.closest<HTMLElement>("[data-point-id]")?.dataset.pointId === pointId))?.focus();
      }
      if (keep || current) scrollToLatest();
    },
    resetMessages,
    renderStatus({ info, error: transient, backgroundError, submitting }) {
      const box = parts.status;
      box.replaceChildren();
      // A transient action error wins; otherwise keep showing a background
      // failure so the reason for a missing configuration is never hidden.
      const error = transient ?? backgroundError ?? null;
      if (error) {
        box.dataset.kind = "error";
        box.append(h("p", { class: "qa-status-title" }, error.title), h("p", {}, error.message));
        const meta = [error.code, error.requestId && `request_id: ${error.requestId}`]
          .filter(Boolean)
          .join(" · ");
        if (meta) box.append(h("p", { class: "qa-status-meta" }, meta));
      } else {
        box.dataset.kind = "info";
        if (info) box.append(info);
      }
      parts.send.disabled = submitting;
      parts.send.textContent = submitting ? "生成中…" : "发送";
      parts.cancel.hidden = !submitting;
    },
    remove() {
      host.remove();
    },
  };
}

/** Allow only http:, https:, or safe relative paths starting with `/` or `#`. */
export function safeHttpUrl(raw: string | null | undefined): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || /[\u0000-\u001f\u007f]/.test(trimmed)) return null;
  if (trimmed.startsWith("#")) return trimmed;
  if (trimmed.startsWith("/")) {
    if (trimmed.startsWith("//") || trimmed.startsWith("/\\") || trimmed.includes("\\")) return null;
    return trimmed;
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") return trimmed;
  } catch {
    return null;
  }
  return null;
}

function citationMeta(
  answerId: string,
  citation: AnswerState["citations"][number],
  title: string,
  anchors?: PreviewAnchors,
): HTMLElement {
  const locator = citation.locator ? ` · ${citation.locator}` : "";
  const url = safeHttpUrl(anchors?.citationUrl(answerId, citation.citation_id) ?? null);
  const key = anchors?.citationKey(answerId, citation.citation_id) ?? "";
  const label = `${title}${locator}`;
  if (!url) {
    return h("p", { class: "qa-citation-meta" }, label);
  }
  const link = h(
    "a",
    {
      class: "qa-citation-location",
      href: url,
      target: "_blank",
      rel: "noopener noreferrer",
      "data-control": "citation-preview",
      "data-preview-key": key,
      "aria-label": `阅读固定版本：${label}`,
    },
    label,
  );
  const previewButton = h(
    "button",
    {
      type: "button",
      class: "qa-link qa-preview-toggle",
      "data-control": "citation-preview-open",
      "data-preview-key": key,
      "aria-label": `预览上下文：${label}`,
    },
    "预览上下文",
  );
  return h(
    "p",
    { class: "qa-citation-meta" },
    link,
    " ",
    previewButton,
  );
}

function renderTurn(
  answer: AnswerState, anchors?: PreviewAnchors, showRetrievalDiagnostics = false,
): HTMLElement {
  const body = h("div", {
    class: "qa-answer-body",
    // Only a pending answer is a live region: that is the text that changes
    // while streaming, so finished history is never re-announced.
    ...(answer.status === "pending" ? { role: "status", "aria-live": "polite", "aria-label": "正在生成回答" } : {}),
  });
  const points = answer.points ?? [];
  const sources = answer.sources ?? [];
  const structured = Boolean(answer.answerMode || points.length || sources.length);
  if (structured) body.append(h("h3", { class: "qa-section-title" }, "AI 整理"));
  if (answer.answerMode === "partial") {
    body.append(h("p", { class: "qa-note", role: "note" }, "部分整理：仅展示已核验的要点。"));
  } else if (answer.answerMode === "source_only") {
    body.append(h("p", { class: "qa-note", role: "note" }, "仅提供检索原文，未形成通过核验的 AI 整理。"));
  }
  if (answer.sentences.length === 0 && points.length === 0 && answer.status === "pending") {
    body.append(h("p", { class: "qa-typing" },
      sources.length ? "已找到相关资料，正在核验回答…" : "正在检索相关资料…"));
  } else if (points.length && answer.answerMode !== "source_only") {
    const list = h("ul", { class: "qa-answer-points" });
    for (const point of points) {
      const item = h("li", { "data-point-id": point.point_id },
        h("div", { class: "qa-answer-point-text" }, renderSafeText(point.text)));
      for (const chunkId of [...new Set(point.citation_ids)]) {
        const citationIndex = answer.citations.findIndex((citation) => (citation.chunk_id ?? citation.citation_id) === chunkId);
        const citation = answer.citations[citationIndex];
        if (!citation) continue;
        const source = sources.find((entry) => entry.citationId === citation.citation_id);
        const ref = source?.ref ?? citationIndex + 1;
        const original = h("div", {
          class: "qa-point-source", "data-citation-id": citation.citation_id,
          tabindex: "-1", role: "group", "aria-label": `引用 ${ref} 原文`,
        }, h("button", {
          type: "button", class: "qa-link", "data-control": "citation-jump",
          "data-citation-id": citation.citation_id,
          "data-point-id": point.point_id,
          "aria-label": `查看原文 ${ref}`,
        }, `[${ref}]`),
        h("blockquote", { class: "qa-point-source-quote" }, renderSafeText(citation.quote)),
        citationMeta(
          answer.answerId,
          citation,
          source?.documentTitle || citation.detail?.document_title || "原文片段",
          anchors,
        ));
        item.append(original);
      }
      list.append(item);
    }
    body.append(list);
  } else if (answer.answerMode !== "source_only") {
    body.append(renderSafeText(answer.sentences.join("")));
  }
  if (answer.coverageNote) body.append(h("p", { class: "qa-coverage-note", role: "note" }, renderSafeText(answer.coverageNote)));
  if (answer.citations.length > 0) {
    const list = h("ol", { class: "qa-citations" });
    const ordered = [...sources.map((source) => answer.citations.find((citation) => citation.citation_id === source.citationId)),
      ...answer.citations.filter((citation) => !sources.some((source) => source.citationId === citation.citation_id))]
      .filter((citation): citation is AnswerState["citations"][number] => Boolean(citation));
    for (const citation of ordered) {
      const source = sources.find((entry) => entry.citationId === citation.citation_id);
      const adopted = answer.answerMode !== "source_only"
        && points.some((point) => point.citation_ids.includes(citation.chunk_id ?? citation.citation_id));
      const detailsButton = h("button", {
        type: "button", class: "qa-link", "data-control": "citation", disabled: citation.detailLoading,
      }, citation.detailLoading ? "正在读取引用…" : citation.detail ? "刷新引用详情" : "查看引用详情");
      const item = h("li", { "data-citation-id": citation.citation_id, tabindex: "-1" },
        ...(source ? [
          h("p", { class: "qa-citation-meta" },
            `[${source.ref}] ${source.documentTitle || citation.detail?.document_title || "文档（未提供标题）"} · ${source.kbName || citation.detail?.kb_name || citation.kb_id}`),
          h("p", { class: "qa-citation-meta" },
            source.selected ? adopted ? "已被整理采用" : "已选资料（尚无通过的整理引用）" : "检索候选（未采用）",
            source.selectionReason ? ` · ${source.selectionReason}` : ""),
        ] : []),
        h("blockquote", {}, renderSafeText(citation.quote)),
        citationMeta(
          answer.answerId,
          citation,
          source?.documentTitle || citation.detail?.document_title || "文档（未提供标题）",
          anchors,
        ),
        h("p", { class: "qa-citation-meta" }, `${citation.kb_id} · ${citation.version_id} · ${citation.revision_id}`),
        detailsButton,
      );
      if (showRetrievalDiagnostics && source?.retrievalScore != null) {
        const labels: Record<string, string> = {
          keyword: "BM25", dense: "Dense", vector: "Dense", rerank: "Rerank",
        };
        const names = new Set([
          ...(source.retrievalSources ?? []), ...Object.keys(source.channelScores ?? {}),
        ]);
        const channels = [...names].map((channel) => {
          const score = source.channelScores?.[channel];
          return (labels[channel] ?? channel) + (score != null ? " " + score.toFixed(4) : "");
        });
        const diagnostics = ["检索得分 " + source.retrievalScore.toFixed(4), ...channels];
        item.append(h("p", { class: "qa-citation-meta" }, diagnostics.join(" · ")));
      }
      if (citation.detail) {
        item.append(h("dl", { class: "qa-citation-detail" },
          h("dt", {}, "知识库"), h("dd", {}, citation.detail.kb_name),
          h("dt", {}, "文档"), h("dd", {}, citation.detail.document_title),
          h("dt", {}, "版本 / 修订"), h("dd", {}, `${citation.detail.citation.version_id} / ${citation.detail.citation.revision_id}`),
          h("dt", {}, "修订摘要"), h("dd", {}, citation.detail.citation.revision_digest),
          h("dt", {}, "内容摘要"), h("dd", {}, citation.detail.citation.content_hash),
        ));
      }
      if (citation.detailError) item.append(h("p", { class: "qa-detail-error", role: "alert" }, citation.detailError));
      list.append(item);
    }
    body.append(h("details", { class: "qa-citation-box" },
      h("summary", {}, `${structured ? "检索原文" : "引用"}（${ordered.length}）`), list));
  }
  const nodes: HTMLElement[] = [renderMessage("user", answer.question)];
  if (answer.scope.length) nodes.push(h("p", { class: "qa-answer-meta" },
    `实际范围：${answer.scope.map((target) => `${target.kb_id}@${target.version_id}`).join("、")}`));
  if (answer.inference) nodes.push(h("p", { class: "qa-answer-meta" },
    `推理修订：${answer.inference.profileRevision ?? "未提供"} · ${answer.inference.roles.join("、") || "无角色"}`));
  nodes.push(body);
  if (answer.status === "refused") {
    const reasons: Record<string, string> = {
      no_evidence: "当前知识库没有足够资料回答这个问题。",
      conflicting_evidence: "当前资料存在冲突，请补充适用条件或说明要以哪份资料为准。",
      needs_clarification: "请补充你要查询的对象或适用条件。",
      unsupported_calculation: "当前只支持由原文验证的一次同单位整数加减。",
      insufficient_calculation_evidence: "当前资料缺少可核验的计算数值或条件。",
    };
    const reason = answer.refusalReason ?? "证据不足";
    nodes.push(renderMessage("refusal", `无法回答：${reasons[reason] ?? reason}`));
  }
  else if (answer.status === "failed") {
    const reasons: Record<string, string> = {
      PROVIDER_UNAVAILABLE: "模型服务暂时不可用，暂时无法完成回答。请稍后重试。",
      MODEL_UNAVAILABLE: "当前配置的模型不可用，请联系管理员检查模型配置。",
      MODEL_CAPABILITY_MISSING: "当前配置缺少问答所需的模型能力，请联系管理员。",
      MODEL_CHANGED: "模型配置已变化，请重新选择模型后再试。",
      INFERENCE_POLICY_VIOLATION: "当前推理策略无法使用所选模型，请检查配置。",
      STREAM_DISCONNECTED: "与问答服务的连接已中断，请稍后查看结果。",
    };
    const message = reasons[answer.errorCode ?? ""] ?? "暂时无法完成回答，请稍后重试。";
    const prefix = answer.incomplete ? "输出不完整，已保留中断前核验的内容。" : "";
    nodes.push(renderMessage("notice", `${message}${prefix}`));
  }
  else if (answer.status === "cancelled") nodes.push(renderMessage("notice", answer.incomplete ? "回答已取消（输出不完整）。" : "回答已取消。"));
  if (answer.answerId && ["completed", "refused"].includes(answer.status)) {
    const actions = h("div", { class: "qa-feedback" },
      h("button", { type: "button", "data-control": "like", disabled: answer.feedbackPending || Boolean(answer.feedback) }, "有帮助"),
      h("button", { type: "button", "data-control": "dislike", disabled: answer.feedbackPending || Boolean(answer.feedback) }, "需改进"),
    );
    if (answer.feedback) actions.append(h("span", { role: "status" }, `已记录${answer.feedback.rating === "like" ? "认可" : "不认可"}反馈`));
    nodes.push(actions);
  }
  return h("article", { class: "qa-turn", "data-answer-id": answer.answerId, "aria-label": `问题：${answer.question}` }, ...nodes);
}

function adoptStyles(root: ShadowRoot): void {
  try {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(css);
    root.adoptedStyleSheets = [sheet];
    return;
  } catch {
    // Engines without constructable stylesheets get a <style> inside the shadow root.
  }
  root.append(h("style", {}, css));
}
