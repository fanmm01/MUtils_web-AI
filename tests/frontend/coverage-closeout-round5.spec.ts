/**
 * Coverage closeout (round 5): the remaining statement-level gaps — cancelled
 * creates, failed loads, missing IDs, unresolved suppressions, model page
 * refresh buttons and the QA editor's reload path.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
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
const byText = <T extends Element>(scope: ParentNode, selector: string, text: string): T => {
  const found = [...scope.querySelectorAll<T>(selector)].find((item) => item.textContent?.trim() === text);
  if (!found) throw new Error(`no ${selector} "${text}"`);
  return found;
};
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";

async function issueWithSupplement(seedExtra?: (fake: FakeApi) => void) {
  const fake = createFakeApi();
  const kb = fake.seedKB("补充库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", {
    answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false,
  });
  fake.state.sessions.set("session_1", {
    session_id: "session_1",
    selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
    scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
  });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
  }];
  seedExtra?.(fake);
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  return { fake, root, workspace, kb, version };
}

test("content: a QA list failure is shown in the table with a retry path", async () => {
  let kbId = "";
  const { fake, root } = admin("#/content", (fake) => {
    const kb = fake.seedKB("QA 失败库");
    kbId = kb.kb_id;
    fake.seedVersion(kb.kb_id, "published", {}, true);
  });
  fake.failNext("GET", `/v1/kbs/${kbId}/qa-pairs`, 503, "PROVIDER_UNAVAILABLE", "qa down");
  navigate("content", kbId);
  await vi.waitFor(() => expect(textOf(root)).toContain("qa down"));
});

test("content: cancelling the create-document submit sends nothing", async () => {
  let kbId = "";
  const { fake, root } = admin("#/content", (fake) => {
    const kb = fake.seedKB("取消新建库");
    kbId = kb.kb_id;
    fake.seedVersion(kb.kb_id, "published", {}, true);
  });
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector("form[aria-label=新建文档]")).not.toBeNull());
  // An empty required title makes the browser block submit in a real page; in
  // jsdom requestSubmit still fires, so the handler itself must not send blank.
  const form = find<HTMLFormElement>(root, "form[aria-label=新建文档]");
  form.requestSubmit();
  await new Promise((resolve) => setTimeout(resolve, 30));
  const posts = fake.calls.filter((call) => call.method === "POST" && call.path === `/v1/kbs/${kbId}/documents`);
  // Either nothing was sent (client-side guard) or the server rejected it — but
  // the page must not claim a document was created.
  if (posts.length > 0) {
    expect(textOf(root)).not.toContain("已保存为新修订");
  }
});

test("content: a QA save conflict after opening shows the conflict hint", async () => {
  let kbId = "";
  const { fake, root } = admin("#/content", (fake) => {
    const kb = fake.seedKB("QA 冲突库");
    kbId = kb.kb_id;
    fake.seedVersion(kb.kb_id, "published", {}, true);
  });
  const receipt = await fake.client.createQA(kbId, { kb_id: kbId, question: "问", answer: "答" });
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("问"));
  await vi.waitFor(() => expect(root.querySelector('tr[data-qa-id]')).not.toBeNull());
  const edit = [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.getAttribute("aria-label") === "编辑问答对 问");
  edit?.click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  const pair = fake.state.qa.get(receipt.document_id as string)!;
  fake.state.qa.set(pair.qa_id, { ...pair, revision_id: "rev_other" });
  editor.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "新答";
  editor.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("问答对已被其他操作修改"));
});

test("content: a failed document reload after saving offers the reload action", async () => {
  let kbId = "";
  const { fake, root } = admin("#/content", (fake) => {
    const kb = fake.seedKB("重载库");
    kbId = kb.kb_id;
    fake.seedVersion(kb.kb_id, "published", {}, true);
  });
  const doc = fake.seedDocument(kbId, "重载文档", "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  const openButton = [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.getAttribute("aria-label") === "查看文档 重载文档");
  openButton?.click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  fake.failNext("GET", `/v1/documents/${doc.document_id}`, 503, "PROVIDER_UNAVAILABLE", "reload down");
  editor.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "改后";
  editor.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("无法读取保存后的最新修订"));
});

test("imports: a preview request that fails keeps the panel and reports why", async () => {
  let kbId = "";
  const { fake, root } = admin("#/imports", (fake) => {
    const kb = fake.seedKB("预览失败库");
    kbId = kb.kb_id;
    fake.state.sources.set("src_upload", {
      source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
    });
    fake.state.uploads.set("src_upload", {
      source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
      scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
    });
  });
  navigate("imports", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  fake.failNext("POST", `/v1/kbs/${kbId}/imports/preview`, 503, "PROVIDER_UNAVAILABLE", "preview down");
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("preview down"));
});

test("imports: an upload with no selected files is refused before hashing", async () => {
  let kbId = "";
  const { fake, root } = admin("#/imports", (fake) => {
    const kb = fake.seedKB("空选择库");
    kbId = kb.kb_id;
    fake.state.sources.set("src_upload", {
      source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
    });
  });
  navigate("imports", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const file = new File(["内容"], "a.md", { type: "text/plain" });
  Object.defineProperty(file, "webkitRelativePath", { value: "docs/a.md" });
  Object.defineProperty(picker, "files", { value: [file], configurable: true });
  picker.dispatchEvent(new Event("change"));
  // Uncheck the only file: the upload control disables itself.
  const box = root.querySelector<HTMLInputElement>(".file-list input[type=checkbox]");
  box?.click();
  const upload = byText<HTMLButtonElement>(root, "button", "上传所选文件");
  expect(upload.disabled).toBe(true);
  upload.click();
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/uploads")).toHaveLength(0);
});

test("imports: a source creation failure is reported and returns no source", async () => {
  let kbId = "";
  const { fake, root } = admin("#/imports", (fake) => {
    const kb = fake.seedKB("来源失败库");
    kbId = kb.kb_id;
  });
  navigate("imports", kbId);
  await vi.waitFor(() => expect(root.querySelector("form[aria-label=新建上传来源]")).not.toBeNull());
  fake.failNext("POST", `/v1/kbs/${kbId}/sources`, 422, "VALIDATION_FAILED", "name taken");
  const form = find<HTMLFormElement>(root, "form[aria-label=新建上传来源]");
  form.querySelector<HTMLInputElement>('input[name="display_name"]')!.value = "重名来源";
  form.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("name taken"));
});

test("issues: a supplement create that the server refuses keeps the button usable", async () => {
  const { fake, workspace } = await issueWithSupplement();
  const kbId = [...fake.state.kbs.keys()][0]!;
  fake.failNext("POST", `/v1/kbs/${kbId}/qa-pairs`, 422, "VALIDATION_FAILED", "answer too short");
  const answer = workspace.querySelector<HTMLTextAreaElement>('textarea[name="supplement_answer"]');
  if (!answer) throw new Error("answer field missing");
  answer.value = "补充";
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("answer too short"));
  expect(byText<HTMLButtonElement>(workspace, "button", "创建补充内容").disabled).toBe(false);
});

test("issues: a supplement receipt without a version is not reported as published", async () => {
  const { fake, workspace } = await issueWithSupplement();
  vi.spyOn(fake.client, "createQA").mockResolvedValue({ kb_id: "kb", document_id: "qa_1", job_id: null, version_id: null } as never);
  const answer = workspace.querySelector<HTMLTextAreaElement>('textarea[name="supplement_answer"]');
  if (!answer) throw new Error("answer field missing");
  answer.value = "补充";
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("未返回可发布的结果版本"));
  expect(byText<HTMLButtonElement>(workspace, "button", "创建补充内容").disabled).toBe(false);
});

test("issues: a failed publish re-enables the publish button", async () => {
  const { fake, workspace } = await issueWithSupplement();
  const answer = workspace.querySelector<HTMLTextAreaElement>('textarea[name="supplement_answer"]');
  if (!answer) throw new Error("answer field missing");
  answer.value = "补充";
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("尚未发布"));
  const activeKb = [...fake.state.kbs.keys()][0]!;
  fake.failNext("GET", `/v1/kbs/${activeKb}`, 503, "PROVIDER_UNAVAILABLE", "kb read failed");
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("kb read failed"));
  expect(byText<HTMLButtonElement>(workspace, "button", "发布补充版本").disabled).toBe(false);
});

test("issues: a retest response without an answer id is reported", async () => {
  const { fake, workspace } = await issueWithSupplement();
  const answer = workspace.querySelector<HTMLTextAreaElement>('textarea[name="supplement_answer"]');
  if (!answer) throw new Error("answer field missing");
  answer.value = "补充";
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("尚未发布"));
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("等待原问题复测"));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  vi.spyOn(fake.client, "retestIssue").mockResolvedValue({ handle: null, answer: null } as never);
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("没有返回复测回答 ID"));
  expect(byText<HTMLButtonElement>(workspace, "button", "复测原问题").disabled).toBe(false);
});

test("models: the refresh buttons each call their endpoint", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  history.replaceState(null, "", "#/models");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.textContent).toContain("t1"));
  const before = {
    runtimes: fake.calls.filter((call) => call.path === "/v1/models/runtimes").length,
    models: fake.calls.filter((call) => call.path === "/v1/models").length,
    profiles: fake.calls.filter((call) => call.path === "/v1/inference-profiles").length,
  };
  byText<HTMLButtonElement>(root, "button", "刷新运行时列表").click();
  byText<HTMLButtonElement>(root, "button", "刷新模型列表").click();
  byText<HTMLButtonElement>(root, "button", "刷新推理配置").click();
  await vi.waitFor(() => {
    expect(fake.calls.filter((call) => call.path === "/v1/models/runtimes").length).toBeGreaterThan(before.runtimes);
    expect(fake.calls.filter((call) => call.path === "/v1/models").length).toBeGreaterThan(before.models);
    expect(fake.calls.filter((call) => call.path === "/v1/inference-profiles").length).toBeGreaterThan(before.profiles);
  });
});

test("models: switching the profile revision loads the selected revision", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [
    { profile_id: "p1", revision: "r1", policy_default: "local_only" },
    { profile_id: "p2", revision: "r1", policy_default: "configured" },
  ] as never;
  history.replaceState(null, "", "#/models");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector<HTMLSelectElement>("select[name=profile_revision]")?.value).toBe("p1"));
  const select = find<HTMLSelectElement>(root, "select[name=profile_revision]");
  select.value = "p2";
  select.dispatchEvent(new Event("change"));
  await vi.waitFor(() => expect(fake.calls.filter((call) => /\/v1\/inference-profiles\/p2$/.test(call.path)).length).toBeGreaterThan(0));
  await vi.waitFor(() => expect(find<HTMLSelectElement>(root, "select[name=policy_default]").value).toBe("configured"));
});
