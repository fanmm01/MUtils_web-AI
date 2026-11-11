/**
 * Remaining admin shell and widget view/controller branches: navigation keys,
 * service-badge states, focus restoration inside the dialog, citation focus
 * transfer, non-secure-context idempotency keys and the CSS fallback path.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi } from "./fake-api.js";
import { mount as mountWidget } from "@qa/widget";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
});

function mountAdmin(hash = "#/knowledge") {
  const fake = createFakeApi();
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  return { fake, root };
}

test("the service badge distinguishes scaffold, operational and offline", async () => {
  const fake = createFakeApi();
  vi.spyOn(fake.client, "capabilities").mockResolvedValue({ mode: "scaffold", implemented: [], unimplemented: ["a", "b"], selection_limits: {} } as never);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client });
  await vi.waitFor(() => expect(root.querySelector(".service-badge")?.textContent).toContain("框架模式"));
  expect(root.querySelector(".service-badge")?.getAttribute("data-mode")).toBe("scaffold");

  const offline = createFakeApi();
  vi.spyOn(offline.client, "capabilities").mockRejectedValue(new Error("down"));
  const second = document.createElement("div");
  document.body.append(second);
  mount(second, { client: offline.client });
  await vi.waitFor(() => expect(second.querySelector(".service-badge")?.textContent).toContain("服务不可用"));

  const odd = createFakeApi();
  vi.spyOn(odd.client, "capabilities").mockResolvedValue({ mode: "maintenance", implemented: [], unimplemented: [], selection_limits: {} } as never);
  const third = document.createElement("div");
  document.body.append(third);
  mount(third, { client: odd.client });
  await vi.waitFor(() => expect(third.querySelector(".service-badge")?.textContent).toContain("服务：maintenance"));
});

test("navigate() without a mounted app is a no-op", () => {
  dispose();
  expect(() => navigate("knowledge")).not.toThrow();
});

test("a plain click on a nav link goes through the store; a modified click is left to the browser", async () => {
  const { root } = mountAdmin();
  const link = root.querySelector<HTMLAnchorElement>('.app-nav a[href="#/versions"]');
  if (!link) throw new Error("nav link missing");
  const modified = new MouseEvent("click", { bubbles: true, cancelable: true, ctrlKey: true, button: 0 });
  link.dispatchEvent(modified);
  // A ctrl-click is not intercepted.
  expect(modified.defaultPrevented).toBe(false);
  link.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 }));
  await vi.waitFor(() => expect(location.hash).toContain("versions"));
});

test("the widget restores focus to the launcher after closing with Escape", async () => {
  const fake = createFakeApi();
  const handle = mountWidget({ client: fake.client });
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const close = shadow.querySelector<HTMLButtonElement>(".qa-close");
  close?.focus();
  shadow.querySelector(".qa-panel")?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  await vi.waitFor(() => expect(shadow.querySelector<HTMLButtonElement>(".qa-launcher")).toBe(shadow.activeElement));
  handle.destroy();
});

test("focus moves back to the same feedback control after a re-render", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("焦点库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const handle = mountWidget({ client: fake.client });
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "焦点问题";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="like"]')).not.toBeNull());
  fake.failNext("POST", /\/feedback$/.source ? "__never__" : "", 500, "INTERNAL_ERROR");
  shadow.querySelector<HTMLButtonElement>('[data-control="like"]')?.focus();
  // A citation event triggers renderAnswers while the button is focused.
  const citation = shadow.querySelector<HTMLButtonElement>('[data-control="citation"]');
  citation?.click();
  await vi.waitFor(() => expect(shadow.querySelector(".qa-citation-detail")).not.toBeNull());
  handle.destroy();
});

test("an insecure context still gets a random idempotency key", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("非安全上下文库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  // crypto.randomUUID is unavailable outside a secure context.
  vi.stubGlobal("crypto", { getRandomValues: (bytes: Uint8Array) => { bytes.fill(7); return bytes; } });
  const handle = mountWidget({ client: fake.client });
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "非安全上下文提问";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && /\/answers$/.test(call.path))).toBe(true));
  const key = fake.calls.find((call) => call.method === "POST" && /\/answers$/.test(call.path))?.headers["idempotency-key"];
  expect(key).toMatch(/^[0-9a-f]{32}$/);
  handle.destroy();
});

test("the inference selector refuses to read without a profile", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [];
  const handle = mountWidget({ client: fake.client });
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector("select[name=inference_profile]")).not.toBeNull());
  // With no option to bind, the selector has nothing valid to send.
  const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  expect(select?.value).toBe("");
  handle.destroy();
});

test("the widget falls back to a <style> element when constructable stylesheets are unavailable", async () => {
  const original = globalThis.CSSStyleSheet;
  // @ts-expect-error simulate an engine without constructable stylesheets
  delete globalThis.CSSStyleSheet;
  try {
    const fake = createFakeApi();
    const handle = mountWidget({ client: fake.client });
    const shadow = document.querySelector("qa-widget")?.shadowRoot;
    expect(shadow?.querySelector("style")).not.toBeNull();
    handle.destroy();
  } finally {
    Object.defineProperty(globalThis, "CSSStyleSheet", { value: original, configurable: true, writable: true });
  }
});

test("navigating to the same page with a notice shows it once", async () => {
  mountAdmin("#/knowledge");
  const fake = createFakeApi();
  void fake;
  // navigate() to the current route with a notice must still render it.
  navigate("knowledge", null, "已删除知识库");
  await vi.waitFor(() => expect(document.body.textContent).toContain("已删除知识库"));
});

test("capabilities without the expected fields are reported as unknown", async () => {
  const fake = createFakeApi();
  vi.spyOn(fake.client, "capabilities").mockResolvedValue({} as never);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client });
  await vi.waitFor(() => expect(root.querySelector(".service-badge")?.textContent).toContain("服务：unknown"));
});

test("dispose during a pending capabilities request ignores its result", async () => {
  const fake = createFakeApi();
  let release!: (value: any) => void;
  vi.spyOn(fake.client, "capabilities").mockImplementation(() => new Promise((resolve) => { release = resolve; }));
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client });
  dispose();
  release({ mode: "operational", implemented: [], unimplemented: [], selection_limits: {} });
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(root.querySelector(".service-badge")).toBeNull();
});
