import { afterEach, expect, test, vi } from "vitest";
import { mount, type WidgetHandle } from "@qa/widget";
import { createFakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];
afterEach(() => {
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

test.each([51, 101])("catalog traverses every authorized page and selects base %i",
  async (total) => {
    const fake = createFakeApi();
    const bases = Array.from({ length: total }, (_, index) => {
      const kb = fake.seedKB(`授权库 ${index + 1}`);
      fake.seedVersion(kb.kb_id, "published", {}, true);
      return kb;
    });
    const handle = mount({ client: fake.client, showInferenceSelector: false });
    handles.push(handle);
    handle.open();
    const shadow = document.querySelector("qa-widget")?.shadowRoot;
    if (!shadow) throw new Error("widget shadow root missing");
    await vi.waitFor(() => {
      expect(shadow.querySelector(".qa-selector")?.textContent).not.toContain("正在加载");
      expect(fake.calls.filter((call) => call.path === "/v1/knowledge-catalog")).toHaveLength(Math.ceil(total / 50));
    });
    const single = [...shadow.querySelectorAll<HTMLInputElement>(".qa-modes input")].find(
      (radio) => radio.parentElement?.textContent?.includes("单库"),
    );
    if (!single) throw new Error("single-base control missing");
    single.click();
    const choices = [...shadow.querySelectorAll<HTMLInputElement>(".qa-kb-list input")];
    expect(choices).toHaveLength(total);
    const last = bases.at(-1);
    if (!last) throw new Error("seeded catalog is empty");
    const target = choices.find((input) => input.value === last.kb_id);
    expect(target).toBeDefined();
    target?.click();
    expect(handle.getSelection()).toEqual({ mode: "explicit", targets: [{ kb_id: last.kb_id }] });
    const calls = fake.calls.filter((call) => call.path === "/v1/knowledge-catalog");
    expect(calls[0]?.query.get("cursor")).toBeNull();
    for (const call of calls.slice(1)) expect(call.query.get("cursor")).toMatch(/^kb_/);
    expect(new Set(calls.slice(1).map((call) => call.query.get("cursor"))).size).toBe(calls.length - 1);
  },
);

test("repeated catalog cursor fails closed without publishing a partial selector", async () => {
  const fake = createFakeApi();
  let calls = 0;
  const handle = mount({
    client: {
      ...fake.client,
      async getKnowledgeCatalog() {
        calls += 1;
        return { items: [{ kb_id: `kb_${calls}`, name: `第 ${calls} 页` }], next_cursor: "repeated" };
      },
    },
    showInferenceSelector: false,
  });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("widget shadow root missing");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-selector")?.textContent).toContain("知识库目录加载失败"));
  expect(calls).toBe(2);
  expect(shadow.querySelector(".qa-selector")?.textContent).not.toContain("第 1 页");
  expect(handle.getSelection()).toEqual({ mode: "auto" });
});

test("destroy aborts catalog page two and prevents stale rows rendering", async () => {
  const fake = createFakeApi();
  const first = fake.seedKB("第一页");
  fake.seedVersion(first.kb_id, "published", {}, true);
  let secondSignal: AbortSignal | undefined;
  let resolveSecond!: (value: { items: Array<{ kb_id: string; name: string }>; next_cursor: null }) => void;
  const secondPage = new Promise<{ items: Array<{ kb_id: string; name: string }>; next_cursor: null }>(
    (resolve) => { resolveSecond = resolve; },
  );
  const handle = mount({
    client: {
      ...fake.client,
      getKnowledgeCatalog: async (options) => {
        if (!options?.query?.cursor) {
          return { items: [{ kb_id: first.kb_id, name: first.name }], next_cursor: first.kb_id };
        }
        secondSignal = options.signal;
        return secondPage;
      },
    },
    showInferenceSelector: false,
  });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  await vi.waitFor(() => expect(secondSignal).toBeDefined());
  handle.destroy();
  expect(secondSignal?.aborted).toBe(true);
  resolveSecond({ items: [{ kb_id: "kb_late", name: "过期页面" }], next_cursor: null });
  await Promise.resolve();
  await Promise.resolve();
  expect(document.querySelector("qa-widget")).toBeNull();
  expect(shadow?.textContent).not.toContain("过期页面");
});
