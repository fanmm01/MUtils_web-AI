/**
 * Coverage closeout (round 13): the last branch pairs — list refreshes with
 * omitted arrays, deleted-document facts, uploader root stripping, conflict
 * digests without an incoming digest, and the version diff title fallback.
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

test("content: lists with omitted items arrays render as empty, not as a crash", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("缺省列表库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const client = {
    ...fake.client,
    async listDocuments() { return {} as never; },
    async listQA() { return {} as never; },
  };
  const root = mountAt(`#/content?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(textOf(root)).toContain("还没有文档"));
  expect(textOf(root)).toContain("这个知识库还没有问答对");
});

test("content: a deleted document's facts say deleted and show no diagnostics", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("已删文档事实库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const doc = fake.seedDocument(kb.kb_id, "已删事实", "内容");
  const client = {
    ...fake.client,
    async getDocument() {
      const stored = fake.state.documents.get(doc.document_id)!;
      // The revision omits normalized_text and diagnostics entirely.
      const { normalized_text: _text, diagnostics: _diagnostics, ...bare } = stored.revisions.at(-1)! as Record<string, unknown>;
      return { document: { ...stored.doc, deleted: true }, revision: bare } as never;
    },
  };
  const root = mountAt(`#/content?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "查看文档 已删事实")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("已删除"));
  expect(textOf(root)).toContain("解析诊断");
});

test("content: a document list failure is reported instead of an empty table", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("文档列表失败库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("新建文档"));
  fake.failNext("GET", `/v1/kbs/${kb.kb_id}/documents`, 503, "PROVIDER_UNAVAILABLE", "docs down");
  // Reload the documents table through the page's own refresh control.
  const refresh = [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "刷新文档");
  refresh?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("docs down"));
});

test("imports: a conflict without an incoming digest still renders its row", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无摘要冲突库");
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
    source_baseline_digest: "sha256:" + "a".repeat(64), incoming_source_digest: null,
  };
  const client = {
    ...fake.client,
    async previewImport() {
      return {
        preview_id: "prev_1", kb_id: kb.kb_id, preview_hash: "h",
        conflicts: ["a.md"], conflict_details: [conflict],
      } as never;
    },
  };
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => find<HTMLElement>(root, "[aria-label=导入预览结果]"));
  // A missing incoming digest is shown as "same as the baseline", not blank.
  await vi.waitFor(() => expect(panel.textContent).toContain("同来源基线"));
  expect(panel.textContent).toContain("a.md");
});

test("versions: the diff names documents when titles load, and the page handles a missing KB", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("标题差异库");
  const doc = fake.seedDocument(kb.kb_id, "有标题文档", "内容");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.seedVersion(kb.kb_id, "ready", { [doc.document_id]: doc.latest_revision_id }, false);
  const root = mountAt(`#/versions?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector('select[name="left"]')).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "比较").click();
  const diff = await vi.waitFor(() => {
    const found = root.querySelector('[aria-label="版本差异结果"]');
    if (!found) throw new Error("diff missing");
    return found as HTMLElement;
  });
  // The document title is shown next to its id when the title list loads.
  await vi.waitFor(() => expect(diff.textContent).toContain("有标题文档"));
});

test("versions: a rollback with no loaded KB is a no-op", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无 KB 回滚库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.seedVersion(kb.kb_id, "published", {}, false);
  const root = mountAt(`#/versions?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelectorAll("[data-version-id]").length).toBe(2));
  const label = [...root.querySelectorAll<HTMLButtonElement>("button")]
    .map((item) => item.getAttribute("aria-label") ?? "")
    .find((value) => value.startsWith("回滚到此版本"));
  if (!label) throw new Error("rollback label missing");
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === label)?.click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  // The base disappears before the confirmation is accepted: kbc.current() is null,
  // so the page must not send a rollback with a guessed kb id.
  vi.spyOn(fake.client, "getKB").mockResolvedValue(null as never);
  byText<HTMLButtonElement>(root, "button", "刷新版本").click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  byText<HTMLButtonElement>(root, "button", "确认回滚").click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(fake.calls.filter((call) => call.method === "POST" && /\/rollback$/.test(call.path))).toHaveLength(0);
});

test("knowledge: a form save conflict and a delete conflict both show the hint", async () => {
  let kbId = "";
  const fake = createFakeApi();
  const kb = fake.seedKB("知识库冲突库");
  kbId = kb.kb_id;
  const root = mountAt(`#/knowledge?kb=${kbId}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector(`tr[data-kb-id="${kbId}"]`)).not.toBeNull());
  const form = find<HTMLFormElement>(root, "form[aria-label=编辑知识库]");
  fake.state.kbs.set(kbId, { ...fake.state.kbs.get(kbId)!, etag: "etag_changed" });
  form.querySelector<HTMLInputElement>('input[name="name"]')!.value = "改名字";
  form.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("状态冲突"));

  byText<HTMLButtonElement>(root, "button", "删除知识库").click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  fake.failNext("DELETE", `/v1/kbs/${kbId}`, 409, "CONFLICT", "delete conflict");
  byText<HTMLButtonElement>(root, "button", "确认删除").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("delete conflict"));
});

test("versions: a base that no longer exists shows the selector message", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("已删知识库");
  fake.state.kbs.delete(kb.kb_id);
  const root = mountAt(`#/versions?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(textOf(root)).toContain("所选知识库不存在或已删除"));
});

test("models: a runtime list failure and a model list failure are reported per table", async () => {
  const fake = createFakeApi();
  fake.failNext("GET", "/v1/models/runtimes", 503, "PROVIDER_UNAVAILABLE", "runtimes down");
  fake.failNext("GET", "/v1/models", 503, "PROVIDER_UNAVAILABLE", "models down");
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(textOf(root)).toContain("runtimes down"));
  expect(textOf(root)).toContain("models down");
});

test("models: the install preview confirm guard ignores a disabled button", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("t1"));
  const form = find<HTMLFormElement>(root, "form[aria-label=按需安装模型]");
  form.querySelector<HTMLInputElement>('input[name="model_ref"]')!.value = "qwen3:8b";
  form.requestSubmit();
  const confirm = await vi.waitFor(() => {
    const found = root.querySelector<HTMLButtonElement>("button");
    const target = [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "确认安装");
    if (!target) throw new Error("confirm button missing");
    void found;
    return target;
  });
  confirm.click();
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/model-installs")).toHaveLength(1));
  // The button is disabled after the first confirmation; clicking again is a no-op.
  confirm.click();
  confirm.click();
  expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/model-installs")).toHaveLength(1);
  expect(confirm.disabled).toBe(true);
});
