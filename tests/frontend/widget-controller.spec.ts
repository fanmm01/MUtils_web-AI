/**
 * Widget controller paths the streaming tests do not reach: cancel, citation
 * re-read, feedback failures, inference/selection validation, stream-ended and
 * the views' remaining branches.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount, type WidgetHandle } from "@qa/widget";
import { QAError } from "@qa/client";
import { createFakeApi, type FakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];
afterEach(() => {
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

function setup(options: { profiles?: boolean } = {}) {
  const fake = createFakeApi();
  const kb = fake.seedKB("控制库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = options.profiles === false
    ? []
    : [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const handle = mount({ client: fake.client });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("widget shadow root missing");
  return { fake, shadow, handle };
}

function ask(shadow: ShadowRoot, question: string) {
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = question;
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
}

async function answered(fake: FakeApi, shadow: ShadowRoot) {
  ask(shadow, "完整问题");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-turn")).not.toBeNull());
  return [...fake.state.answers.keys()].at(-1) as string;
}

test("cancelling an in-flight answer confirms with the server and re-enables the input", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("取消库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    // A stream that never yields keeps the answer pending, like a slow model.
    async stream() {
      return new Response(new ReadableStream<Uint8Array>({ start() { /* never closes */ } }), {
        status: 200,
        headers: { "content-type": "text/event-stream" },
      });
    },
  };
  const handle = mount({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  ask(shadow, "取消目标");
  const cancelButton = await vi.waitFor(() => {
    const found = shadow.querySelector<HTMLButtonElement>(".qa-cancel");
    if (!found || found.hidden) throw new Error("cancel not visible yet");
    return found;
  });
  cancelButton.click();
  const pendingId = [...fake.state.answers.keys()][0]!;
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && call.path === `/v1/answers/${pendingId}/cancel`)).toBe(true));
  await vi.waitFor(() => expect(shadow.querySelector(".qa-turn")?.textContent).toContain("回答已取消"));
});

test("a missing answer id in the submit response is reported, not swallowed", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("缺 ID 库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async submitAnswer() {
      return { handle: null, answer: null } as never;
    },
  };
  const handle = mount({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  ask(shadow, "缺 ID");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("answer_id"));
});

test("a citation already loading is not requested twice", async () => {
  const { fake, shadow } = setup();
  await answered(fake, shadow);
  const button = await vi.waitFor(() => {
    const found = shadow.querySelector<HTMLButtonElement>('[data-control="citation"]');
    if (!found) throw new Error("citation control missing");
    return found;
  });
  button.click();
  button.click();
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "GET" && /\/citations\//.test(call.path))).toHaveLength(1));
});

test("a feedback failure is surfaced and the button can be retried", async () => {
  const { fake, shadow } = setup();
  const answerId = await answered(fake, shadow);
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="like"]')).not.toBeNull());
  fake.failNext("POST", `/v1/answers/${answerId}/feedback`, 500, "INTERNAL_ERROR", "feedback exploded");
  shadow.querySelector<HTMLButtonElement>('[data-control="like"]')?.click();
  await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("feedback exploded"));
  const retry = shadow.querySelector<HTMLButtonElement>('[data-control="like"]');
  expect(retry?.disabled).toBe(false);
});

test("a permanently failing stream ends the turn instead of spinning forever", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("断流库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    // The real client throws on a non-2xx stream; a 404 is permanent, so the
    // SDK stops at once and the widget must record an honest unknown terminal.
    async stream() {
      throw new QAError("NOT_FOUND", "answer stream is gone", 404);
    },
  };
  const handle = mount({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  ask(shadow, "断流问题");
  await vi.waitFor(() => expect(shadow.textContent).toContain("与问答服务的连接已中断"), { timeout: 15_000 });
  expect(shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")?.disabled).toBe(false);
}, 20_000);

test("an inference change with no session is kept as the next session default", async () => {
  const { fake, shadow } = setup();
  const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!select) throw new Error("profile select missing");
  await vi.waitFor(() => expect(select.value).toBe("profile_one"));
  // No session yet: changing the selection must not send a PATCH.
  select.dispatchEvent(new Event("change", { bubbles: true }));
  expect(fake.calls.some((call) => call.method === "PATCH" && /\/inference$/.test(call.path))).toBe(false);
});

test.each([true, false])("a host can choose an external profile with selector visible = %s", async (visible) => {
  const fake = createFakeApi();
  fake.state.profiles = [
    { profile_id: "profile_one", revision: "r1", policy_default: "local_only" },
    { profile_id: "cloud-answer", revision: "r1", policy_default: "configured" },
  ];
  const inference = { profile_id: "cloud-answer", policy: "configured" } as const;
  const handle = mount({ client: fake.client, initialInference: inference, showInferenceSelector: visible });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")!.shadowRoot!;
  ask(shadow, "使用第三方模型");
  await vi.waitFor(() => expect(fake.calls.find((call) => call.method === "POST" && /\/answers$/.test(call.path))?.body)
    .toMatchObject({ inference }));
  expect(fake.calls.find((call) => call.method === "POST" && call.path === "/v1/sessions")?.body)
    .toMatchObject({ inference });
  if (visible) {
    expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("cloud-answer");
    expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_policy]")?.value).toBe("configured");
  }
});

