/**
 * Error reporting must never throw.
 *
 * A thrown value is arbitrary: its `toString`, a getter on it, or a Proxy trap
 * can raise while the widget is trying to describe the original failure. Before
 * this fix `describeError` called `String(error)` unguarded, so the error path
 * itself crashed and the failure escalated out of the widget's catch block.
 */

import { afterEach, expect, test, vi } from "vitest";
import { describeError, safeText } from "../../WebWidget/src/state.js";
import { WidgetController } from "../../WebWidget/src/controller.js";
import { createFakeApi } from "./fake-api.js";

const controllers: WidgetController[] = [];
afterEach(() => {
  for (const controller of controllers.splice(0)) controller.destroy();
  document.body.replaceChildren();
});

test("describeError returns safe text for a value whose toString throws", () => {
  const hostile = {
    toString() {
      throw new Error("boom");
    },
  };
  let view: ReturnType<typeof describeError> | undefined;
  expect(() => {
    view = describeError(hostile);
  }).not.toThrow();
  expect(view?.title).toBe("请求失败");
  expect(view?.message).toBe("未知错误");
});

test("describeError survives a value whose name getter throws", () => {
  const hostile = Object.defineProperty({}, "name", {
    get() {
      throw new Error("name getter boomed");
    },
  });
  let view: ReturnType<typeof describeError> | undefined;
  expect(() => {
    view = describeError(hostile);
  }).not.toThrow();
  // The name getter is only consulted by the instanceof checks; the value still
  // has a usable default string form, so the message is that form.
  expect(view?.title).toBe("请求失败");
  expect(view?.message).toBe("[object Object]");
});

test("safeText falls back for empty and unprintable values", () => {
  expect(safeText("plain")).toBe("plain");
  expect(safeText("")).toBe("未知错误");
  expect(safeText("   ")).toBe("未知错误");
  expect(safeText(null)).toBe("null");
  expect(safeText({ toString() { throw new Error("boom"); } })).toBe("未知错误");
});

test("a submit failure whose error cannot be described still leaves the widget usable", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("恶意错误库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async submitAnswer() {
      // A rejected value that cannot be converted to text.
      throw { toString() { throw new Error("boom"); } };
    },
  };
  const controller = new WidgetController({
    client: client as never,
    title: "恶意错误",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: false,
    showInferenceSelector: true,
  });
  controllers.push(controller);
  controller.open();
  // send() must resolve, not reject, and the status line must show the safe text.
  await expect(controller.send("会抛错的问题")).resolves.toBeUndefined();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.textContent).toContain("未知错误"));
});

test("a profile-load failure during send is reported and releases the composer", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("配置加载失败库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  let rejectProfiles!: (reason: unknown) => void;
  const client = {
    ...fake.client,
    // A profile load that never settles until the test rejects it.
    async listProfiles() {
      return new Promise((_resolve, reject) => { rejectProfiles = reject; });
    },
  };
  const controller = new WidgetController({
    client: client as never,
    title: "配置失败",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: false,
    showInferenceSelector: true,
  });
  controllers.push(controller);
  controller.open();
  const sending = controller.send("配置加载时提问");
  await vi.waitFor(() => expect(rejectProfiles).toBeDefined());
  rejectProfiles(new Error("profile list exploded"));
  // The send resolves (no unhandled rejection), reports the profile failure, and
  // still submits: a failed profile *list* says nothing about what the server
  // accepts, so the server's own answer remains authoritative.
  await expect(sending).resolves.toBeUndefined();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  // The submit still goes out, and the profile failure stays visible: a new
  // submit must not erase the reason the configuration is missing.
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/sessions")).toHaveLength(1));
  await vi.waitFor(() => expect(shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")?.disabled).toBe(false));
  await vi.waitFor(() => expect(shadow.querySelector(".qa-turn")).not.toBeNull());
  expect(shadow.querySelector(".qa-status")?.textContent).toContain("profile list exploded");
});

test("a profile failure that lands after destroy is dropped", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("销毁时配置失败库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  let rejectProfiles!: (reason: unknown) => void;
  const client = {
    ...fake.client,
    async listProfiles() {
      return new Promise((_resolve, reject) => { rejectProfiles = reject; });
    },
  };
  const controller = new WidgetController({
    client: client as never,
    title: "销毁时失败",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: false,
    showInferenceSelector: true,
  });
  controllers.push(controller);
  controller.open();
  const sending = controller.send("配置加载时销毁");
  await vi.waitFor(() => expect(rejectProfiles).toBeDefined());
  controller.destroy();
  rejectProfiles(new Error("late profile failure"));
  await expect(sending).resolves.toBeUndefined();
  // No dispatch lands on a destroyed widget.
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a session created just before destroy does not send an answer", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("创建后销毁库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  let resolveSession!: (value: any) => void;
  const client = {
    ...fake.client,
    async createSession() {
      return new Promise((resolve) => { resolveSession = resolve as (value: any) => void; });
    },
  };
  const controller = new WidgetController({
    client: client as never,
    title: "创建后销毁",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: false,
    showInferenceSelector: true,
  });
  controllers.push(controller);
  controller.open();
  const sending = controller.send("创建后销毁的问题");
  await vi.waitFor(() => expect(resolveSession).toBeDefined());
  controller.destroy();
  resolveSession({
    session_id: "session_after_destroy", principal_id: "p", selection: { mode: "auto" },
    scope_revision: 1, inference: { policy: "local_only", profile_id: "p1" },
    inference_revision: 1, history_policy: "reset_on_scope_change", created_at: "2026-11-09T00:00:00Z",
  });
  await sending;
  // The destroy guard right after createSession stops the answer request.
  expect(fake.calls.filter((call) => call.method === "POST" && /\/answers$/.test(call.path))).toHaveLength(0);
});
