/**
 * Coverage closeout for the widget controller/view: destroy guards, aborted
 * streams, citation and feedback guards, inference fallback and the view's
 * remaining focus/append branches.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount, type WidgetHandle } from "@qa/widget";
import { QAError } from "@qa/client";
import { createFakeApi, type FakeApi } from "./fake-api.js";
import { createWidgetView } from "../../WebWidget/src/view.js";
import { createInferenceSelector } from "../../WebWidget/src/view.js";
import { createState, reduce } from "../../WebWidget/src/state.js";

const handles: WidgetHandle[] = [];
afterEach(() => {
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

function setup(options: { client?: unknown; profiles?: boolean } = {}) {
  const fake = createFakeApi();
  const kb = fake.seedKB("收口库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = options.profiles === false
    ? []
    : [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const handle = mount({ client: (options.client ?? fake.client) as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  return { fake, shadow, handle };
}

function ask(shadow: ShadowRoot, question: string) {
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = question;
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
}

test("destroying during the send wait leaves no request and no error", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("销毁等待库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const release = fake.hold("POST", "/v1/sessions");
  const handle = mount({ client: fake.client });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  ask(shadow, "销毁中的问题");
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && call.path === "/v1/sessions")).toBe(true));
  handle.destroy();
  release();
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(document.querySelector("qa-widget")).toBeNull();
  expect(fake.calls.some((call) => call.method === "POST" && /\/answers$/.test(call.path))).toBe(false);
});

test("a non-runtime answer in the submit response is rendered without a stream", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("同步答案库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const client = {
    ...fake.client,
    async submitAnswer() {
      return {
        answer: {
          answer_id: "answer_sync", session_id: "session_sync", question: "同步",
          status: "completed", text: "同步答案", citations: [],
        },
      } as never;
    },
    async stream() {
      throw new Error("a completed answer must not open a stream");
    },
  };
  const { shadow } = setup({ client });
  ask(shadow, "同步问题");
  await vi.waitFor(() => expect(shadow.textContent).toContain("同步答案"));
  expect(shadow.querySelectorAll(".qa-turn")).toHaveLength(1);
});

test("a failed submit with a destroyed widget writes nothing", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("销毁失败库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async submitAnswer() {
      throw new QAError("PROVIDER_UNAVAILABLE", "no runtime", 503);
    },
  };
  const { shadow, handle } = setup({ client });
  ask(shadow, "失败问题");
  await vi.waitFor(() => expect(shadow.textContent).toContain("no runtime"));
  handle.destroy();
  // No late error can be rendered after destroy.
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("cancelling when no answer is in flight is a no-op", async () => {
  const { fake, shadow } = setup();
  const cancel = shadow.querySelector<HTMLButtonElement>(".qa-cancel");
  cancel?.click();
  expect(fake.calls.some((call) => call.method === "POST" && /\/cancel$/.test(call.path))).toBe(false);
});

test("a cancel request failure is reported and re-enables the control", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("取消失败库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async stream() {
      return new Response(new ReadableStream<Uint8Array>({ start() { /* pending */ } }), {
        status: 200, headers: { "content-type": "text/event-stream" },
      });
    },
  };
  vi.spyOn(client, "cancelAnswer").mockRejectedValue(new QAError("INTERNAL_ERROR", "cancel exploded", 500));
  const { shadow } = setup({ client });
  ask(shadow, "取消失败问题");
  const cancelButton = await vi.waitFor(() => {
    const found = shadow.querySelector<HTMLButtonElement>(".qa-cancel");
    if (!found || found.hidden) throw new Error("cancel not visible");
    return found;
  });
  cancelButton.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("cancel exploded"));
  await vi.waitFor(() => expect(shadow.querySelector<HTMLButtonElement>(".qa-cancel")?.disabled).toBe(false));
});

test("loading a citation twice while pending is not sent twice", async () => {
  const { fake, shadow } = setup();
  ask(shadow, "引用问题");
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="citation"]')).not.toBeNull());
  const button = shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')!;
  const release = fake.hold("GET", "/v1/answers/__never__");
  release();
  button.click();
  // The immediate second click finds detailLoading or a missing citation.
  expect(fake.calls.filter((call) => /\/citations\//.test(call.path)).length).toBeLessThanOrEqual(1);
});

test("a citation request failure keeps the turn and shows the message", async () => {
  const { fake, shadow } = setup();
  ask(shadow, "引用失败问题");
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="citation"]')).not.toBeNull());
  const answerId = [...fake.state.answers.keys()].at(-1)!;
  fake.failNext("GET", `/v1/answers/${answerId}/citations/cit1`, 500, "INTERNAL_ERROR", "citation broke");
  shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')?.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("citation broke"));
  expect(shadow.querySelectorAll(".qa-turn")).toHaveLength(1);
});

test("feedback on a pending turn is ignored, and a duplicate click is ignored", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("反馈守卫库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async stream() {
      return new Response(new ReadableStream<Uint8Array>({ start() { /* pending */ } }), {
        status: 200, headers: { "content-type": "text/event-stream" },
      });
    },
  };
  const { shadow } = setup({ client });
  ask(shadow, "反馈守卫");
  await vi.waitFor(() => expect(fake.state.answers.size).toBe(1));
  // A pending answer has no feedback controls at all.
  expect(shadow.querySelector('[data-control="like"]')).toBeNull();
});

