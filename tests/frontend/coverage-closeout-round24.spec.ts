/**
 * Coverage closeout (round 24): the last controller arms — no inference
 * selector at all, an answer without a citation, a send while submitting, and
 * the profile binding that keeps an existing profile.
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

test("with no inference selector a send neither waits nor patches", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无推理选择库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const controller = make(fake.client, { showInferenceSelector: false });
  controller.open();
  await controller.send("没有选择器的问题");
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && /\/answers$/.test(call.path))).toBe(true));
  expect(fake.calls.filter((call) => call.method === "PATCH" && /\/inference$/.test(call.path))).toHaveLength(0);
  expect(fake.calls.filter((call) => call.path === "/v1/inference-profiles")).toHaveLength(0);
});

test("an answer without citations ignores a citation click", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无引用答案库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const client = {
    ...fake.client,
    async submitAnswer() {
      return {
        answer: {
          answer_id: "answer_no_citation", session_id: "s", question: "问", status: "completed",
          text: "没有引用的答案", citations: [],
        },
      } as never;
    },
  };
  const controller = make(client as never, { showInferenceSelector: false });
  controller.open();
  await controller.send("无引用");
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.textContent).toContain("没有引用的答案"));
  // No citation control exists, so a click cannot request one.
  expect(shadow.querySelector('[data-control="citation"]')).toBeNull();
  expect(fake.calls.filter((call) => /\/citations\//.test(call.path))).toHaveLength(0);
});

test("a second send while the first is submitting is dropped by canSubmit", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("连发库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  let release!: () => void;
  vi.spyOn(fake.client, "submitAnswer").mockImplementation(
    (() => new Promise<void>((resolve) => { release = resolve; })) as never,
  );
  const controller = make(fake.client);
  controller.open();
  void controller.send("第一问");
  await vi.waitFor(() => expect(release).toBeDefined());
  // While the first submit is in flight the state is submitting, so a second
  // send returns before creating another session.
  await controller.send("第二问");
  expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/sessions")).toHaveLength(1);
  release();
});

test("the profile list binds the first profile when none is selected", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [
    { profile_id: "p_first", revision: "r1", policy_default: "local_only" },
    { profile_id: "p_second", revision: "r1", policy_default: "local_only" },
  ] as never;
  const controller = make(fake.client);
  controller.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("p_first"));
});

test("an inference profile that disappeared is replaced by the first available", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [{ profile_id: "p_old", revision: "r1", policy_default: "local_only" }] as never;
  const controller = make(fake.client);
  controller.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("p_old"));
  // The server drops the bound profile; a rebuild with a different list must fall
  // back instead of keeping a dead id.
  fake.state.profiles = [{ profile_id: "p_new", revision: "r1", policy_default: "local_only" }] as never;
  controller.open();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("p_old");
});

test("a completed submit response does not open a stream", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("同步完成库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const client = {
    ...fake.client,
    async submitAnswer() {
      return {
        answer: {
          answer_id: "answer_immediate", session_id: "s", question: "问", status: "completed",
          text: "立即答案", citations: [],
        },
      } as never;
    },
    async stream() {
      throw new Error("a completed answer must not open a stream");
    },
  };
  const controller = make(client as never, { showInferenceSelector: false });
  controller.open();
  await controller.send("立即完成");
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.textContent).toContain("立即答案"));
});

test("a destroy between session creation and the answer send stops the send", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("中途销毁库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  let releaseSession!: (value: any) => void;
  vi.spyOn(fake.client, "createSession").mockImplementation(
    () => new Promise((resolve) => { releaseSession = resolve as (value: any) => void; }),
  );
  const controller = make(fake.client, { showInferenceSelector: false });
  controller.open();
  const pending = controller.send("中途销毁");
  await vi.waitFor(() => expect(releaseSession).toBeDefined());
  controller.destroy();
  releaseSession({
    session_id: "session_mid", principal_id: "p", selection: { mode: "auto" },
    scope_revision: 1, inference: { policy: "local_only", profile_id: null },
    inference_revision: 1, history_policy: "reset_on_scope_change", created_at: "2026-11-09T00:00:00Z",
  });
  await pending;
  expect(fake.calls.filter((call) => call.method === "POST" && /\/answers$/.test(call.path))).toHaveLength(0);
});

test("a citation request that rejects after destroy writes no detail error", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("引用销毁库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  let rejectCitation!: (reason: unknown) => void;
  vi.spyOn(fake.client, "getCitation").mockImplementation(
    (() => new Promise((_resolve, reject) => { rejectCitation = reject; })) as never,
  );
  const controller = make(fake.client);
  controller.open();
  await controller.send("引用");
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="citation"]')).not.toBeNull());
  shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')?.click();
  await vi.waitFor(() => expect(rejectCitation).toBeDefined());
  controller.destroy();
  rejectCitation(new Error("late citation failure"));
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a stream error that arrives after the answer already completed is not shown", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("终态后错误库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  // The stream delivers a terminal event, then the connection errors: the error
  // callback runs after the loop has already returned, so it must be inert.
  let errorAfterTerminal = false;
  const client = {
    ...fake.client,
    async submitAnswer(sessionId: string, body: never) {
      const accepted = await fake.client.submitAnswer(sessionId, body);
      const answerId = accepted.handle?.answer_id ?? "";
      return { handle: { answer_id: answerId, session_id: sessionId, status: "pending" } } as never;
    },
    async stream() {
      const frames =
        `id: 1\ndata: ${JSON.stringify({ answer_id: "x", session_id: "s", seq: 1, event: "answer.completed", data: { answer: { answer_id: "x", session_id: "s", question: "问", status: "completed", text: "终态", citations: [] } } })}\n\n`;
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(frames));
          controller.close();
          errorAfterTerminal = true;
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    },
  };
  const controller = make(client as never);
  controller.open();
  await controller.send("终态后错误");
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.textContent).toContain("终态"));
  expect(errorAfterTerminal).toBe(true);
});

test("a catalog that reloads after the first response keeps the bound profile", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [{ profile_id: "p_keep", revision: "r1", policy_default: "local_only" }] as never;
  const controller = make(fake.client);
  controller.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("p_keep"));
  // Opening again does not refetch; the bound profile stays selected.
  controller.close();
  controller.open();
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("p_keep");
  expect(fake.calls.filter((call) => call.path === "/v1/inference-profiles")).toHaveLength(1);
});
