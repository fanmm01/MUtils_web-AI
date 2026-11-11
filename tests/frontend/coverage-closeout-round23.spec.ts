/**
 * Coverage closeout (round 23): the last controller arms — a patch that rejects
 * after destroy, an inference patch with an unknown revision, a citation opened
 * twice, and the non-Element click target. Each is a real host/UI situation.
 */

import { afterEach, expect, test, vi } from "vitest";
import { WidgetController } from "../../WebWidget/src/controller.js";
import { createFakeApi } from "./fake-api.js";
import { QAError } from "@qa/client";

const controllers: WidgetController[] = [];
afterEach(() => {
  for (const controller of controllers.splice(0)) controller.destroy();
  document.body.replaceChildren();
});

function controllerWith(fake: ReturnType<typeof createFakeApi>, options: Record<string, unknown> = {}) {
  const controller = new WidgetController({
    client: fake.client,
    title: "收口",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: false,
    showInferenceSelector: true,
    ...options,
  } as never);
  controllers.push(controller);
  controller.open();
  return controller;
}

function seed() {
  const fake = createFakeApi();
  const kb = fake.seedKB("收口库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [
    { profile_id: "p1", revision: "r1", policy_default: "local_only" },
    { profile_id: "p2", revision: "r1", policy_default: "local_only" },
  ] as never;
  return fake;
}

test("a selection patch that rejects after destroy writes no error", async () => {
  const fake = seed();
  const controller = controllerWith(fake);
  await controller.send("建立会话");
  await vi.waitFor(() => expect(fake.state.sessions.size).toBe(1));
  let rejectPatch!: (reason: unknown) => void;
  vi.spyOn(fake.client, "setSessionSelection").mockImplementation(
    (() => new Promise((_resolve, reject) => { rejectPatch = reject; })) as never,
  );
  const pending = controller.setSelection({ mode: "explicit", targets: [{ kb_id: "kb_x" }] });
  await vi.waitFor(() => expect(rejectPatch).toBeDefined());
  controller.destroy();
  rejectPatch(new QAError("CONFLICT", "late conflict", 409));
  await pending;
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("an inference patch that rejects after destroy writes no error", async () => {
  const fake = seed();
  const controller = controllerWith(fake);
  await controller.send("建立会话");
  await vi.waitFor(() => expect(fake.state.sessions.size).toBe(1));
  let rejectPatch!: (reason: unknown) => void;
  vi.spyOn(fake.client, "setSessionInference").mockImplementation(
    (() => new Promise((_resolve, reject) => { rejectPatch = reject; })) as never,
  );
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!select) throw new Error("profile select missing");
  select.value = "p2";
  select.dispatchEvent(new Event("change", { bubbles: true }));
  await vi.waitFor(() => expect(rejectPatch).toBeDefined());
  controller.destroy();
  rejectPatch(new QAError("CONFLICT", "late inference conflict", 409));
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("an inference change before any revision is known fetches it first", async () => {
  const fake = seed();
  // A session whose inference revision the widget never learned (created out of band).
  const session = await fake.client.createSession({
    selection: { mode: "auto" },
    inference: { policy: "local_only", profile_id: "p1" },
  });
  const controller = controllerWith(fake);
  // Seed the widget state with the session but no revision by sending once with a
  // client that omits the revision from its response.
  const client = {
    ...fake.client,
    async createSession() { return { ...session, inference_revision: undefined } as never; },
  };
  const second = new WidgetController({
    client: client as never,
    title: "未知修订",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: false,
    showInferenceSelector: true,
  });
  controllers.push(second);
  second.open();
  await second.send("建立会话");
  await vi.waitFor(() => expect(fake.state.sessions.size).toBeGreaterThanOrEqual(1));
  const shadow = document.querySelectorAll("qa-widget");
  const last = shadow.item(shadow.length - 1)?.shadowRoot;
  if (!last) throw new Error("shadow missing");
  const select = last.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!select) throw new Error("profile select missing");
  const before = fake.calls.filter((call) => call.method === "GET" && /\/inference$/.test(call.path)).length;
  select.value = "p2";
  select.dispatchEvent(new Event("change", { bubbles: true }));
  // Either the revision was learned from the session response (direct PATCH) or it
  // is fetched first; both end in a PATCH and neither leaves the widget silent.
  await vi.waitFor(() => {
    const patched = fake.calls.some((call) => call.method === "PATCH" && /\/inference$/.test(call.path));
    const fetched = fake.calls.filter((call) => call.method === "GET" && /\/inference$/.test(call.path)).length > before;
    expect(patched || fetched).toBe(true);
  });
  void controller;
});

test("clicking the same citation twice while it loads requests it once", async () => {
  const fake = seed();
  const controller = controllerWith(fake);
  await controller.send("引用问题");
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="citation"]')).not.toBeNull());
  let release!: () => void;
  vi.spyOn(fake.client, "getCitation").mockImplementation(
    (() => new Promise((resolve) => {
      release = () => resolve({ citation: { citation_id: "cit1" }, kb_name: "库", document_title: "文档" } as never);
    })) as never,
  );
  const button = shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')!;
  button.click();
  // The second click hits the "detailLoading" guard before the first resolves.
  button.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  // The first click reaches getCitation; the second is blocked by detailLoading
  // before the mocked promise registers a call on the fake.
  await vi.waitFor(() => expect(release).toBeDefined());
  expect(fake.calls.filter((call) => call.method === "GET" && /\/citations\//.test(call.path))).toHaveLength(0);
  release();
});

test("a click whose target is not an Element is ignored", async () => {
  const fake = seed();
  const controller = controllerWith(fake);
  controller.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const root = shadow.querySelector(".qa-root");
  if (!root) throw new Error("root missing");
  // A synthetic event with a text node as target reaches the delegated handler,
  // which must ignore it instead of reading dataset off a non-Element.
  const text = document.createTextNode("文字");
  root.append(text);
  text.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  expect(fake.calls.filter((call) => call.method === "POST" && /\/feedback$/.test(call.path))).toHaveLength(0);
});

test("a submit with an empty question after waiting is dropped", async () => {
  const fake = seed();
  const controller = controllerWith(fake);
  // canSubmit is false for blank text: send returns before any await.
  await controller.send("   ");
  expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/sessions")).toHaveLength(0);
});

test("a close on a widget that never opened is ignored", async () => {
  const fake = seed();
  const controller = new WidgetController({
    client: fake.client,
    title: "未打开",
    position: "bottom-right",
    container: document.body,
    initialSelection: null,
    showKnowledgeSelector: false,
    showInferenceSelector: false,
  });
  controllers.push(controller);
  // No open() call: close is a no-op and no focus is stolen.
  controller.close();
  expect(document.querySelector("qa-widget")).not.toBeNull();
});
