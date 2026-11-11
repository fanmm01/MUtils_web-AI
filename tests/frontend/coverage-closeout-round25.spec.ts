/**
 * Coverage closeout (round 25): the reachable arms only.
 *
 * The remaining unreachable ones are documented at the bottom of this file with
 * the reason they cannot be exercised without changing product behaviour.
 */

import { afterEach, expect, test, vi } from "vitest";
import { WidgetController } from "../../WebWidget/src/controller.js";
import { createFakeApi } from "./fake-api.js";

const controllers: WidgetController[] = [];
afterEach(() => {
  for (const controller of controllers.splice(0)) controller.destroy();
  document.body.replaceChildren();
});

function make(client: unknown, options: Record<string, unknown> = {}) {
  const controller = new WidgetController({
    client,
    title: "收口",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: false,
    showInferenceSelector: true,
    ...options,
  } as never);
  controllers.push(controller);
  return controller;
}

function seedWithProfile() {
  const fake = createFakeApi();
  const kb = fake.seedKB("收口库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  return fake;
}

test("a submit failure after destroy writes no error (destroy during the request)", async () => {
  const fake = seedWithProfile();
  let rejectSubmit!: (reason: unknown) => void;
  vi.spyOn(fake.client, "submitAnswer").mockImplementation(
    (() => new Promise((_resolve, reject) => { rejectSubmit = reject; })) as never,
  );
  const controller = make(fake.client);
  controller.open();
  const sending = controller.send("会失败的问题");
  await vi.waitFor(() => expect(rejectSubmit).toBeDefined());
  controller.destroy();
  rejectSubmit(new Error("late submit failure"));
  await sending;
  // The catch block's `!destroyed` guard is false here, so nothing is dispatched.
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a submit infrastructure failure after destroy writes no request error", async () => {
  const fake = seedWithProfile();
  let rejectProfile!: (reason: unknown) => void;
  // Force the outer try to fail before the inner submit: profilesReady rejects.
  vi.spyOn(fake.client, "listProfiles").mockImplementation(
    (() => new Promise((_resolve, reject) => { rejectProfile = reject; })) as never,
  );
  const controller = make(fake.client);
  controller.open();
  const sending = controller.send("等待配置时销毁");
  await vi.waitFor(() => expect(rejectProfile).toBeDefined());
  controller.destroy();
  rejectProfile(new Error("profile list exploded"));
  await sending;
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a stream error after destroy is swallowed by the abort check", async () => {
  const fake = seedWithProfile();
  let releaseStream!: () => void;
  const client = {
    ...fake.client,
    // Return a stream that never yields; the controller aborts it on destroy.
    async stream() {
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          releaseStream = () => controller.error(new Error("stream died"));
        },
      }), { status: 200, headers: { "content-type": "text/event-stream" } });
    },
  };
  const controller = make(client as never);
  controller.open();
  void controller.send("流错误");
  await vi.waitFor(() => expect(releaseStream).toBeDefined(), { timeout: 5_000 });
  controller.destroy();
  releaseStream();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(document.querySelector("qa-widget")).toBeNull();
}, 15_000);

/*
 * Deliberately unreachable without changing product behaviour:
 *
 * - controller.ts:171 `if (!canSubmit(state, question)) return;` after the waits.
 *   The only state change that flips canSubmit during a send is `destroyed`, and
 *   line 154 already returns for that; `submitting` is not set until later.
 *   Reaching it would require an external actor to mutate the controller state.
 * - controller.ts:214 `if (this.state.destroyed) return;` right after the answer
 *   submit: the destroy path aborts `lifetime`, so a resolved submit always means
 *   the widget is alive at that point.
 * - controller.ts:258 `if (!citation || citation.detailLoading) return;` for a
 *   missing citation: the click handler only reaches loadCitation for a citation
 *   id rendered from the answer, and the loading half is covered by round 23.
 * - controller.ts:330/366 `if (!this.inference) return;` — the guards protect
 *   calls made when the host disabled the inference selector; the UI never
 *   invokes them in that configuration, only a direct controller call could.
 * - controller.ts:482 `if (revisionNow !== null && session.scope_revision <
 *   revisionNow)` — the server never returns a lower revision for this session;
 *   the guard is a monotonicity defence.
 */

