/**
 * Coverage closeout (round 11): the exact remaining guards — conflict-resolution
 * failures and step-backs, the widget's revoke/destroy races, and the imports
 * panel that outlives its source.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount as mountWidget, type WidgetHandle } from "@qa/widget";
import { dispose, mount } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];
afterEach(() => {
  dispose();
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
});

const find = <T extends Element>(scope: ParentNode, selector: string): T => {
  const found = scope.querySelector<T>(selector);
  if (!found) throw new Error(`no ${selector}`);
  return found;
};
const byText = <T extends Element>(scope: ParentNode, selector: string, text: string): T => {
  const found = [...scope.querySelectorAll<T>(selector)].find((item) => item.textContent?.trim() === text);
  if (!found) throw new Error(`no ${selector} "${text}"`);
  return found;
};
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";
function mountAt(hash: string, client: FakeApi["client"]) {
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client, jobPollMs: 10 });
  return root;
}

async function conflictPanel(fake: FakeApi, root: HTMLElement): Promise<HTMLElement> {
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => {
    const found = root.querySelector("[aria-label=导入预览结果]");
    if (!found) throw new Error("preview missing");
    return found as HTMLElement;
  });
  const keepManual = find<HTMLInputElement>(panel, "input[value=keep_manual]");
  keepManual.click();
  await vi.waitFor(() => expect(byText<HTMLButtonElement>(panel, "button", "生成冲突解决记录").disabled).toBe(false));
  return panel;
}

function conflictSetup() {
  const fake = createFakeApi();
  const kb = fake.seedKB("冲突收口库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  fake.state.uploads.set("src_upload", {
    source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
    scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
  });
  const conflict = {
    source_id: "src_upload", relative_path: "a.md", document_id: "doc_1",
    source_baseline_revision_id: "rev_src", manual_revision_id: "rev_manual",
    source_baseline_digest: "sha256:" + "a".repeat(64), incoming_source_digest: "sha256:" + "b".repeat(64),
  };
  const client = {
    ...fake.client,
    async previewImport() {
      return {
        preview_id: "prev_1", kb_id: kb.kb_id, preview_hash: "h",
        added: [], modified: ["a.md"], removed: [], conflicts: ["a.md"], conflict_details: [conflict],
      } as never;
    },
  };
  return { fake, kb, client };
}

test("imports: reading the active version before resolving can fail without losing the preview", async () => {
  const { fake, kb, client } = conflictSetup();
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  const panel = await conflictPanel(fake, root);
  fake.failNext("GET", `/v1/kbs/${kb.kb_id}`, 503, "PROVIDER_UNAVAILABLE", "kb read failed");
  byText<HTMLButtonElement>(panel, "button", "生成冲突解决记录").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("kb read failed"));
  // The resolve control is usable again and no resolution was created.
  expect(byText<HTMLButtonElement>(panel, "button", "生成冲突解决记录").disabled).toBe(false);
  expect(fake.calls.filter((call) => call.method === "POST" && /\/resolve$/.test(call.path))).toHaveLength(0);
});

test("imports: a resolution request that fails with a conflict asks for a new preview", async () => {
  const { fake, kb, client } = conflictSetup();
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  const panel = await conflictPanel(fake, root);
  fake.failNext("POST", `/v1/kbs/${kb.kb_id}/imports/prev_1/resolve`, 409, "CONFLICT", "baseline moved");
  byText<HTMLButtonElement>(panel, "button", "生成冲突解决记录").click();
  await vi.waitFor(() => expect(panel.textContent).toContain("不能再生成"));
  expect(byText<HTMLButtonElement>(panel, "button", "生成冲突解决记录").disabled).toBe(false);
});

test("imports: a non-conflict resolution failure is reported verbatim", async () => {
  const { fake, kb, client } = conflictSetup();
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  const panel = await conflictPanel(fake, root);
  fake.failNext("POST", `/v1/kbs/${kb.kb_id}/imports/prev_1/resolve`, 503, "PROVIDER_UNAVAILABLE", "resolve down");
  byText<HTMLButtonElement>(panel, "button", "生成冲突解决记录").click();
  await vi.waitFor(() => expect(panel.textContent).toContain("resolve down"));
});

test("imports: a preview panel that was replaced by another source cannot send", async () => {
  const { fake, kb, client } = conflictSetup();
  // Add a second source so clicking it replaces the panel.
  fake.state.sources.set("src_other", {
    source_id: "src_other", kb_id: kb.kb_id, kind: "upload", display_name: "另一个来源", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => {
    const found = root.querySelector("[aria-label=导入预览结果]");
    if (!found) throw new Error("preview missing");
    return found as HTMLElement;
  });
  // Switch to the other source: the old panel is detached from the page.
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label")?.startsWith("使用来源"))?.click();
  await vi.waitFor(() => expect(root.textContent).toContain("另一个来源"));
  expect(panel.isConnected).toBe(false);
  // The detached panel's own controls are inert: previewing from it sends nothing.
  const previewCalls = fake.calls.filter((call) => call.method === "POST" && /\/imports\/preview$/.test(call.path)).length;
  const detachedPreview = [...panel.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.textContent === "生成导入预览");
  detachedPreview?.click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(fake.calls.filter((call) => call.method === "POST" && /\/imports\/preview$/.test(call.path)).length)
    .toBe(previewCalls);
});

test("widget: closing an already closed widget is a no-op", async () => {
  const fake = createFakeApi();
  const handle = mountWidget({ client: fake.client });
  handles.push(handle);
  handle.open();
  handle.close();
  handle.close();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  expect(shadow?.querySelector<HTMLElement>(".qa-panel")?.hidden).toBe(true);
});

test("widget: destroying before the profile list resolves leaves no error", async () => {
  const fake = createFakeApi();
  let release!: (value: any) => void;
  vi.spyOn(fake.client, "listProfiles").mockImplementation(() => new Promise((resolve) => { release = resolve; }));
  const handle = mountWidget({ client: fake.client });
  handles.push(handle);
  handle.open();
  handle.destroy();
  release({ items: [], next_cursor: null });
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("widget: a citation click for a citation already loaded is re-requested only once", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("引用一次库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const handle = mountWidget({ client: fake.client });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "引用";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="citation"]')).not.toBeNull());
  const button = shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')!;
  button.click();
  await vi.waitFor(() => expect(shadow.querySelector(".qa-citation-detail")).not.toBeNull());
  const before = fake.calls.filter((call) => /\/citations\//.test(call.path)).length;
  // Clicking again re-reads (the button says "刷新引用详情") exactly once.
  shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')?.click();
  await vi.waitFor(() => expect(fake.calls.filter((call) => /\/citations\//.test(call.path)).length).toBe(before + 1));
});

test("widget: inference profiles that are not an array are treated as empty", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async listProfiles() {
      return { items: "not-an-array", next_cursor: null } as never;
    },
  };
  const handle = mountWidget({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-inference")?.textContent).toContain("尚未检测到可用的推理配置"));
});
