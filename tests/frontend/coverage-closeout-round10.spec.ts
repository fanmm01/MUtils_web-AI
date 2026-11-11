/**
 * Coverage closeout (round 10): the successful create/reload handler tails and
 * the widget's guard paths, exercised through the real fake.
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

function mountAt(hash: string, client: FakeApi["client"]) {
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client, jobPollMs: 10 });
  return root;
}

test("content: a successful document create resets the form and reloads the list", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("新建成功库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector("form[aria-label=新建文档]")).not.toBeNull());
  const form = find<HTMLFormElement>(root, "form[aria-label=新建文档]");
  form.querySelector<HTMLInputElement>('input[name="title"]')!.value = "成功文档";
  form.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "正文";
  const loadsBefore = fake.calls.filter((call) => call.method === "GET" && /\/documents$/.test(call.path)).length;
  form.requestSubmit();
  await vi.waitFor(() => expect(root.querySelector("tr[data-document-id]")).not.toBeNull());
  // The form was reset and the list reloaded after the receipt arrived.
  expect(form.querySelector<HTMLInputElement>('input[name="title"]')?.value).toBe("");
  expect(fake.calls.filter((call) => call.method === "GET" && /\/documents$/.test(call.path)).length)
    .toBeGreaterThan(loadsBefore);
});

test("content: a successful QA create resets the form and reloads the list", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 成功库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="新建问答对"]')).not.toBeNull());
  const form = find<HTMLFormElement>(root, 'form[aria-label="新建问答对"]');
  form.querySelector<HTMLTextAreaElement>('textarea[name="question"]')!.value = "新问题";
  form.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "新答案";
  const loadsBefore = fake.calls.filter((call) => call.method === "GET" && /\/qa-pairs$/.test(call.path)).length;
  form.requestSubmit();
  await vi.waitFor(() => expect(root.querySelector("tr[data-qa-id]")).not.toBeNull());
  expect(form.querySelector<HTMLTextAreaElement>('textarea[name="question"]')?.value).toBe("");
  expect(fake.calls.filter((call) => call.method === "GET" && /\/qa-pairs$/.test(call.path)).length)
    .toBeGreaterThan(loadsBefore);
});

test("content: the QA editor reload button re-reads the pair after a conflict", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 重载成功库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  await fake.client.createQA(kb.kb_id, { kb_id: kb.kb_id, question: "问题", answer: "答案" });
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector("tr[data-qa-id]")).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "编辑问答对 问题")?.click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  // A conflict shows the reload action, whose success reopens the editor.
  const pair = [...fake.state.qa.values()][0]!;
  fake.state.qa.set(pair.qa_id, { ...pair, revision_id: "rev_other" });
  editor.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "改后";
  editor.requestSubmit();
  const reload = await vi.waitFor(() => {
    const found = [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "重新加载");
    if (!found) throw new Error("reload action missing");
    return found;
  });
  reload.click();
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="编辑问答对"]')).not.toBeNull());
});

test("imports: an upload whose manifest is incomplete reports the server verdict", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("未完成上传库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const file = new File(["内容"], "a.md", { type: "text/plain" });
  Object.defineProperty(file, "webkitRelativePath", { value: "docs/a.md" });
  Object.defineProperty(picker, "files", { value: [file], configurable: true });
  picker.dispatchEvent(new Event("change"));
  vi.spyOn(fake.client, "completeUpload").mockResolvedValue({
    source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
    scan_status: "failed", complete: false, scanned_at: "2026-11-09T00:00:00Z",
  } as never);
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.textContent === "上传所选文件")?.click();
  await vi.waitFor(() => expect(root.textContent).toContain("未通过"));
});

test("imports: a sync that the server accepts without a job id is not tracked", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("同步无任务库");
  fake.state.roots = ["root_docs"];
  fake.state.sources.set("src_root", {
    source_id: "src_root", kb_id: kb.kb_id, kind: "local_root", root_id: "root_docs",
    display_name: "根目录", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("根目录"));
  vi.spyOn(fake.client, "syncSource").mockResolvedValue({
    kb_id: kb.kb_id, document_id: null, job_id: null, version_id: null, requires_publish: true,
  } as never);
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.textContent?.includes("立即同步"))?.click();
  await vi.waitFor(() => expect(root.textContent).toContain("没有返回任务 ID"));
});

test("models: a capability read that omits install confirmation says unknown", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() { return { mode: "operational", runtimes: [] } as never; },
    async listRuntimes() { return [] as never; },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("服务端当前公开的能力"));
  expect(root.textContent).toContain("安装需显式确认");
  expect(root.textContent).toContain("未知");
});

test("widget: a selection change without an inference selector sends no inference patch", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无选择器库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const handle = mountWidget({ client: fake.client, showInferenceSelector: false });
  handles.push(handle);
  handle.open();
  await handle.setSelection({ mode: "explicit", targets: [{ kb_id: kb.kb_id }] });
  expect(fake.calls.filter((call) => call.method === "PATCH" && /\/inference$/.test(call.path))).toHaveLength(0);
});

test("widget: a second citation click while the first is loading is ignored", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无引用库");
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
  const before = fake.calls.filter((call) => /\/citations\//.test(call.path)).length;
  const button = shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')!;
  button.click();
  button.click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  const after = fake.calls.filter((call) => /\/citations\//.test(call.path)).length;
  expect(after - before).toBeLessThanOrEqual(1);
});