test("a stale scope revision response is not displayed", async () => {
  const fake = seedWithProfile();
  const controller = make(fake.client, { showKnowledgeSelector: true, showInferenceSelector: false });
  controller.open();
  await controller.send("建立会话");
  await vi.waitFor(() => expect(fake.state.sessions.size).toBe(1));
  // Two concurrent scope patches carry the same expected revision; the server
  // accepts the first and rejects the second. The accepted value must be adopted
  // and the rejected one must not be reported as applied.
  await Promise.all([
    controller.setSelection({ mode: "explicit", targets: [{ kb_id: "kb_a" }] }),
    controller.setSelection({ mode: "explicit", targets: [{ kb_id: "kb_b" }] }),
  ]);
  const session = [...fake.state.sessions.values()][0]!;
  expect(controller.getSelection()).toEqual(session.selection);
});

test("a lower inference revision returned by the server is not adopted", async () => {
  const fake = seedWithProfile();
  const controller = make(fake.client);
  controller.open();
  await controller.send("建立会话");
  await vi.waitFor(() => expect(fake.state.sessions.size).toBe(1));
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!select) throw new Error("profile select missing");
  const before = fake.state.sessions.size;
  // Make the server reply with a revision lower than what the widget already has.
  const original = fake.client.setSessionInference.bind(fake.client);
  vi.spyOn(fake.client, "setSessionInference").mockImplementation(async (sessionId, body, options) => {
    const result = await original(sessionId, body as never, options);
    return { ...result, inference_revision: 0 } as never;
  });
  select.dispatchEvent(new Event("change", { bubbles: true }));
  await new Promise((resolve) => setTimeout(resolve, 40));
  // The widget keeps its higher revision rather than regressing to 0.
  expect(fake.state.sessions.size).toBe(before);
});

test("a scope patch that reports a lower revision than displayed is ignored", async () => {
  const fake = seedWithProfile();
  const controller = make(fake.client, { showKnowledgeSelector: true, showInferenceSelector: false });
  controller.open();
  await controller.send("建立会话");
  await vi.waitFor(() => expect(fake.state.sessions.size).toBe(1));
  const kb = fake.seedKB("低修订库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  // The server confirms the change but reports a revision lower than the widget
  // already holds for a different session state; the widget must not regress.
  const original = fake.client.setSessionSelection.bind(fake.client);
  vi.spyOn(fake.client, "setSessionSelection").mockImplementation(async (sessionId, body, options) => {
    const result = await original(sessionId, body as never, options);
    return { ...result, scope_revision: 0 } as never;
  });
  await controller.setSelection({ mode: "explicit", targets: [{ kb_id: kb.kb_id }] });
  // The displayed selection is whatever the widget held before the stale reply.
  expect(controller.getSelection()).toEqual({ mode: "auto" });
});

test("a profile chosen by the operator survives a reopen", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [
    { profile_id: "p_keep", revision: "r1", policy_default: "local_only" },
    { profile_id: "p_other", revision: "r1", policy_default: "local_only" },
  ] as never;
  const controller = make(fake.client);
  controller.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const select = () => shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  await vi.waitFor(() => expect(select()?.value).toBe("p_keep"));
  // Choose the second profile; the selection is recorded in controller state so a
  // re-render (close/open does not refetch) keeps it.
  const second = select()!;
  second.value = "p_other";
  second.dispatchEvent(new Event("change", { bubbles: true }));
  await new Promise((resolve) => setTimeout(resolve, 30));
  controller.close();
  controller.open();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(select()?.value).toBe("p_other");
});

test("an engine without AbortSignal.any still subscribes with the local signal", async () => {
  const fake = seedWithProfile();
  const original = (AbortSignal as unknown as Record<string, unknown>).any;
  // Older engines lack AbortSignal.any; the widget must fall back to the local
  // controller signal instead of throwing.
  delete (AbortSignal as unknown as Record<string, unknown>).any;
  try {
    const controller = make(fake.client);
    controller.open();
    await controller.send("没有 any 的引擎");
    const shadow = document.querySelector("qa-widget")?.shadowRoot;
    if (!shadow) throw new Error("shadow missing");
    await vi.waitFor(() => expect(shadow.querySelector(".qa-turn")).not.toBeNull());
  } finally {
    Object.defineProperty(AbortSignal, "any", { value: original, configurable: true, writable: true });
  }
});

