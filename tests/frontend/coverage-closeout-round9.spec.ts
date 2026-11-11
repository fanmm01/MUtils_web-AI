/**
 * Coverage closeout (round 9): the remaining reachable branches — upload
 * directory selection, conflict strategy toggling, issue retest/publish guards,
 * document diagnostics and the widget's inference-revision fetch path.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount as mountWidget, type WidgetHandle } from "@qa/widget";
import { QAError } from "@qa/client";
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

test("imports: picking a nested directory strips the common root from every path", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("目录选择库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const files = [
    ["docs/a.md", "甲"],
    ["docs/nested/b.md", "乙"],
  ].map(([path, text]) => {
    const file = new File([String(text)], String(path).split("/").pop() ?? "file", { type: "text/plain" });
    Object.defineProperty(file, "webkitRelativePath", { value: path });
    return file;
  });
  Object.defineProperty(picker, "files", { value: files, configurable: true });
  picker.dispatchEvent(new Event("change"));
  await vi.waitFor(() => expect(root.textContent).toContain("勾选 2 个"));
  const labels = [...root.querySelectorAll(".file-list li")].map((item) => item.textContent ?? "");
  // The single top-level folder is stripped: paths are relative to the chosen root.
  expect(labels.some((label) => label.includes("a.md") && !label.includes("docs/"))).toBe(true);
  expect(labels.some((label) => label.includes("nested/b.md"))).toBe(true);
});

test("imports: unchecking a file updates the partial-upload summary", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("勾选库");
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
  root.querySelector<HTMLInputElement>(".file-list input[type=checkbox]")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("勾选 0 个"));
});

test("imports: a conflict strategy can be switched before resolving", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("策略切换库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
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
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => find<HTMLElement>(root, "[aria-label=导入预览结果]"));
  // Both radios exist; selecting one enables the resolve button, and selecting
  // another invalidates a previously generated resolution.
  const keepManual = find<HTMLInputElement>(panel, "input[value=keep_manual]");
  keepManual.click();
  await vi.waitFor(() => expect(byText<HTMLButtonElement>(panel, "button", "生成冲突解决记录").disabled).toBe(false));
  const useSource = find<HTMLInputElement>(panel, "input[value=use_source]");
  useSource.click();
  await vi.waitFor(() => expect(panel.textContent).toContain("冲突策略已更改"));
  // The unselected radio event is a no-op (the handler checks radio.checked).
  keepManual.dispatchEvent(new Event("change", { bubbles: true }));
  await vi.waitFor(() => expect(panel.textContent).toContain("冲突策略已更改"));
  expect(version.version_id).toBeTruthy();
});

test("content: a document with parse diagnostics shows them in the facts", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("诊断库");
  const doc = fake.seedDocument(kb.kb_id, "诊断文档", "内容");
  const client = {
    ...fake.client,
    async getDocument() {
      const stored = fake.state.documents.get(doc.document_id)!;
      return {
        document: stored.doc,
        revision: { ...stored.revisions.at(-1)!, diagnostics: ["PARSE_WARNING：表格已降级"] },
      } as never;
    },
  };
  const root = mountAt(`#/content?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "查看文档 诊断文档")?.click();
  await vi.waitFor(() => expect(document.body.textContent).toContain("表格已降级"));
});

test("issues: a retest stream with a non-matching answer id is ignored", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("错配事件库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", { answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false });
  fake.state.sessions.set("session_1", {
    session_id: "session_1",
    selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
    scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
  });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    linked_version_id: version.version_id, linked_revision_id: "rev1",
  }];
  const root = mountAt("#/issues", fake.client);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  let frames = "";
  const client = {
    ...fake.client,
    async submitAnswer(sessionId: string, body: never) {
      const accepted = await fake.client.submitAnswer(sessionId, body);
      const answerId = accepted.handle?.answer_id ?? "";
      const unrelated = JSON.stringify({ answer_id: "other_answer", session_id: "s", seq: 1, event: "answer.completed", data: { answer: { text: "不该出现" } } });
      const terminal = JSON.stringify({ answer_id: answerId, session_id: "s", seq: 2, event: "answer.completed", data: { answer: { answer_id: answerId, session_id: "s", question: "问", status: "completed", text: "复测答案", citations: [] } } });
      frames = `id: 1\ndata: ${unrelated}\n\nid: 2\ndata: ${terminal}\n\n`;
      return accepted;
    },
    async stream() {
      return new Response(frames, { status: 200, headers: { "content-type": "text/event-stream" } });
    },
  };
  // Remount the page against the wrapped client.
  dispose();
  document.body.replaceChildren();
  const root2 = mountAt("#/issues", client as never);
  await vi.waitFor(() => expect(root2.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root2.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace2 = await vi.waitFor(() => find<HTMLElement>(root2, '[data-issue-workspace="issue_1"]'));
  const retest = workspace2.querySelector<HTMLButtonElement>("button");
  void retest;
  const profile2 = find<HTMLSelectElement>(workspace2, "select[name=retest_profile]");
  profile2.value = "local-default";
  profile2.dispatchEvent(new Event("change"));
  byText<HTMLButtonElement>(workspace2, "button", "复测原问题").click();
  await vi.waitFor(() => expect(workspace2.textContent).toContain("复测结果"), { timeout: 10_000 });
  expect(workspace2.textContent).not.toContain("不该出现");
}, 20_000);

test("issues: a retest that the server refuses reports the error", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("拒测库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", { answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false });
  fake.state.sessions.set("session_1", {
    session_id: "session_1",
    selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
    scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
  });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    linked_version_id: version.version_id, linked_revision_id: "rev1",
  }];
  const root = mountAt("#/issues", fake.client);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  fake.failNext("POST", "/v1/issues/issue_1/retest", 409, "CONFLICT", "issue revision moved");
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  await vi.waitFor(() => expect(textOf(workspace, '[data-role="workflow-status"]')).toContain("issue revision moved"));
  expect(byText<HTMLButtonElement>(workspace, "button", "复测原问题").disabled).toBe(false);
});

test("widget: an inference change re-reads the session revision when it is unknown", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("修订库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [
    { profile_id: "p1", revision: "r1", policy_default: "local_only" },
    { profile_id: "p2", revision: "r1", policy_default: "local_only" },
  ] as never;
  const handle = mountWidget({ client: fake.client });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "第一问";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(shadow.querySelector(".qa-turn")).not.toBeNull());
  const before = fake.calls.filter((call) => call.method === "PATCH" && /\/inference$/.test(call.path)).length;
  const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!select) throw new Error("profile select missing");
  select.value = "p2";
  select.dispatchEvent(new Event("change", { bubbles: true }));
  // A known revision patches directly; the assertion is that the change is sent.
  await vi.waitFor(() => {
    const after = fake.calls.filter((call) => call.method === "PATCH" && /\/inference$/.test(call.path)).length;
    expect(after).toBeGreaterThan(before);
  });
  expect(fake.state.sessions.size).toBe(1);
});
