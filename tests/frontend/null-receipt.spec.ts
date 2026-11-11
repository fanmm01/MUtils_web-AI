/**
 * A 2xx without a receipt must never crash the page. The SDK types the success
 * body as required, but a proxy or a contract drift can deliver an empty body;
 * every caller of showReceipt (save/delete document, save/delete QA) has to
 * state that the receipt is missing instead of dereferencing null.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
});

const find = <T extends Element>(scope: ParentNode, selector: string): T => {
  const found = scope.querySelector<T>(selector);
  if (!found) throw new Error(`no ${selector}`);
  return found;
};
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";

function mountContent(client: FakeApi["client"], kbId: string) {
  history.replaceState(null, "", `#/content?kb=${kbId}`);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client, jobPollMs: 10 });
  return root;
}

test("a QA create with a null receipt shows an honest message and keeps the form", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 空回执库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  vi.spyOn(fake.client, "createQA").mockResolvedValue(null as never);
  const root = mountContent(fake.client, kb.kb_id);
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="新建问答对"]')).not.toBeNull());
  const form = find<HTMLFormElement>(root, 'form[aria-label="新建问答对"]');
  form.querySelector<HTMLTextAreaElement>('textarea[name="question"]')!.value = "问题";
  form.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "答案";
  form.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("没有返回变更回执"));
  // Nothing claims the pair was created, and the operator's text is preserved.
  // (The lead text is repeated inside the honest message, so assert on the
  // success sentence instead of the lead phrase.)
  expect(textOf(root)).not.toContain("构建新版本");
  expect(textOf(root)).not.toContain("不需要发布");
  expect(form.querySelector<HTMLTextAreaElement>('textarea[name="question"]')?.value).toBe("问题");
});

test("a QA update with a null receipt reports the missing receipt", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 更新空回执库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  await fake.client.createQA(kb.kb_id, { kb_id: kb.kb_id, question: "问题", answer: "答案" });
  const root = mountContent(fake.client, kb.kb_id);
  await vi.waitFor(() => expect(root.querySelector("tr[data-qa-id]")).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "编辑问答对 问题")?.click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  vi.spyOn(fake.client, "updateQA").mockResolvedValue(null as never);
  editor.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "改后答案";
  editor.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("没有返回变更回执"));
  expect(textOf(root)).not.toContain("构建新版本");
});

test("a QA delete with a null receipt does not claim the pair was removed", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 删除空回执库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  await fake.client.createQA(kb.kb_id, { kb_id: kb.kb_id, question: "问题", answer: "答案" });
  const root = mountContent(fake.client, kb.kb_id);
  await vi.waitFor(() => expect(root.querySelector("tr[data-qa-id]")).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "编辑问答对 问题")?.click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  vi.spyOn(fake.client, "deleteQA").mockResolvedValue(null as never);
  [...editor.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.textContent === "删除问答对")?.click();
  await vi.waitFor(() => expect(editor.querySelector(".confirm")).not.toBeNull());
  [...editor.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.textContent === "确认删除")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("没有返回变更回执"));
});

test("a document save with a null receipt reports the missing receipt", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("文档空回执库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  vi.spyOn(fake.client, "createDocument").mockResolvedValue(null as never);
  const root = mountContent(fake.client, kb.kb_id);
  await vi.waitFor(() => expect(root.querySelector("form[aria-label=新建文档]")).not.toBeNull());
  const form = find<HTMLFormElement>(root, "form[aria-label=新建文档]");
  form.querySelector<HTMLInputElement>('input[name="title"]')!.value = "标题";
  form.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "正文";
  form.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("没有返回变更回执"));
  expect(textOf(root)).not.toContain("构建新版本");
});

test("a document delete with a null receipt reports the missing receipt", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("文档删除空回执库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const doc = fake.seedDocument(kb.kb_id, "待删文档", "内容");
  const root = mountContent(fake.client, kb.kb_id);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "查看文档 待删文档")?.click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  vi.spyOn(fake.client, "deleteDocument").mockResolvedValue(null as never);
  [...editor.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.textContent === "删除文档")?.click();
  await vi.waitFor(() => expect(editor.querySelector(".confirm")).not.toBeNull());
  [...editor.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.textContent === "确认删除")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("没有返回变更回执"));
});

test("the knowledge selector reports a null KB body instead of crashing", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("空 KB 库");
  vi.spyOn(fake.client, "getKB").mockResolvedValue(null as never);
  history.replaceState(null, "", `#/versions?kb=${kb.kb_id}`);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(textOf(root)).toContain("没有返回知识库内容"));
  expect(root.querySelector("[data-version-id]")).toBeNull();
});