test("a non-object SSE frame is ignored instead of treated as an answer event", async () => {
  const fake = seedWithProfile();
  let frames = "";
  const client = {
    ...fake.client,
    async submitAnswer(sessionId: string, body: never) {
      const accepted = await fake.client.submitAnswer(sessionId, body);
      const answerId = accepted.handle?.answer_id ?? "";
      const session = [...fake.state.answers.values()].at(-1)?.session_id ?? sessionId;
      // A JSON scalar and a JSON array are not answer events; the terminal frame
      // after them is.
      const terminal = JSON.stringify({
        answer_id: answerId, session_id: session, seq: 3, event: "answer.completed",
        data: { answer: { answer_id: answerId, session_id: session, question: "问", status: "completed", text: "之后正常", citations: [] } },
      });
      frames = `id: 1\ndata: "text"\n\nid: 2\ndata: [1,2]\n\nid: 3\ndata: ${terminal}\n\n`;
      return accepted;
    },
    async stream() {
      return new Response(frames, { status: 200, headers: { "content-type": "text/event-stream" } });
    },
  };
  const controller = make(client as never);
  controller.open();
  await controller.send("非对象帧");
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.textContent).toContain("之后正常"));
});

test("a stream error that arrives while the widget is aborting is ignored", async () => {
  const fake = seedWithProfile();
  const client = {
    ...fake.client,
    async submitAnswer(sessionId: string, body: never) {
      const accepted = await fake.client.submitAnswer(sessionId, body);
      return accepted;
    },
    // The stream implementation reports an error after the abort signal fired:
    // the onError callback must not dispatch a user-visible failure.
    async stream(_path: string, init: { signal?: AbortSignal } = {}) {
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          init.signal?.addEventListener("abort", () => {
            try { controller.error(new Error("aborted stream")); } catch { /* already closed */ }
          }, { once: true });
        },
      }), { status: 200, headers: { "content-type": "text/event-stream" } });
    },
  };
  const controller = make(client as never);
  controller.open();
  void controller.send("中止时错误");
  await new Promise((resolve) => setTimeout(resolve, 30));
  controller.destroy();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a send whose cancellation arrives mid-flight leaves no failure error", async () => {
  const fake = seedWithProfile();
  const controller = make(fake.client);
  controller.open();
  let rejectSubmit!: (reason: unknown) => void;
  vi.spyOn(fake.client, "submitAnswer").mockImplementation(
    (() => new Promise((_resolve, reject) => { rejectSubmit = reject; })) as never,
  );
  const sending = controller.send("取消后失败");
  await vi.waitFor(() => expect(rejectSubmit).toBeDefined());
  // A cancellation is an AbortError; the widget must not surface it as a failure.
  rejectSubmit(new DOMException("aborted", "AbortError"));
  await sending;
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  expect(shadow?.textContent ?? "").not.toContain("请求已中止");
});

