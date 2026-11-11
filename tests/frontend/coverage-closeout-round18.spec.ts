/**
 * Coverage closeout (round 18): host-side calls after destroy. The public
 * WidgetHandle is a supported API, and a host page may well call open/close/
 * setSelection/send after it destroyed the widget (or while a request is in
 * flight). Those calls must be inert, never throw and never send.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount, type WidgetHandle } from "@qa/widget";
import { WidgetController } from "../../WebWidget/src/controller.js";
import { createFakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];
const controllers: WidgetController[] = [];
afterEach(() => {
  for (const controller of controllers.splice(0)) controller.destroy();
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

function freshFake() {
  const fake = createFakeApi();
  const kb = fake.seedKB("宿主库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  return fake;
}

test("every public handle method is inert after destroy", async () => {
  const fake = freshFake();
  const handle = mount({ client: fake.client });
  handle.open();
  handle.destroy();
  // A host that keeps the handle must be able to call these without throwing.
  expect(() => handle.open()).not.toThrow();
  expect(() => handle.close()).not.toThrow();
  await expect(handle.setSelection({ mode: "auto" })).resolves.toBeUndefined();
  expect(handle.getSelection()).toEqual({ mode: "auto" });
  expect(() => handle.destroy()).not.toThrow();
  const before = fake.calls.length;
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(fake.calls.length).toBe(before);
});

test("the controller ignores a catalog load requested after destroy", async () => {
  const fake = freshFake();
  const controller = new WidgetController({
    client: fake.client,
    title: "控制器",
    position: "bottom-right",
    container: document.body,
    initialSelection: null,
    showKnowledgeSelector: true,
    showInferenceSelector: true,
  });
  controllers.push(controller);
  controller.open();
  controller.destroy();
  // The public loader is callable by tests/hosts; after destroy it must return
  // before dispatching or requesting anything.
  const before = fake.calls.length;
  await controller.loadKnowledgeCatalog();
  expect(fake.calls.length).toBe(before);
});

test("the controller refuses a send after destroy", async () => {
  const fake = freshFake();
  const controller = new WidgetController({
    client: fake.client,
    title: "控制器",
    position: "bottom-right",
    container: document.body,
    initialSelection: null,
    showKnowledgeSelector: false,
    showInferenceSelector: false,
  });
  controllers.push(controller);
  controller.open();
  controller.destroy();
  const before = fake.calls.filter((call) => call.method === "POST").length;
  await controller.send("销毁后的问题");
  expect(fake.calls.filter((call) => call.method === "POST").length).toBe(before);
});

test("a create-session that resolves after destroy does not create a session state", async () => {
  const fake = freshFake();
  let releaseSession!: (value: any) => void;
  vi.spyOn(fake.client, "createSession").mockImplementation(
    () => new Promise((resolve) => { releaseSession = resolve; }),
  );
  const controller = new WidgetController({
    client: fake.client,
    title: "销毁中",
    position: "bottom-right",
    container: document.body,
    initialSelection: null,
    showKnowledgeSelector: false,
    showInferenceSelector: true,
  });
  controllers.push(controller);
  controller.open();
  const sending = controller.send("会销毁的问题");
  await vi.waitFor(() => expect(releaseSession).toBeDefined());
  controller.destroy();
  releaseSession({
    session_id: "session_late", principal_id: "p", selection: { mode: "auto" },
    scope_revision: 1, inference: { policy: "local_only", profile_id: "profile_one" },
    inference_revision: 1, history_policy: "reset_on_scope_change", created_at: "2026-11-09T00:00:00Z",
  });
  await sending;
  // No answer request is issued and the widget DOM is gone.
  expect(fake.calls.filter((call) => call.method === "POST" && /\/answers$/.test(call.path))).toHaveLength(0);
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("an answer submit that rejects after destroy writes no error", async () => {
  const fake = freshFake();
  let rejectAnswer!: (reason: unknown) => void;
  vi.spyOn(fake.client, "submitAnswer").mockImplementation(
    (() => new Promise((_resolve, reject) => { rejectAnswer = reject; })) as never,
  );
  const controller = new WidgetController({
    client: fake.client,
    title: "提交失败",
    position: "bottom-right",
    container: document.body,
    initialSelection: null,
    showKnowledgeSelector: false,
    showInferenceSelector: true,
  });
  controllers.push(controller);
  controller.open();
  const sending = controller.send("会失败的问题");
  await vi.waitFor(() => expect(rejectAnswer).toBeDefined());
  controller.destroy();
  rejectAnswer(new Error("late failure"));
  await sending;
  expect(document.querySelector("qa-widget")).toBeNull();
});
