/**
 * Content, QA-pair and version page flows: creation, deletion with CAS, publish
 * and rollback confirmations, diff and empty states. These are the branches the
 * main acceptance spec leaves untouched.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
});

function mountAdmin(hash: string, seed?: (fake: FakeApi) => void) {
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
const byText = <T extends Element>(scope: ParentNode, selector: string, text: string): T => {
  const found = [...scope.querySelectorAll<T>(selector)].find((item) => item.textContent?.trim() === text);
  if (!found) throw new Error(`no ${selector} "${text}"`);
  return found;
};
/** Buttons whose visible text differs from their aria-label. */
const byLabel = <T extends Element>(scope: ParentNode, selector: string, label: string): T => {
  const found = [...scope.querySelectorAll<T>(selector)].find((item) => item.getAttribute("aria-label") === label);
  if (!found) throw new Error(`no ${selector} labelled "${label}"`);
  return found;
};
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";

function seeded() {
  let kbId = "";
  const ctx = mountAdmin("#/content", (fake) => {
    const kb = fake.seedKB("内容库");
    kbId = kb.kb_id;
    fake.seedVersion(kb.kb_id, "published", {}, true);
  });
  navigate("content", kbId);
  return { ...ctx, kbId };
}

test("creating a document submits, resets the form and reloads the list", async () => {
  const { fake, root, kbId } = seeded();
  await vi.waitFor(() => expect(root.querySelector("form[aria-label=新建文档]")).not.toBeNull());
  const form = find<HTMLFormElement>(root, "form[aria-label=新建文档]");
  form.querySelector<HTMLInputElement>('input[name="title"]')!.value = "新文档";
  form.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "正文内容";
  form.requestSubmit();
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && call.path === `/v1/kbs/${kbId}/documents`)).toBe(true));
  await vi.waitFor(() => expect(root.querySelector("tr[data-document-id]")).not.toBeNull());
});

test("deleting a document requires confirmation and reports a conflict", async () => {
  const { fake, root, kbId } = seeded();
  const doc = fake.seedDocument(kbId, "可删文档", "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  byLabel<HTMLButtonElement>(root, "button", "查看文档 可删文档").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  byText<HTMLButtonElement>(editor, "button", "删除文档").click();
  await vi.waitFor(() => expect(editor.querySelector(".confirm")).not.toBeNull());
  // Someone else edited the document: the delete must be a real 409, not a silent success.
  const stored = fake.state.documents.get(doc.document_id)!;
  stored.doc = { ...stored.doc, latest_revision_id: "rev_other" };
  byText<HTMLButtonElement>(editor, "button", "确认删除").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("文档已被其他操作修改"));
});

test("creating a QA pair adds it to the list", async () => {
  const { fake, root, kbId } = seeded();
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="新建问答对"]')).not.toBeNull());
  const form = find<HTMLFormElement>(root, 'form[aria-label="新建问答对"]');
  const question = form.querySelector<HTMLTextAreaElement>('textarea[name="question"]');
  const answer = form.querySelector<HTMLTextAreaElement>('textarea[name="answer"]');
  if (!question || !answer) throw new Error("qa form fields missing");
  question.value = "问什么";
  answer.value = "答什么";
  form.requestSubmit();
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && /\/qa-pairs$/.test(call.path))).toBe(true));
  await vi.waitFor(() => expect(root.textContent).toContain("问什么"));
});

test("a QA delete conflict keeps the pair and explains the race", async () => {
  const { fake, root, kbId } = seeded();
  const receipt = await fake.client.createQA(kbId, { kb_id: kbId, question: "旧问", answer: "旧答" });
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("旧问"));
  // Open the pair for editing, then let another client change its revision.
  byLabel<HTMLButtonElement>(root, "button", "编辑问答对 旧问").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  byText<HTMLButtonElement>(editor, "button", "删除问答对").click();
  await vi.waitFor(() => expect(editor.querySelector(".confirm")).not.toBeNull());
  const pair = fake.state.qa.get(receipt.document_id as string)!;
  fake.state.qa.set(pair.qa_id, { ...pair, revision_id: "rev_other" });
  byText<HTMLButtonElement>(editor, "button", "确认删除").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("问答对已被其他操作修改"));
});

test("version page publishes a ready snapshot after confirmation", async () => {
  const { fake, root, kbId } = seeded();
  const ready = fake.seedVersion(kbId, "ready", {}, false);
  navigate("versions", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-version-id="${ready.version_id}"]`)).not.toBeNull());
  const row = find<HTMLElement>(root, `[data-version-id="${ready.version_id}"]`);
  byLabel<HTMLButtonElement>(row, "button", `发布 ${ready.version_id}`).click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "确认发布").click();
  await vi.waitFor(() => expect(fake.state.kbs.get(kbId)?.active_version_id).toBe(ready.version_id));
  await vi.waitFor(() => expect(textOf(root)).toContain("现在是活动版本"));
});

test("version page rolls back to a previously published snapshot", async () => {
  const { fake, root, kbId } = seeded();
  const older = fake.seedVersion(kbId, "published", {}, false);
  const active = fake.seedVersion(kbId, "published", {}, true);
  navigate("versions", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-version-id="${older.version_id}"]`)).not.toBeNull());
  const row = find<HTMLElement>(root, `[data-version-id="${older.version_id}"]`);
  byLabel<HTMLButtonElement>(row, "button", `回滚到此版本 ${older.version_id}`).click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "确认回滚").click();
  await vi.waitFor(() => expect(fake.state.kbs.get(kbId)?.active_version_id).toBe(older.version_id));
  expect(fake.state.kbs.get(kbId)?.active_version_id).not.toBe(active.version_id);
});

test("version diff compares two selected snapshots", async () => {
  const { fake, root, kbId } = seeded();
  const doc = fake.seedDocument(kbId, "差异文档", "第一版");
  const left = fake.seedVersion(kbId, "published", { [doc.document_id]: doc.latest_revision_id }, true);
  const right = fake.seedVersion(kbId, "ready", {}, false);
  navigate("versions", kbId);
  await vi.waitFor(() => expect(root.querySelector('select[name="left"]')).not.toBeNull());
  const leftSelect = find<HTMLSelectElement>(root, 'select[name="left"]');
  const rightSelect = find<HTMLSelectElement>(root, 'select[name="right"]');
  leftSelect.value = left.version_id;
  rightSelect.value = right.version_id;
  byText<HTMLButtonElement>(root, "button", "比较").click();
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "GET" && /version-diff$/.test(call.path))).toBe(true));
  await vi.waitFor(() => expect(root.querySelector('[aria-label="版本差异结果"]')).not.toBeNull());
  const diff = root.querySelector('[aria-label="版本差异结果"]')!.textContent ?? "";
  // The diff labels the direction explicitly: "移除" lists documents only in the old version.
  expect(diff).toContain("移除文档");
  expect(diff).toContain("差异文档");
});

test("version page reports a list failure instead of an empty table", async () => {
  const { root, kbId, fake } = seeded();
  fake.failNext("GET", `/v1/kbs/${kbId}/versions`, 503, "PROVIDER_UNAVAILABLE", "versions down");
  navigate("versions", kbId);
  await vi.waitFor(() => expect(textOf(root)).toContain("versions down"));
});