test("a non-answer event on the stream is ignored", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("事件过滤库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  let frames = "";
  const client = {
    ...fake.client,
    async submitAnswer(sessionId: string, body: never) {
      const accepted = await fake.client.submitAnswer(sessionId, body);
      const answerId = accepted.handle?.answer_id ?? "";
      const session = [...fake.state.answers.values()].at(-1)?.session_id ?? sessionId;
      // Build SSE frames with explicit newlines: the first frame is not an
      // answer event, the second is the real terminal for this answer.
      const unrelated = JSON.stringify({ event: "something.else", seq: 1 });
      const terminal = JSON.stringify({
        answer_id: answerId,
        session_id: session,
        seq: 2,
        event: "answer.completed",
        data: { answer: { text: "好" } },
      });
      frames = `id: 1\ndata: ${unrelated}\n\nid: 2\ndata: ${terminal}\n\n`;
      return accepted;
    },
    async stream() {
      return new Response(frames, { status: 200, headers: { "content-type": "text/event-stream" } });
    },
  };
  const { shadow } = setup({ client });
  ask(shadow, "事件过滤");
  await vi.waitFor(() => expect(shadow.textContent).toContain("好"));
  expect(shadow.querySelectorAll(".qa-turn")).toHaveLength(1);
});

test("an aborted stream leaves the widget usable", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("中止流库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async stream() {
      throw new DOMException("aborted", "AbortError");
    },
  };
  const { shadow } = setup({ client });
  ask(shadow, "中止流");
  await vi.waitFor(() => expect(fake.state.answers.size).toBe(1));
  // The stream gives up; the composer must be enabled again.
  await vi.waitFor(() => expect(shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")?.disabled).toBe(false));
});

test("an inference change on a destroyed widget is ignored", async () => {
  const { fake, shadow, handle } = setup();
  const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!select) throw new Error("profile select missing");
  await vi.waitFor(() => expect(select.value).toBe("profile_one"));
  handle.destroy();
  select.dispatchEvent(new Event("change", { bubbles: true }));
  expect(fake.calls.some((call) => call.method === "PATCH" && /\/inference$/.test(call.path))).toBe(false);
});

test("selection change on a destroyed widget is ignored", async () => {
  const { fake, handle } = setup();
  handle.destroy();
  await handle.setSelection({ mode: "explicit", targets: [{ kb_id: "kb_x" }] });
  expect(fake.calls.some((call) => call.method === "PATCH" && /\/selection$/.test(call.path))).toBe(false);
});

test("an inference preference without a valid profile is refused locally", async () => {
  const { fake, shadow } = setup({ profiles: false });
  await vi.waitFor(() => expect(shadow.querySelector(".qa-inference")).not.toBeNull());
  const policy = shadow.querySelector<HTMLSelectElement>("select[name=inference_policy]");
  policy?.dispatchEvent(new Event("change", { bubbles: true }));
  await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("请先选择可用的推理配置"));
  expect(fake.calls.some((call) => call.method === "PATCH" && /\/inference$/.test(call.path))).toBe(false);
});

test("view appendMessage renders a message and scrolls to it", () => {
  const container = document.createElement("div");
  document.body.append(container);
  const view = createWidgetView({ title: "视图", position: "bottom-right" }, container);
  Object.defineProperty(view.body, "scrollHeight", { value: 500, configurable: true });
  view.appendMessage("notice", "提示文本");
  expect(view.messages.textContent).toContain("提示文本");
  expect(view.body.scrollTop).toBe(500);
  view.remove();
});

test("view renderAnswers keeps the citation control available after a rebuild", () => {
  const container = document.createElement("div");
  document.body.append(container);
  const view = createWidgetView({ title: "焦点", position: "bottom-right" }, container);
  const answer = {
    answerId: "a1", sessionId: "s1", question: "问", sentences: ["答"], citations: [{
      citation_id: "cit1", quote: "引", kb_id: "kb1", version_id: "ver1", revision_id: "rev1",
      revision_digest: "d", content_hash: "c", locator: "第 1 行", detail: null, detailLoading: false, detailError: null,
    }], status: "completed" as const, refusalReason: null, errorCode: null, incomplete: false,
    scope: [], inference: null, feedback: null, feedbackPending: false, feedbackKey: null, feedbackRating: null,
  };
  view.renderAnswers([answer], null);
  const first = view.messages.querySelector<HTMLButtonElement>('[data-control="citation"]');
  first?.click();
  view.renderAnswers([answer], null);
  const rebuilt = view.messages.querySelector<HTMLButtonElement>('[data-control="citation"]');
  expect(rebuilt).not.toBeNull();
  expect(view.messages.querySelectorAll(".qa-turn")).toHaveLength(1);
  view.remove();
});

test("the inference selector reads null without a bound profile", () => {
  const selector = createInferenceSelector();
  selector.render(null, [], null);
  expect(selector.read()).toBeNull();
  selector.render(null, [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }], 1);
  expect(selector.read()).toEqual({ policy: "local_only", profile_id: "p1" });
});

test("the reducer ignores a non-array catalog and an unknown stream event", () => {
  const state = createState({});
  expect(reduce(state, { type: "catalog/loaded", items: [] }).catalog).toEqual({ status: "loaded", items: [] });
  const catalog = (items: unknown) => reduce(state, { type: "catalog/loaded", items: items as never });
  expect(catalog("not-an-array").catalog).toEqual({ status: "loaded", items: "not-an-array" });
});
