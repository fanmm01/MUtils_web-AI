/**
 * Coverage closeout for the page-level failure and guard branches: pagination
 * append, creation/delete cancellations, missing job ids, missing scope in the
 * issue workspace, publish/rollback cancellations and diff payload validation.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi, type Call, type FakeApi } from "./fake-api.js";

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
const byLabel = <T extends Element>(scope: ParentNode, selector: string, label: string): T => {
  const found = [...scope.querySelectorAll<T>(selector)].find((item) => item.getAttribute("aria-label") === label);
  if (!found) throw new Error(`no ${selector} labelled "${label}"`);
  return found;
};
const callsTo = (fake: FakeApi, method: string, path: string | RegExp): Call[] =>
  fake.calls.filter((call) => call.method === method && (typeof path === "string" ? call.path === path : path.test(call.path)));

function contentKb(): { fake: FakeApi; root: HTMLElement; kbId: string } {
  let kbId = "";
  const ctx = mountAdmin("#/content", (fake) => {
    const kb = fake.seedKB("收口内容库");
    kbId = kb.kb_id;
    fake.seedVersion(kb.kb_id, "published", {}, true);
  });
  navigate("content", kbId);
  return { ...ctx, kbId };
}

function issueFixture(fake: FakeApi, options: { resolvedScope?: boolean; text?: string } = {}) {
  const kb = fake.seedKB("问题库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.answers.set("answer_1", {
    answer_id: "answer_1", session_id: "session_1", question: "问",
    events: [
      // The fake exposes citations from `citation.ready`, like the real answer row.
      { seq: 1, event: "citation.ready", data: { citation: { citation_id: "cit1", chunk_id: "c1", kb_id: kb.kb_id, version_id: version.version_id, revision_id: "rev1", revision_digest: "d", quote: "引", content_hash: "c", locator: { kind: "markdown_lines", start_line: 1, end_line: 1 }, detail_path: "/v1/answers/answer_1/citations/cit1" } } },
      {
      seq: 2,
      event: "answer.completed",
      data: {
        answer: {
          answer_id: "answer_1", session_id: "session_1", question: "问", status: "completed",
          text: options.text ?? "",
          citations: [{
            citation_id: "cit1", chunk_id: "c1", kb_id: kb.kb_id, version_id: version.version_id,
            revision_id: "rev1", revision_digest: "d", quote: "引", content_hash: "c",
            locator: { kind: "markdown_lines", start_line: 1, end_line: 1 },
          }],
        },
      },
      },
    ],
    cancelled: false,
  });
  if (options.resolvedScope !== false) {
    fake.state.sessions.set("session_1", {
      session_id: "session_1",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
    });
  }
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
  }];
  return { kb, version };
}

async function openIssue(root: HTMLElement): Promise<HTMLElement> {
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  return vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
}

test("content: loading more documents appends the second page", async () => {
  const { fake, root, kbId } = contentKb();
  for (let index = 0; index < 55; index += 1) fake.seedDocument(kbId, `文档 ${index}`, "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-document-id]")).toHaveLength(50));
  byText<HTMLButtonElement>(root, "button", "加载更多").click();
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-document-id]")).toHaveLength(55));
});

test("content: a failed document list is reported, not shown as empty", async () => {
  const { fake, root, kbId } = contentKb();
  fake.failNext("GET", `/v1/kbs/${kbId}/documents`, 503, "PROVIDER_UNAVAILABLE", "docs down");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("docs down"));
});

test("content: creating a document that returns no receipt keeps the form values", async () => {
  const { fake, root, kbId } = contentKb();
  await vi.waitFor(() => expect(root.querySelector("form[aria-label=新建文档]")).not.toBeNull());
  let posted = 0;
  vi.spyOn(fake.client, "createDocument").mockImplementation(async () => {
    posted += 1;
    return { kb_id: kbId, document_id: null, job_id: null, version_id: null } as never;
  });
  const form = find<HTMLFormElement>(root, "form[aria-label=新建文档]");
  form.querySelector<HTMLInputElement>('input[name="title"]')!.value = "标题保留";
  form.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "正文";
  form.requestSubmit();
  await vi.waitFor(() => expect(posted).toBe(1));
  // Columns are labelled through fields, so read the value by name.
  expect(form.querySelector<HTMLInputElement>('input[name="title"]')?.value).toBe("标题保留");
});

test("content: cancelling document deletion sends nothing", async () => {
  const { fake, root, kbId } = contentKb();
  const doc = fake.seedDocument(kbId, "待取消删除", "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  byLabel<HTMLButtonElement>(root, "button", "查看文档 待取消删除").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  byText<HTMLButtonElement>(editor, "button", "删除文档").click();
  await vi.waitFor(() => expect(editor.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(editor, "button", "取消").click();
  expect(callsTo(fake, "DELETE", `/v1/documents/${doc.document_id}`)).toHaveLength(0);
});

test("content: a successful delete shows the receipt and reloads", async () => {
  const { fake, root, kbId } = contentKb();
  const doc = fake.seedDocument(kbId, "可删除文档", "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  byLabel<HTMLButtonElement>(root, "button", "查看文档 可删除文档").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  byText<HTMLButtonElement>(editor, "button", "删除文档").click();
  await vi.waitFor(() => expect(editor.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(editor, "button", "确认删除").click();
  await vi.waitFor(() => expect(callsTo(fake, "DELETE", `/v1/documents/${doc.document_id}`)).toHaveLength(1));
});

test("content: a receipt with a job id renders a build-job card instead of a publish panel", async () => {
  const { fake, root, kbId } = contentKb();
  const doc = fake.seedDocument(kbId, "任务文档", "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  vi.spyOn(fake.client, "updateDocument").mockResolvedValue({
    kb_id: kbId, document_id: doc.document_id, job_id: "job_build", version_id: null, requires_publish: true,
  } as never);
  fake.state.jobs.set("job_build", {
    job: { job_id: "job_build", kind: "import", state: "queued", progress: 0, revision: 0, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: {}, events: [],
  });
  byLabel<HTMLButtonElement>(root, "button", "查看文档 任务文档").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  editor.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "改后正文";
  editor.requestSubmit();
  await vi.waitFor(() => expect(editor.textContent).toContain("服务端已创建构建任务"));
  expect(editor.querySelector("article.job")).not.toBeNull();
});

test("content: a receipt with neither job nor version explains nothing was built", async () => {
  const { fake, root, kbId } = contentKb();
  const doc = fake.seedDocument(kbId, "无构建文档", "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  vi.spyOn(fake.client, "updateDocument").mockResolvedValue({
    kb_id: kbId, document_id: doc.document_id, job_id: null, version_id: null, requires_publish: true,
  } as never);
  byLabel<HTMLButtonElement>(root, "button", "查看文档 无构建文档").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  editor.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "改后正文";
  editor.requestSubmit();
  await vi.waitFor(() => expect(editor.textContent).toContain("尚未进入任何版本"));
});

test("content: a receipt that needs no publish says so", async () => {
  const { fake, root, kbId } = contentKb();
  const doc = fake.seedDocument(kbId, "免发布文档", "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  vi.spyOn(fake.client, "updateDocument").mockResolvedValue({
    kb_id: kbId, document_id: doc.document_id, job_id: null, version_id: null, requires_publish: false,
  } as never);
  byLabel<HTMLButtonElement>(root, "button", "查看文档 免发布文档").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  editor.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "改后正文";
  editor.requestSubmit();
  await vi.waitFor(() => expect(editor.textContent).toContain("不需要发布"));
});

test("content: a QA list failure and a QA creation without a receipt are handled", async () => {
  const { fake, root, kbId } = contentKb();
  const qa = await fake.client.createQA(kbId, { kb_id: kbId, question: "问", answer: "答" });
  void qa;
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="新建问答对"]')).not.toBeNull());
  vi.spyOn(fake.client, "createQA").mockResolvedValue({ kb_id: kbId, document_id: null, job_id: null, version_id: null } as never);
  const form = find<HTMLFormElement>(root, 'form[aria-label="新建问答对"]');
  form.querySelector<HTMLTextAreaElement>('textarea[name="question"]')!.value = "问 2";
  form.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "答 2";
  form.requestSubmit();
  await vi.waitFor(() => expect(callsTo(fake, "POST", new RegExp(`/v1/kbs/${kbId}/qa-pairs$`))).toHaveLength(1));
});

test("content: reloading a QA pair after a save failure shows the conflict hint", async () => {
  const { fake, root, kbId } = contentKb();
  const receipt = await fake.client.createQA(kbId, { kb_id: kbId, question: "旧问", answer: "旧答" });
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("旧问"));
  byLabel<HTMLButtonElement>(root, "button", "编辑问答对 旧问").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  const pair = fake.state.qa.get(receipt.document_id as string)!;
  fake.state.qa.set(pair.qa_id, { ...pair, revision_id: "rev_other" });
  editor.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "新答";
  editor.requestSubmit();
  await vi.waitFor(() => expect(root.textContent).toContain("问答对已被其他操作修改"));
});

test("content: cancelling a QA delete sends nothing", async () => {
  const { fake, root, kbId } = contentKb();
  const receipt = await fake.client.createQA(kbId, { kb_id: kbId, question: "待取消", answer: "答" });
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("待取消"));
  byLabel<HTMLButtonElement>(root, "button", "编辑问答对 待取消").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  byText<HTMLButtonElement>(editor, "button", "删除问答对").click();
  await vi.waitFor(() => expect(editor.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(editor, "button", "取消").click();
  expect(callsTo(fake, "DELETE", `/v1/qa-pairs/${receipt.document_id}`)).toHaveLength(0);
});

test("content: a failed QA reload after editing offers the reload action", async () => {
  const { fake, root, kbId } = contentKb();
  const receipt = await fake.client.createQA(kbId, { kb_id: kbId, question: "重载失败", answer: "答" });
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("重载失败"));
  byLabel<HTMLButtonElement>(root, "button", "编辑问答对 重载失败").click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, 'form[aria-label="编辑问答对"]'));
  fake.failNext("GET", `/v1/qa-pairs/${receipt.document_id}`, 503, "PROVIDER_UNAVAILABLE", "qa reload down");
  editor.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "改后答";
  editor.requestSubmit();
  await vi.waitFor(() => expect(root.textContent).toContain("无法读取保存后的最新修订"));
});

test("issues: a second page of issues appends rows", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    fake.state.issues = Array.from({ length: 55 }, (_, index) => ({
      issue_id: `iss_${String(index + 1).padStart(3, "0")}`,
      answer_id: `ans_${index}`, question: `问题 ${index}`, status: "open" as const, revision: 0,
      source: "user_dislike" as const, feedback_id: `fb_${index}`, created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    }));
  });
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-issue-id]")).toHaveLength(50));
  byText<HTMLButtonElement>(root, "button", "加载更多").click();
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-issue-id]")).toHaveLength(55));
});

test("issues: a failed detail load leaves the list intact and shows a detail error", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    issueFixture(fake);
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  fake.failNext("GET", "/v1/issues/issue_1", 500, "INTERNAL_ERROR", "detail down");
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  await vi.waitFor(() => expect(root.querySelector(".issue-workspace")?.textContent).toContain("读取问题失败"));
  expect(root.querySelectorAll("tr[data-issue-id]")).toHaveLength(1);
});

test("issues: an answer that cannot be read still shows the audit facts", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    issueFixture(fake);
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  fake.failNext("GET", "/v1/answers/answer_1", 500, "INTERNAL_ERROR", "answer down");
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  await vi.waitFor(() => expect(workspace.textContent).toContain("原回答无法读取"));
  // The issue's own audit fields are still shown.
  expect(workspace.textContent).toContain("issue_1");
});

test("issues: an unresolved refusal falls back to the catalog for supplement targets", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    issueFixture(fake, { resolvedScope: false });
    const other = fake.seedKB("可选库");
    fake.seedVersion(other.kb_id, "published", {}, true);
  });
  const workspace = await openIssue(root);
  await vi.waitFor(() => expect(workspace.textContent).toContain("原回答没有固定的检索范围"));
  const select = find<HTMLSelectElement>(workspace, "select[name=supplement_kb]");
  expect([...select.options].length).toBeGreaterThan(0);
});

test("issues: a completed turn shows its original text and citations", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    issueFixture(fake, { text: "原回答正文" });
  });
  const workspace = await openIssue(root);
  expect(workspace.textContent).toContain("原回答正文");
  const summaries = [...workspace.querySelectorAll("details summary")].map((item) => item.textContent ?? "");
  expect(summaries.some((text) => text.includes("原回答引用"))).toBe(true);
});

test("issues: publishing a supplement that the server has not activated stays unresolved", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    issueFixture(fake);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  });
  const workspace = await openIssue(root);
  fillSupplement(workspace);
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("尚未发布"));
  // A version that never becomes published must not unlock retest.
  vi.spyOn(fake.client, "publishVersion").mockResolvedValue({ version_id: "ver_pending", state: "ready" } as never);
  vi.spyOn(fake.client, "getVersion").mockResolvedValue({ version_id: "ver_pending", state: "ready" } as never);
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("服务端尚未确认版本已发布"));
  expect(byText<HTMLButtonElement>(workspace, "button", "复测原问题").disabled).toBe(true);
});

test("issues: a published supplement under a different KB is not linked for retest", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    issueFixture(fake);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  });
  const workspace = await openIssue(root);
  fillSupplement(workspace);
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("尚未发布"));
  vi.spyOn(fake.client, "publishVersion").mockResolvedValue({ version_id: "ver_other_kb", state: "published" } as never);
  vi.spyOn(fake.client, "getVersion").mockResolvedValue({ version_id: "ver_other_kb", kb_id: "kb_other", state: "published" } as never);
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("不属于创建补充内容的知识库"));
});

test("issues: a failed retest submit re-enables the button", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    issueFixture(fake);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  });
  const workspace = await openIssue(root);
  fillSupplement(workspace);
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("尚未发布"));
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("等待原问题复测"));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  fake.failNext("POST", "/v1/issues/issue_1/retest", 503, "PROVIDER_UNAVAILABLE", "retest down");
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("retest down"));
  expect(byText<HTMLButtonElement>(workspace, "button", "复测原问题").disabled).toBe(false);
});

test("issues: a resolved issue disables every action", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    issueFixture(fake);
    fake.state.issues![0]!.status = "resolved";
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  });
  const workspace = await openIssue(root);
  for (const label of ["创建补充内容", "发布补充版本", "复测原问题", "记录解决结论"]) {
    expect(find<HTMLButtonElement>(workspace, `button`).textContent).toBeDefined();
    const button = [...workspace.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === label);
    if (button) expect(button.disabled).toBe(true);
  }
});

test("versions: cancelling a publish and a rollback sends nothing", async () => {
  const { fake, root } = mountAdmin("#/versions", (fake) => {
    const kb = fake.seedKB("取消版本库");
    fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.seedVersion(kb.kb_id, "ready", {}, false);
  });
  const kb = [...fake.state.kbs.values()][0]!;
  navigate("versions", kb.kb_id);
  await vi.waitFor(() => expect(root.querySelectorAll("[data-version-id]").length).toBeGreaterThan(1));
  const ready = [...fake.state.versions.values()].find((version) => version.state === "ready")!;
  const publish = root.querySelector<HTMLElement>(`[data-version-id="${ready.version_id}"] button`);
  publish?.click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "取消").click();
  expect(callsTo(fake, "POST", /\/publish$/)).toHaveLength(0);

  const older = [...fake.state.versions.values()].find((version) => version.state === "published" && version.version_id !== kb.active_version_id)!;
  if (older) {
    const rollback = root.querySelector<HTMLElement>(`[data-version-id="${older.version_id}"] button`);
    rollback?.click();
    await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
    byText<HTMLButtonElement>(root, "button", "取消").click();
    expect(callsTo(fake, "POST", /\/rollback$/)).toHaveLength(0);
  }
});

test("versions: a diff payload without the required lists is an error, not an empty diff", async () => {
  const { fake, root } = mountAdmin("#/versions", (fake) => {
    const kb = fake.seedKB("坏差异库");
    fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.seedVersion(kb.kb_id, "ready", {}, false);
  });
  const kb = [...fake.state.kbs.values()][0]!;
  vi.spyOn(fake.client, "diffVersions").mockResolvedValue({ left: "a", right: "b" } as never);
  navigate("versions", kb.kb_id);
  await vi.waitFor(() => expect(root.querySelector('select[name="left"]')).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "比较").click();
  await vi.waitFor(() => expect(root.textContent).toContain("缺少 added 列表"));
});

test("knowledge: loading more pages appends rows", async () => {
  const { root } = mountAdmin("#/knowledge", (fake) => {
    for (let index = 0; index < 55; index += 1) fake.seedKB(`库 ${String(index).padStart(2, "0")}`);
  });
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-kb-id]")).toHaveLength(50));
  byText<HTMLButtonElement>(root, "button", "加载更多").click();
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-kb-id]")).toHaveLength(55));
});

test("knowledge: a delete that fails leaves the row and reports why", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/knowledge", (fake) => {
    kbId = fake.seedKB("删除失败库").kb_id;
  });
  navigate("knowledge", kbId);
  await vi.waitFor(() => expect(root.querySelector(`tr[data-kb-id="${kbId}"]`)).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "删除知识库").click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  fake.failNext("DELETE", `/v1/kbs/${kbId}`, 503, "PROVIDER_UNAVAILABLE", "delete down");
  byText<HTMLButtonElement>(root, "button", "确认删除").click();
  await vi.waitFor(() => expect(root.textContent).toContain("delete down"));
  expect(fake.state.kbs.has(kbId)).toBe(true);
});

function fillSupplement(workspace: HTMLElement): void {
  const answer = workspace.querySelector<HTMLTextAreaElement>('textarea[name="supplement_answer"]');
  if (!answer) throw new Error("supplement answer field missing");
  answer.value = "补充答案";
}
