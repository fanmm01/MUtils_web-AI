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

export interface PanelParts {
  panel: HTMLElement;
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
  const messages = h("div", {
    class: "qa-messages",
    role: "log",
    "aria-live": "polite",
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
  const panel = h(
    "section",
    { id, class: "qa-panel", role: "dialog", "aria-labelledby": titleId, hidden: true },
    h(
      "header",
      { class: "qa-header" },
      h("h2", { id: titleId, class: "qa-title" }, title),
      closeButton,
    ),
    h("div", { class: "qa-body" }, scope, messages, status),
    form,
  );
  return { panel, scope, messages, status, form, input, send, cancel, closeButton };
}

/** Inference selector: local-only default or a server profile; next turn only. */
export interface InferenceSelector {
  element: HTMLElement;
  render(
    current: { policy?: string; profile_id?: string | null } | null,
    profiles: Array<{ profile_id: string; revision: string; policy_default: string }>,
    revision: number | null,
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
  const emit = (): void => { policy.dataset.touched = "true"; change?.(); };
  policy.addEventListener("change", emit);
  profile.addEventListener("change", emit);
  const sync = (): void => {
    const configured = policy.value === "configured";
    note.textContent = availableProfiles.length === 0
      ? "服务端没有提供可用的推理配置；请先在管理端创建配置。"
      : configured
        ? "按服务端推理配置的策略发送；切换对下一轮问答生效。"
        : "仅使用本地运行时；所选配置的模型仍在本机执行，服务端不允许回退到远程。";
  };
  return {
    element,
    render(current, profiles, revision) {
      availableProfiles = profiles;
      if (!policy.dataset.touched) {
        policy.value = current?.policy === "configured" ? "configured" : "local_only";
      }
      const knownProfile = profiles.some((item) => item.profile_id === profile.value);
      const wanted = current?.profile_id ?? (profiles.length === 1 ? profiles[0]?.profile_id ?? "" : "");
      profile.replaceChildren(
        ...(profiles.length === 0
          ? [h("option", { value: "" }, "（无可用配置）")]
          : profiles.map((item) => h("option", { value: item.profile_id }, `${item.profile_id} @ ${item.revision}`))),
      );
      profile.value = knownProfile ? profile.value : wanted;
      note.dataset.revision = revision === null ? "" : String(revision);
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
  options: { title: string; position: WidgetPosition },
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

  return {
    ...parts,
    host,
    root,
    launcher,
    setOpen(open) {
      parts.panel.hidden = !open;
      launcher.setAttribute("aria-expanded", String(open));
    },
    appendMessage(role, text) {
      parts.messages.append(renderMessage(role, text));
    },
    renderAnswers(history, current) {
      const active = root.activeElement;
      const answerId = active?.closest<HTMLElement>("[data-answer-id]")?.dataset.answerId;
      const citationId = active?.closest<HTMLElement>("[data-citation-id]")?.dataset.citationId;
      const control = active instanceof HTMLElement ? active.dataset.control : undefined;
      const openAnswers = new Set(
        [...parts.messages.querySelectorAll<HTMLDetailsElement>(".qa-turn[data-answer-id]")]
          .filter((turn) => turn.querySelector<HTMLDetailsElement>(".qa-citation-box")?.open)
          .map((turn) => turn.dataset.answerId ?? ""),
      );
      parts.messages.querySelectorAll(".qa-turn").forEach((node) => node.remove());
      for (const answer of [...history, ...(current ? [current] : [])]) {
        const turn = renderTurn(answer);
        if (openAnswers.has(answer.answerId)) {
          const box = turn.querySelector<HTMLDetailsElement>(".qa-citation-box");
          if (box) box.open = true;
        }
        parts.messages.append(turn);
      }
      if (answerId && control) {
        const turn = [...parts.messages.querySelectorAll<HTMLElement>("[data-answer-id]")]
          .find((node) => node.dataset.answerId === answerId);
        const target = citationId
          ? [...(turn?.querySelectorAll<HTMLElement>("[data-citation-id]") ?? [])].find((node) => node.dataset.citationId === citationId)
          : turn;
        [...(target?.querySelectorAll<HTMLElement>("[data-control]") ?? [])]
          .find((node) => node.dataset.control === control)?.focus();
      }
    },
    resetMessages,
    renderStatus({ info, error, submitting }) {
      const box = parts.status;
      box.replaceChildren();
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

function renderTurn(answer: AnswerState): HTMLElement {
  const body = h("div", { class: "qa-answer-body" });
  if (answer.sentences.length === 0 && answer.status === "pending") {
    body.append(h("p", { class: "qa-typing" }, "正在检索并生成…"));
  } else {
    body.append(renderSafeText(answer.sentences.join("")));
  }
  if (answer.citations.length > 0) {
    const list = h("ol", { class: "qa-citations" });
    for (const citation of answer.citations) {
      const detailsButton = h("button", {
        type: "button", class: "qa-link", "data-control": "citation", disabled: citation.detailLoading,
      }, citation.detailLoading ? "正在读取引用…" : citation.detail ? "刷新引用详情" : "查看引用详情");
      const item = h("li", { "data-citation-id": citation.citation_id },
        h("blockquote", {}, renderSafeText(citation.quote)),
        h("p", { class: "qa-citation-meta" }, `${citation.kb_id} · ${citation.version_id} · ${citation.revision_id}`,
          citation.locator ? ` · ${citation.locator}` : ""),
        detailsButton,
      );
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
    body.append(h("details", { class: "qa-citation-box" }, h("summary", {}, `引用（${answer.citations.length}）`), list));
  }
  const nodes: HTMLElement[] = [renderMessage("user", answer.question)];
  if (answer.scope.length) nodes.push(h("p", { class: "qa-answer-meta" },
    `实际范围：${answer.scope.map((target) => `${target.kb_id}@${target.version_id}`).join("、")}`));
  if (answer.inference) nodes.push(h("p", { class: "qa-answer-meta" },
    `推理修订：${answer.inference.profileRevision ?? "未提供"} · ${answer.inference.roles.join("、") || "无角色"}`));
  nodes.push(body);
  if (answer.status === "refused") nodes.push(renderMessage("refusal", `无法回答：${answer.refusalReason ?? "证据不足"}`));
  else if (answer.status === "failed") nodes.push(renderMessage("notice", `回答失败${answer.incomplete ? "（输出不完整）" : ""}：${answer.errorCode ?? "未知错误"}`));
  else if (answer.status === "cancelled") nodes.push(renderMessage("notice", "回答已取消。"));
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
