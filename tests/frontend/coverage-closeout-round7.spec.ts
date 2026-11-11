/**
 * Coverage closeout (round 7): the QA-editor reload path, deleted-document
 * labels, version diff without titles, and the shell's client/base fallbacks.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
});

function admin(hash: string, seed?: (fake: FakeApi) => void) {
  const fake = createFakeApi();
  seed?.(fake);
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  return { fake, root };
}
const find = <T extends Element>(scope: ParentNode, selector: string): T => {
  const found = scope.querySelector<T>(selector);
  if (!found) throw new Error(`no ${selector}`);
  return found;
};
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";

test("content: a QA editor reload that fails offers the reload action", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 重载库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const receipt = await fake.client.createQA(kb.kb_id, { kb_id: kb.kb_id, question: "问", answer: "答" });
  history.replaceState(null, "", `#/content?kb=${kb.kb_id}`);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('tr[data-qa-id]')).not.toBeNull(), { timeout: 5_000 });
  const editButton = [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "编辑问答对 问");
  if (!editButton) throw new Error("QA edit button missing");
  editButton.click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  fake.failNext("GET", `/v1/qa-pairs/${receipt.document_id}`, 503, "PROVIDER_UNAVAILABLE", "qa reload down");
  editor.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "改后";
  editor.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("无法读取保存后的最新修订"));
  expect(textOf(root)).toContain("重新加载");
});

test("content: a deleted document is labelled as deleted in the list", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("删除标记库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const client = {
    ...fake.client,
    async listDocuments() {
      return {
        items: [{ document_id: "doc_deleted", kb_id: kb.kb_id, title: "已删文档", deleted: true }],
        next_cursor: null,
      } as never;
    },
    async listQA() {
      return {
        items: [{ qa_id: "qa1", kb_id: kb.kb_id, question: "长问题", answer: "x".repeat(120), updated_at: "2026-11-09T00:00:00Z" }],
        next_cursor: null,
      } as never;
    },
  };
  history.replaceState(null, "", `#/content?kb=${kb.kb_id}`);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: client as never, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('tr[data-document-id="doc_deleted"]')).not.toBeNull());
  expect(root.querySelector('tr[data-document-id="doc_deleted"]')!.textContent).toContain("已删除");
  await vi.waitFor(() => expect(root.querySelector('tr[data-qa-id="qa1"]')).not.toBeNull());
  expect(root.querySelector('tr[data-qa-id="qa1"]')!.textContent).toContain("…");
});

test("versions: a diff without titles still shows document ids", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无标题库");
  fake.seedVersion(kb.kb_id, "published", { doc_a: "r1" }, true);
  fake.seedVersion(kb.kb_id, "ready", { doc_b: "r2" }, false);
  fake.failNext("GET", `/v1/kbs/${kb.kb_id}/documents`, 503, "PROVIDER_UNAVAILABLE", "titles down");
  history.replaceState(null, "", `#/versions?kb=${kb.kb_id}`);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('select[name="left"]')).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "比较")?.click();
  const diff = await vi.waitFor(() => {
    const found = root.querySelector('[aria-label="版本差异结果"]');
    if (!found) throw new Error("diff missing");
    return found as HTMLElement;
  });
  expect(diff.textContent).toContain("doc_a");
  expect(diff.textContent).toContain("doc_b");
});

test("the shell can mount without an injected client using the page origin", async () => {
  // No options.client: the shell builds an SDK client against location.origin.
  const fake = createFakeApi();
  const originalFetch = globalThis.fetch;
  const seen: string[] = [];
  vi.stubGlobal("fetch", async (url: string) => {
    seen.push(String(url));
    return new Response(JSON.stringify({ mode: "operational", implemented: [], unimplemented: [], selection_limits: {} }), {
      status: 200, headers: { "content-type": "application/json" },
    });
  });
  try {
    const root = document.createElement("div");
    document.body.append(root);
    mount(root);
    await vi.waitFor(() => expect(seen.some((url) => url.includes("/v1/capabilities"))).toBe(true));
    expect(seen[0]?.startsWith(location.origin)).toBe(true);
  } finally {
    vi.stubGlobal("fetch", originalFetch);
  }
  void fake;
});

test("a capabilities response arriving after a remount is ignored", async () => {
  const fake = createFakeApi();
  let releaseFirst!: (value: unknown) => void;
  const capability = vi.spyOn(fake.client, "capabilities")
    .mockImplementationOnce(() => new Promise((resolve) => { releaseFirst = resolve as (value: unknown) => void; }))
    .mockResolvedValue({ mode: "operational", implemented: [], unimplemented: [], selection_limits: {} } as never);
  const first = document.createElement("div");
  document.body.append(first);
  mount(first, { client: fake.client });
  const second = document.createElement("div");
  document.body.append(second);
  mount(second, { client: fake.client });
  releaseFirst({ mode: "scaffold", implemented: [], unimplemented: ["x"], selection_limits: {} });
  await new Promise((resolve) => setTimeout(resolve, 20));
  // The remounted shell shows the second response, not the stale scaffold one.
  await vi.waitFor(() => expect(second.querySelector(".service-badge")?.textContent).toContain("服务：运行中"));
  expect(capability.mock.calls.length).toBeGreaterThanOrEqual(2);
});