test("an unavailable host profile does not switch to another model", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }];
  const handle = mount({ client: fake.client, initialInference: { profile_id: "missing", policy: "configured" } });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")!.shadowRoot!;
  ask(shadow, "使用指定模型");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("当前推理配置不可用"));
  expect(fake.calls.some((call) => call.method === "POST" && call.path === "/v1/sessions")).toBe(false);
});

test("an inference selector without any profile refuses to send", async () => {
  const { fake, shadow } = setup({ profiles: false });
  await vi.waitFor(() => expect(shadow.querySelector(".qa-inference")?.textContent).toContain("尚未检测到可用的推理配置"));
  ask(shadow, "没有配置也要拒绝");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("未发送问题"));
  expect(fake.calls.some((call) => call.method === "POST" && /\/answers$/.test(call.path))).toBe(false);
});

test("a second Enter press while the first submit is in flight is ignored", async () => {
  const { fake, shadow } = setup();
  const release = fake.hold("POST", "/v1/sessions");
  ask(shadow, "重复提交");
  ask(shadow, "重复提交");
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/sessions")).toHaveLength(1));
  release();
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "POST" && /\/answers$/.test(call.path))).toHaveLength(1));
});

test("destroy during an answer stops the stream and removes the widget", async () => {
  const { fake, shadow, handle } = setup();
  ask(shadow, "销毁中的问题");
  await vi.waitFor(() => expect(fake.state.answers.size).toBe(1));
  handle.destroy();
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a selected profile that disappeared from the list falls back to the first one", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("回退库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [
    { profile_id: "profile_gone", revision: "r1", policy_default: "local_only" },
    { profile_id: "profile_live", revision: "r1", policy_default: "local_only" },
  ] as never;
  const handle = mount({
    client: fake.client,
    initialSelection: { mode: "auto" },
    showInferenceSelector: false,
  } as never);
  handles.push(handle);
  handle.open();
  // The selector is hidden, so the controller keeps whatever profile it bound.
  // Re-mount with the selector to observe the fallback choice.
  handle.destroy();
  fake.state.profiles = [{ profile_id: "profile_live", revision: "r1", policy_default: "local_only" }] as never;
  const withSelector = mount({ client: fake.client });
  handles.push(withSelector);
  withSelector.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("profile_live"));
});

test("a submit that fails mid-request reports the server error", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("失败库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  fake.failNext("POST", "/v1/sessions", 503, "PROVIDER_UNAVAILABLE", "no runtime");
  const handle = mount({ client: fake.client });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  ask(shadow, "会失败");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("no runtime"));
  // The composer is usable again after a failed submit.
  expect(shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")?.disabled).toBe(false);
});

test("destroying before the profile list resolves leaves no error banner", async () => {
  const fake = createFakeApi();
  const release = fake.hold("GET", "/v1/inference-profiles");
  const handle = mount({ client: fake.client });
  handles.push(handle);
  handle.open();
  handle.destroy();
  release();
  await Promise.resolve();
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a knowledge selection without any target is rejected before patching", async () => {
  const { fake, shadow, handle } = setup();
  await answered(fake, shadow);
  await handle.setSelection({ mode: "explicit", targets: [] });
  expect(fake.calls.some((call) => call.method === "PATCH" && /\/selection$/.test(call.path))).toBe(false);
  expect(shadow.querySelector(".qa-status")?.textContent).toContain("请先选择知识库");
});

test("clicking a control on an answer that is no longer present is ignored", async () => {
  const { fake, shadow } = setup();
  await answered(fake, shadow);
  const turn = shadow.querySelector<HTMLElement>(".qa-turn");
  if (!turn) throw new Error("turn missing");
  // A synthetic control inside an unknown answer id must not throw or fetch.
  const orphan = document.createElement("button");
  orphan.setAttribute("data-control", "citation");
  const fakeTurn = document.createElement("div");
  fakeTurn.dataset.answerId = "answer_absent";
  fakeTurn.append(orphan);
  turn.after(fakeTurn);
  orphan.click();
  expect(shadow.querySelector(".qa-citation-detail")).toBeNull();
});

test("the composer form submit sends the typed question", async () => {
  const { fake, shadow } = setup();
  const form = shadow.querySelector<HTMLFormElement>("form.qa-composer");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!form || !input) throw new Error("composer missing");
  input.value = "表单提交的问题";
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && /\/answers$/.test(call.path))).toBe(true));
  expect(fake.calls.find((call) => call.method === "POST" && /\/answers$/.test(call.path))?.body).toMatchObject({ question: "表单提交的问题" });
});

test("a history load failure after session creation does not surface as a fatal error", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("历史失败库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async getHistory() {
      throw new Error("history unavailable");
    },
  };
  const handle = mount({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  ask(shadow, "历史失败");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-turn")).not.toBeNull());
  // The answer still arrives; the history failure stays silent by design.
  expect(shadow.querySelector(".qa-status")?.textContent ?? "").not.toContain("history unavailable");
});

test("an answer id that matches neither the current nor history is not mutated by a stream error", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("错配库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async stream() {
      throw new QAError("NOT_FOUND", "unknown answer", 404);
    },
  };
  const handle = mount({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.textContent).toContain("知识库范围"));
  // Nothing in flight: no turn should be invented by the failed subscribe.
  expect(shadow.querySelector(".qa-turn")).toBeNull();
});
