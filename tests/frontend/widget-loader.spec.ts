/**
 * Guarded auto-mount from a classic `<script>` tag (dist/qa-widget.iife.js):
 * only non-sensitive data attributes, mounted once per script element.
 * The real IIFE wiring is also loaded here so the module-level auto-mount path
 * is exercised instead of being left at 0%.
 */

import { afterEach, expect, test, vi } from "vitest";
import { autoMount } from "../../WebWidget/src/loader.js";
import type { WidgetHandle } from "@qa/widget";

const handles: WidgetHandle[] = [];
function track(handle: WidgetHandle | null): WidgetHandle | null {
  if (handle) handles.push(handle);
  return handle;
}

afterEach(() => {
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

function script(dataset: Record<string, string>): HTMLScriptElement {
  const element = document.createElement("script");
  for (const [key, value] of Object.entries(dataset)) element.dataset[key] = value;
  document.body.append(element);
  return element;
}

test("no api base or an explicit opt-out does not mount", () => {
  expect(autoMount(script({}))).toBeNull();
  expect(autoMount(script({ apiBase: "http://api.test", autoMount: "false" }))).toBeNull();
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("mounts once per script element and returns the same handle", () => {
  const element = script({ apiBase: "http://api.test", title: "产品问答", position: "bottom-left", open: "true" });
  const first = track(autoMount(element));
  expect(first).not.toBeNull();
  expect(autoMount(element)).toBe(first);
  expect(document.querySelectorAll("qa-widget")).toHaveLength(1);
  expect(first?.getSelection()).toEqual({ mode: "auto" });
});

test("an unknown position falls back to the default and a destroy clears the cache", () => {
  const element = script({ apiBase: "http://api.test", position: "top-center" });
  const handle = track(autoMount(element));
  if (!handle) throw new Error("widget did not mount");
  const host = document.querySelector("qa-widget");
  // The root lives inside the open shadow root, not in the light DOM.
  expect(host?.shadowRoot?.querySelector("div.qa-root")?.getAttribute("data-position")).toBe("bottom-right");
  handle.destroy();
  expect(document.querySelector("qa-widget")).toBeNull();
  // After destroy the same script element can mount a fresh instance.
  const again = track(autoMount(element));
  expect(again).not.toBe(handle);
});

test("explicit selection comes only from a non-empty, de-duplicated kb id list", () => {
  const empty = script({ apiBase: "http://api.test", selectionMode: "explicit", kbIds: " , " });
  const emptyHandle = track(autoMount(empty));
  expect(emptyHandle?.getSelection()).toEqual({ mode: "auto" });

  const explicit = script({ apiBase: "http://api.test", selectionMode: "explicit", kbIds: " kb_a, kb_b ,kb_a" });
  const explicitHandle = track(autoMount(explicit));
  expect(explicitHandle?.getSelection()).toEqual({
    mode: "explicit",
    targets: [{ kb_id: "kb_a" }, { kb_id: "kb_b" }],
  });
});

test("auto selection keeps candidate ids and a positive integer max", () => {
  const element = script({ apiBase: "http://api.test", kbIds: "kb_a,kb_b", maxKbs: "2" });
  const handle = track(autoMount(element));
  expect(handle?.getSelection()).toEqual({ mode: "auto", candidate_kb_ids: ["kb_a", "kb_b"], max_kbs: 2 });

  const ignored = track(autoMount(script({ apiBase: "http://api.test", maxKbs: "0" })));
  expect(ignored?.getSelection()).toEqual({ mode: "auto" });
  const fractional = track(autoMount(script({ apiBase: "http://api.test", maxKbs: "1.5" })));
  expect(fractional?.getSelection()).toEqual({ mode: "auto" });
});

test("auto-mount reads the third-party profile and policy from script attributes", async () => {
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = new URL(input instanceof Request ? input.url : String(input));
    const items = url.pathname === "/v1/inference-profiles" ? [
      { profile_id: "local", revision: "r1", policy_default: "local_only" },
      { profile_id: "cloud-answer", revision: "r1", policy_default: "configured" },
    ] : [];
    return Response.json({ items });
  });
  try {
    const element = script({
      apiBase: "http://api.test", inferenceProfile: "cloud-answer", inferencePolicy: "configured", open: "true",
    });
    track(autoMount(element));
    const shadow = document.querySelector("qa-widget")!.shadowRoot!;
    await vi.waitFor(() => expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value)
      .toBe("cloud-answer"));
    expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_policy]")?.value).toBe("configured");
  } finally {
    fetch.mockRestore();
  }
});

test("the module auto-mounts from document.currentScript when a body exists", async () => {
  vi.resetModules();
  const element = document.createElement("script");
  element.dataset.apiBase = "http://api.test";
  element.dataset.title = "自动挂载";
  document.body.append(element);
  Object.defineProperty(document, "currentScript", { value: element, configurable: true });
  try {
    await vi.importActual("../../WebWidget/src/loader.js");
  } finally {
    delete (document as unknown as Record<string, unknown>).currentScript;
  }
  expect(document.querySelector("qa-widget")).not.toBeNull();
  document.querySelector("qa-widget")?.remove();
});

test("without a document at import time nothing mounts", async () => {
  vi.resetModules();
  const original = globalThis.document;
  // Simulate a non-DOM runtime: the module must not throw or mount.
  delete (globalThis as unknown as Record<string, unknown>).document;
  try {
    await vi.importActual("../../WebWidget/src/loader.js");
  } finally {
    Object.defineProperty(globalThis, "document", { value: original, configurable: true, writable: true });
  }
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("with a document but no body yet, mounting waits for DOMContentLoaded", async () => {
  vi.resetModules();
  const element = document.createElement("script");
  element.dataset.apiBase = "http://api.test";
  element.dataset.title = "延迟挂载";
  Object.defineProperty(document, "currentScript", { value: element, configurable: true });
  // Simulate the classic-script case where <body> does not exist yet.
  Object.defineProperty(document, "body", { value: undefined, configurable: true });
  try {
    await vi.importActual("../../WebWidget/src/loader.js");
  } finally {
    delete (document as unknown as Record<string, unknown>).body;
    delete (document as unknown as Record<string, unknown>).currentScript;
  }
  // Nothing mounted before the event.
  expect(document.querySelector("qa-widget")).toBeNull();
  document.documentElement.append(element);
  document.dispatchEvent(new Event("DOMContentLoaded"));
  expect(document.querySelector("qa-widget")).not.toBeNull();
  document.querySelector("qa-widget")?.remove();
});