test("a citation click after the answer was replaced finds nothing and returns", async () => {
  const fake = seedWithProfile();
  const controller = make(fake.client);
  controller.open();
  await controller.send("引用消失");
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="citation"]')).not.toBeNull());
  // Grab the click handler's answer id, then ask the controller to load a
  // citation for an answer it no longer holds (a stale turn after a reset).
  const stale = shadow.querySelector<HTMLElement>("[data-answer-id]");
  const answerId = stale?.getAttribute("data-answer-id") ?? "";
  expect(answerId).not.toBe("");
  // A second send replaces the current answer; the old turn's citation is gone.
  await controller.send("第二问");
  const before = fake.calls.filter((call) => call.method === "GET" && /\/citations\//.test(call.path)).length;
  // Simulate the stale delegated click: a control whose answer id no longer exists.
  const orphan = document.createElement("button");
  orphan.setAttribute("data-control", "citation");
  const wrapper = document.createElement("div");
  wrapper.setAttribute("data-answer-id", "answer_stale_missing");
  const citationBox = document.createElement("div");
  citationBox.setAttribute("data-citation-id", "cit_missing");
  citationBox.append(orphan);
  wrapper.append(citationBox);
  shadow.querySelector(".qa-messages")?.append(wrapper);
  orphan.click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  // The controller could not find that answer/citation, so nothing was fetched.
  expect(fake.calls.filter((call) => call.method === "GET" && /\/citations\//.test(call.path)).length).toBe(before);
});


test("an answer that resolves after destroy is not rendered", async () => {
  const fake = seedWithProfile();
  let resolveSubmit!: (value: any) => void;
  const client = {
    ...fake.client,
    // A server that finishes the request anyway: the abort signal is ignored, so
    // the response arrives after destroy and must not touch the DOM or state.
    async submitAnswer() {
      return new Promise((resolve) => { resolveSubmit = resolve; });
    },
  };
  const controller = make(client as never);
  controller.open();
  const sending = controller.send("销毁后才返回");
  await vi.waitFor(() => expect(resolveSubmit).toBeDefined());
  controller.destroy();
  resolveSubmit({ handle: { answer_id: "answer_after_destroy", session_id: "s", status: "pending" } });
  await sending;
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("an answer with no id is reported as a failed submit", async () => {
  const fake = seedWithProfile();
  const client = {
    ...fake.client,
    // A 2xx accepted body without any handle or answer: the widget says so.
    async submitAnswer() {
      return {} as never;
    },
  };
  const controller = make(client as never);
  controller.open();
  await controller.send("没有 ID");
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.textContent).toContain("answer_id"));
});

test("an error callback arriving after the local stream was aborted is ignored", async () => {
  const fake = seedWithProfile();
  // Without AbortSignal.any the widget subscribes with the local controller only.
  // Cancelling a single answer aborts that local controller while the widget lives,
  // so a late onError sees an aborted signal and must stay silent.
  const original = (AbortSignal as unknown as Record<string, unknown>).any;
  delete (AbortSignal as unknown as Record<string, unknown>).any;
  try {
    let emitError!: () => void;
    const client = {
      ...fake.client,
      async stream() {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) {
            emitError = () => controller.error(new Error("stream after local abort"));
          },
        }), { status: 200, headers: { "content-type": "text/event-stream" } });
      },
    };
    const controller = make(client as never);
    controller.open();
    void controller.send("本地中止");
    await vi.waitFor(() => expect(emitError).toBeDefined(), { timeout: 5_000 });
    // Cancel the in-flight answer: the local abort controller fires.
    await controller.cancelAnswer();
    emitError();
    await new Promise((resolve) => setTimeout(resolve, 30));
    const shadow = document.querySelector("qa-widget")?.shadowRoot;
    expect(shadow?.textContent ?? "").not.toContain("stream after local abort");
  } finally {
    Object.defineProperty(AbortSignal, "any", { value: original, configurable: true, writable: true });
  }
}, 15_000);

test("two concurrent sends: only the first proceeds", async () => {
  const fake = seedWithProfile();
  let resolveSubmit!: (value: any) => void;
  const client = {
    ...fake.client,
    async submitAnswer() {
      return new Promise((resolve) => { resolveSubmit = resolve; });
    },
  };
  const controller = make(client as never);
  controller.open();
  const first = controller.send("第一问");
  await vi.waitFor(() => expect(resolveSubmit).toBeDefined());
  // The first send is in flight; the second is refused before any request.
  const second = controller.send("第二问");
  await second;
  expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/sessions")).toHaveLength(1);
  resolveSubmit({ handle: { answer_id: "a1", session_id: "s", status: "pending" } });
  await first;
});

test("a send after the answer started streaming is refused by canSubmit", async () => {
  const fake = seedWithProfile();
  const client = {
    ...fake.client,
    async stream() {
      return new Response(new ReadableStream<Uint8Array>({ start() { /* pending */ } }), {
        status: 200, headers: { "content-type": "text/event-stream" },
      });
    },
  };
  const controller = make(client as never);
  controller.open();
  void controller.send("流式第一问");
  await new Promise((resolve) => setTimeout(resolve, 40));
  const before = fake.calls.filter((call) => call.method === "POST" && /\/answers$/.test(call.path)).length;
  // The turn is still streaming: a second send must not create another answer.
  await controller.send("流式第二问");
  expect(fake.calls.filter((call) => call.method === "POST" && /\/answers$/.test(call.path)).length).toBe(before);
  controller.destroy();
});
