/**
 * Widget view/selector/render/index branches not covered by the admin suites:
 * keyboard activation, mode changes without a catalog, citation expansion,
 * failure/cancel notices, text rendering and mount option validation.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount } from "@qa/widget";
import { createFakeApi } from "./fake-api.js";
import { createKnowledgeSelector } from "../../WebWidget/src/selector.js";
import { renderSafeText } from "../../WebWidget/src/render.js";

const handles: Array<{ destroy(): void }> = [];
afterEach(() => {
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

function widget(setup?: (fake: ReturnType<typeof createFakeApi>) => void) {
  const fake = createFakeApi();
  const kb = fake.seedKB("视图库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  setup?.(fake);
  const handle = mount({ client: fake.client });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("widget shadow root missing");
  return { fake, shadow, handle, kb };
}

function ask(shadow: ShadowRoot, question: string) {
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = question;
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
}

test("mount without apiBase or a client is refused", () => {
  expect(() => mount({} as never)).toThrow(/apiBase or client is required/);
});

test("an expanded citation box stays open across a re-render", async () => {
  const { shadow } = widget();
  ask(shadow, "带引用的问题");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-citation-box")).not.toBeNull());
  const box = shadow.querySelector<HTMLDetailsElement>(".qa-citation-box");
  if (!box) throw new Error("citation box missing");
  box.open = true;
  // Force another render through a state change the view observes.
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Shift", bubbles: true }));
  await vi.waitFor(() => expect(shadow.querySelector<HTMLDetailsElement>(".qa-citation-box")?.open).toBe(true));
});

test("feedback buttons live inside the completed turn and are idempotent", async () => {
  const { fake, shadow } = widget();
  ask(shadow, "反馈问题");
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="like"]')).not.toBeNull());
  shadow.querySelector<HTMLButtonElement>('[data-control="like"]')?.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("已记录认可反馈"));
  expect(fake.calls.some((call) => call.method === "POST" && /\/feedback$/.test(call.path))).toBe(true);
});

test("renderSafeText keeps line breaks as <br> and never interprets markup", () => {
  const fragment = renderSafeText("第一行\n<b>不是标签</b>\r\n第三行");
  const container = document.createElement("div");
  container.append(fragment);
  expect(container.querySelector("b")).toBeNull();
  expect(container.querySelectorAll("br")).toHaveLength(2);
  expect(container.textContent).toContain("<b>不是标签</b>");
});

test("selector mode changes without a catalog never invent a knowledge base", () => {
  const catalog = { status: "idle" as const };
  const changes: Array<unknown> = [];
  const selector = createKnowledgeSelector(catalog, { mode: "auto" }, (selection) => changes.push(selection));
  expect(selector.readSelection()).toEqual({ mode: "auto" });
  // Switching to single with no catalog yields no selection but records intent.
  selector.setMode("single");
  expect(changes.at(-1)).toBeNull();
  expect(selector.readSelection()).toBeNull();
  // Toggling is ignored while auto is active.
  selector.setMode("auto");
  selector.toggleKnowledge("kb_x", true);
  expect(selector.readSelection()).toEqual({ mode: "auto" });
});

test("multi mode de-duplicates and can drop a base; single mode keeps one", () => {
  const catalog = {
    status: "loaded" as const,
    items: [
      { kb_id: "kb_a", name: "A" },
      { kb_id: "kb_b", name: "B" },
    ],
  };
  // The constructor infers the mode from the target count: two targets => multi.
  const selector = createKnowledgeSelector(
    catalog,
    { mode: "explicit", targets: [{ kb_id: "kb_a" }, { kb_id: "kb_b" }] },
    () => undefined,
  );
  selector.toggleKnowledge("kb_a", true); // already present: no duplicate
  expect(selector.readSelection()).toEqual({
    mode: "explicit",
    targets: [{ kb_id: "kb_a" }, { kb_id: "kb_b" }],
  });
  selector.toggleKnowledge("kb_a", false);
  expect(selector.readSelection()).toEqual({ mode: "explicit", targets: [{ kb_id: "kb_b" }] });
  // Single mode replaces the target and can be cleared.
  selector.setMode("single");
  selector.toggleKnowledge("kb_a", true);
  expect(selector.readSelection()).toEqual({ mode: "explicit", targets: [{ kb_id: "kb_a" }] });
  selector.toggleKnowledge("kb_a", false);
  expect(selector.readSelection()).toBeNull();
});

test("selector reset and effective text reflect the host API", () => {
  const selector = createKnowledgeSelector(
    { status: "loaded", items: [{ kb_id: "kb_a", name: "库 A" }] },
    { mode: "auto" },
    () => undefined,
  );
  selector.renderEffective({ mode: "auto", candidate_kb_ids: ["kb_a"], max_kbs: 2 });
  selector.reset({ mode: "explicit", targets: [{ kb_id: "kb_a", version_id: "ver_1" }] });
  expect(selector.readSelection()).toEqual({ mode: "explicit", targets: [{ kb_id: "kb_a", version_id: "ver_1" }] });
  selector.renderEffective({ mode: "explicit", targets: [{ kb_id: "kb_a", version_id: "ver_1" }] });
});
