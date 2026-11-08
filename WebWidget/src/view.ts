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
  /** Replace the streaming answer block (question + sentences + citations). */
  renderAnswer(answer: AnswerState | null): void;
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
  const emit = (): void => change?.();
  policy.addEventListener("change", emit);
  profile.addEventListener("change", emit);
  const sync = (): void => {
    const configured = policy.value === "configured";
    profile.disabled = !configured;
    note.textContent = configured
      ? "使用服务端推理配置；切换对下一轮问答生效。"
      : "仅使用本地运行时；服务端不允许回退到远程模型。";
  };
  return {
    element,
    render(current, profiles, revision) {
      policy.value = current?.policy === "configured" ? "configured" : "local_only";
      profile.replaceChildren(
        ...(profiles.length === 0
          ? [h("option", { value: "" }, "（无可用配置）")]
          : profiles.map((item) => h("option", { value: item.profile_id }, `${item.profile_id} @ ${item.revision}`))),
      );
      profile.value = current?.profile_id ?? profiles[0]?.profile_id ?? "";
      note.dataset.revision = revision === null ? "" : String(revision);
      sync();
    },
    read() {
      const configured = policy.value === "configured";
      if (configured && !profile.value) return null;
      return { policy: configured ? "configured" : "local_only", profile_id: configured ? profile.value : null };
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
    renderAnswer(answer) {
      parts.messages.querySelector(".qa-answer")?.remove();
      if (!answer) return;
      const nodes: Array<HTMLElement> = [renderMessage("user", answer.question)];
      const body = h("div", { class: "qa-answer-body" });
      if (answer.sentences.length === 0 && answer.status === "pending") {
        body.append(h("p", { class: "qa-typing" }, "正在检索并生成…"));
      } else {
        body.append(renderSafeText(answer.sentences.join("")));
      }
      if (answer.citations.length > 0) {
        const list = h("ol", { class: "qa-citations" });
        for (const citation of answer.citations) {
          list.append(
            h(
              "li",
              { "data-citation-id": citation.citation_id },
              h("blockquote", {}, renderSafeText(citation.quote)),
              h(
                "p",
                { class: "qa-citation-meta" },
                `${citation.kb_id} · ${citation.revision_id}`,
                citation.locator ? ` · ${citation.locator}` : "",
              ),
            ),
          );
        }
        body.append(h("details", { class: "qa-citation-box" }, h("summary", {}, `引用（${answer.citations.length}）`), list));
      }
      nodes.push(h("div", { class: "qa-answer" }, body));
      if (answer.status === "refused") {
        nodes.push(renderMessage("refusal", `无法回答：${answer.refusalReason ?? "证据不足"}`));
      } else if (answer.status === "failed") {
        nodes.push(renderMessage("notice", `回答失败${answer.incomplete ? "（输出不完整）" : ""}：${answer.errorCode ?? "未知错误"}`));
      } else if (answer.status === "cancelled") {
        nodes.push(renderMessage("notice", "回答已取消。"));
      }
      parts.messages.append(h("div", { class: "qa-answer" }, ...nodes));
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
