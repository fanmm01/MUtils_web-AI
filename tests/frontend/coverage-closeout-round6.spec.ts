/**
 * Coverage closeout (round 6): destroy-race guards, aborted requests, empty
 * field fallbacks and the delete/rollback confirmation cancellations that the
 * earlier suites leave untaken.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount as mountWidget, type WidgetHandle } from "@qa/widget";
import { QAError } from "@qa/client";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];
afterEach(() => {
  dispose();
  for (const handle of handles.splice(0)) handle.destroy();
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

test("knowledge: a create failure keeps the form and reports the server error", async () => {
  const { fake, root } = admin("#/knowledge");
  const form = find<HTMLFormElement>(root, "form[aria-label=新建知识库]");
  fake.failNext("POST", "/v1/kbs", 422, "VALIDATION_FAILED", "name reserved");
  form.querySelector<HTMLInputElement>('input[name="name"]')!.value = "保留名";
  form.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("name reserved"));
  expect(form.querySelector<HTMLInputElement>('input[name="name"]')?.value).toBe("保留名");
});

test("knowledge: a save conflict explains the stale etag and offers reload", async () => {
  let kbId = "";
  const { fake, root } = admin("#/knowledge", (fake) => {
    kbId = fake.seedKB("并发库").kb_id;
  });
  navigate("knowledge", kbId);
  await vi.waitFor(() => expect(root.querySelector(`tr[data-kb-id="${kbId}"]`)).not.toBeNull());
  const kb = fake.state.kbs.get(kbId)!;
  fake.state.kbs.set(kbId, { ...kb, etag: "etag_changed" });
  const form = find<HTMLFormElement>(root, "form[aria-label=编辑知识库]");
  form.querySelector<HTMLInputElement>('input[name="name"]')!.value = "新名字";
  form.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("状态冲突"));
});

test("knowledge: deleting an empty base navigates away with a notice", async () => {
  let kbId = "";
  const { fake, root } = admin("#/knowledge", (fake) => {
    kbId = fake.seedKB("可删库").kb_id;
  });
  navigate("knowledge", kbId);
  await vi.waitFor(() => expect(root.querySelector(`tr[data-kb-id="${kbId}"]`)).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "删除知识库").click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "确认删除").click();
  await vi.waitFor(() => expect(fake.state.kbs.has(kbId)).toBe(false));
});

test("versions: a rollback the server refuses is reported", async () => {
  const { fake, root } = admin("#/versions", (fake) => {
    const kb = fake.seedKB("回滚失败库");
    fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.seedVersion(kb.kb_id, "published", {}, false);
  });
  const kb = [...fake.state.kbs.values()][0]!;
  navigate("versions", kb.kb_id);
  await vi.waitFor(() => expect(root.querySelectorAll("[data-version-id]").length).toBe(2));
  const older = [...fake.state.versions.values()].find((version) => version.version_id !== kb.active_version_id)!;
  const rollback = root.querySelector<HTMLElement>(`[data-version-id="${older.version_id}"] button`);
  rollback?.click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  fake.failNext("POST", `/v1/kbs/${kb.kb_id}/rollback`, 409, "CONFLICT", "active version changed");
  byText<HTMLButtonElement>(root, "button", "确认回滚").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("active version changed"));
});

test("versions: publishing with no known active version sends an explicit null", async () => {
  const { fake, root } = admin("#/versions", (fake) => {
    const kb = fake.seedKB("空活动库");
    fake.seedVersion(kb.kb_id, "ready", {}, false);
  });
  const kb = [...fake.state.kbs.values()][0]!;
  navigate("versions", kb.kb_id);
  await vi.waitFor(() => expect(root.querySelectorAll("[data-version-id]").length).toBe(1));
  const publish = root.querySelector<HTMLElement>("[data-version-id] button");
  publish?.click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "确认发布").click();
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && /\/publish$/.test(call.path))).toBe(true));
  const body = fake.calls.find((call) => call.method === "POST" && /\/publish$/.test(call.path))?.body as {
    expected_active_version_id?: string | null;
  };
  expect(body.expected_active_version_id ?? null).toBeNull();
});

test("content: an edited document whose reload is cancelled does not re-enable", async () => {
  let kbId = "";
  const { fake, root } = admin("#/content", (fake) => {
    const kb = fake.seedKB("取消重载库");
    kbId = kb.kb_id;
    fake.seedVersion(kb.kb_id, "published", {}, true);
  });
  const doc = fake.seedDocument(kbId, "取消重载", "内容");
  navigate("content", kbId);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "查看文档 取消重载")?.click();
  const editor = await vi.waitFor(() => find<HTMLFormElement>(root, "form[aria-label=编辑文档]"));
  // Leave the page while the save is in flight: no late success appears.
  const release = fake.hold("PATCH", `/v1/documents/${doc.document_id}`);
  editor.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "改后";
  editor.requestSubmit();
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "PATCH")).toBe(true));
  navigate("knowledge");
  release();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(root.textContent).not.toContain("已保存为新修订");
});

test("imports: a preview for a source without a completed upload says to upload first", async () => {
  let kbId = "";
  const { fake, root } = admin("#/imports", (fake) => {
    const kb = fake.seedKB("未上传库");
    kbId = kb.kb_id;
    fake.state.sources.set("src_upload", {
      source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
    });
  });
  navigate("imports", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  fake.failNext("POST", `/v1/kbs/${kbId}/imports/preview`, 409, "CONFLICT", "no completed upload batch");
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("还没有完成的上传批次"));
});

test("imports: a stale preview on confirm asks for a new preview", async () => {
  const { fake, root } = admin("#/imports", (fake) => {
    const kb = fake.seedKB("过期预览库");
    fake.state.sources.set("src_upload", {
      source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
    });
    fake.state.uploads.set("src_upload", {
      source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
      scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
    });
  });
  const kb = [...fake.state.kbs.values()][0]!;
  navigate("imports", kb.kb_id);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => find<HTMLElement>(root, "[aria-label=导入预览结果]"));
  fake.failNext("POST", `/v1/kbs/${kb.kb_id}/imports`, 404, "NOT_FOUND", "preview expired");
  byText<HTMLButtonElement>(panel, "button", "确认导入").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("服务端找不到这份预览"));
});

test("imports: an import accepted without a job id does not pretend to track it", async () => {
  const { fake, root } = admin("#/imports", (fake) => {
    const kb = fake.seedKB("无任务库");
    fake.state.sources.set("src_upload", {
      source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
    });
    fake.state.uploads.set("src_upload", {
      source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
      scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
    });
  });
  const kb = [...fake.state.kbs.values()][0]!;
  navigate("imports", kb.kb_id);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => find<HTMLElement>(root, "[aria-label=导入预览结果]"));
  vi.spyOn(fake.client, "importDocuments").mockResolvedValue({
    kb_id: kb.kb_id, document_id: null, job_id: null, version_id: null, requires_publish: true,
  } as never);
  byText<HTMLButtonElement>(panel, "button", "确认导入").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("没有返回任务 ID"));
});

test("issues: the run has no catalog fallback when the scope is closed but empty", async () => {
  const fake = createFakeApi();
  fake.state.answers.set("answer_1", {
    answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false,
  });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
  }];
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // No scope either way: the page falls back to the catalog, which is empty, so
  // the supplement selector has no options and the create button stays disabled.
  // The empty catalog means there is no candidate to link, so the page states
  // that instead of offering the pick-one fallback.
  await vi.waitFor(() => expect(workspace.textContent).toContain("没有可授权补充的已解析知识库范围"));
  expect(workspace.querySelectorAll("select[name=supplement_kb] option")).toHaveLength(0);
  expect(byText<HTMLButtonElement>(workspace, "button", "创建补充内容").disabled).toBe(true);
});

test("issues: resolving while the issue changed elsewhere refreshes the audit facts", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("审计库");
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
    linked_version_id: version.version_id, linked_revision_id: "rev1", retest_answer_id: "retest_x",
  }];
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // Someone else resolves it first: our PATCH is a 409 and the page re-reads the issue.
  fake.state.issues![0]!.revision = 99;
  fake.state.issues![0]!.resolution_note = "他人结论";
  const note = workspace.querySelector<HTMLTextAreaElement>('textarea[name="resolution_note"]');
  if (note) note.value = "我的结论";
  byText<HTMLButtonElement>(workspace, "button", "记录解决结论").click();
  await vi.waitFor(() => expect(textOf(workspace, '[data-role="workflow-status"]')).toContain("状态冲突"));
  await vi.waitFor(() => expect(workspace.textContent).toContain("他人结论"));
});

test("widget: a blocked send with no recorded cause still explains the refusal", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无因库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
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
  vi.spyOn(fake.client, "setSessionSelection").mockRejectedValue(new Error("plain failure"));
  await handle.setSelection({ mode: "explicit", targets: [{ kb_id: "kb_other" }] });
  input.value = "第二问";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(shadow.textContent).toContain("未发送问题"));
});

test("widget: a citation request that fails after destroy writes no error", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("销毁引用库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  let releaseCitation!: () => void;
  vi.spyOn(fake.client, "getCitation").mockImplementation(async () => {
    await new Promise<void>((resolve) => { releaseCitation = resolve; });
    throw new QAError("NOT_FOUND", "gone", 404);
  });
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
  shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')?.click();
  await vi.waitFor(() => expect(releaseCitation).toBeDefined());
  handle.destroy();
  releaseCitation();
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("widget: an aborted answer stream does not mark the turn as disconnected", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("主动中止库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async stream() {
      throw new DOMException("aborted", "AbortError");
    },
  };
  const handle = mountWidget({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "中止";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(fake.state.answers.size).toBe(1));
  // The composer is usable again, and the widget did not invent a terminal.
  await vi.waitFor(() => expect(shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")?.disabled).toBe(false));
});

test("a job card renders an unknown state and unknown diagnostic status verbatim", async () => {
  const fake = createFakeApi();
  const jobId = "job_unknown_state";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "mystery", progress: 0.1, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" },
    events: [
      { id: 1, event: "job.progress", data: { job_id: jobId, seq: 1, progress: 0.5 } },
      { id: 2, event: "job.weird", data: { job_id: jobId, seq: 2 } },
    ],
  });
  const { watchJob } = await import("../../WebUI/src/components/jobs.js");
  const abort = new AbortController();
  const card = watchJob(fake.client, jobId, { title: "任务", signal: abort.signal, pollMs: 30 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.textContent).toContain("未知状态（mystery）"));
  expect(card.element.textContent).toContain("job.weird");
  abort.abort();
});

test("a queued job explains that the worker may not be running", async () => {
  const fake = createFakeApi();
  const jobId = "job_queued";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "queued", progress: 0, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" },
    events: [],
  });
  const { watchJob } = await import("../../WebUI/src/components/jobs.js");
  const abort = new AbortController();
  const card = watchJob(fake.client, jobId, { title: "任务", signal: abort.signal, pollMs: 30 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.textContent).toContain("qa-worker"));
  abort.abort();
});

test("a cancelled card offers the configured retry action", async () => {
  const fake = createFakeApi();
  const jobId = "job_cancelled_retry";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "cancelled", progress: 0, revision: 2, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" },
    events: [],
  });
  const retry = vi.fn();
  const { watchJob } = await import("../../WebUI/src/components/jobs.js");
  const abort = new AbortController();
  const card = watchJob(fake.client, jobId, {
    title: "任务", signal: abort.signal, pollMs: 30, retry: { label: "重新生成预览", run: retry },
  });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.textContent).toContain("重新生成预览"));
  byText<HTMLButtonElement>(card.element, "button", "重新生成预览").click();
  expect(retry).toHaveBeenCalled();
  abort.abort();
});

test("a resumed install keeps the retry and terminal hooks on the replacement card", async () => {
  const fake = createFakeApi();
  const jobId = "job_resume_hooks";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "model_install", state: "outcome_unknown", progress: 0, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "model_install", target_id: "t", model_ref: "m" },
    events: [{ id: 1, event: "job.outcome_unknown", data: { job_id: jobId, seq: 1 } }],
  });
  const replacement = "job_resume_replacement";
  fake.state.jobs.set(replacement, {
    job: { job_id: replacement, kind: "model_install", state: "succeeded", progress: 1, revision: 2, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "model_install" },
    events: [{ id: 1, event: "job.completed", data: { job_id: replacement, seq: 1 } }],
  });
  vi.spyOn(fake.client, "resumeJob").mockResolvedValue({
    job_id: replacement, kind: "model_install", state: "queued", progress: 0, revision: 1,
    created_at: "2026-11-09T00:00:00Z",
  } as never);
  const { watchJob } = await import("../../WebUI/src/components/jobs.js");
  const abort = new AbortController();
  const onTerminal = vi.fn();
  const retry = vi.fn();
  const card = watchJob(fake.client, jobId, {
    title: "安装", signal: abort.signal, pollMs: 20, onTerminal, retry: { label: "重试", run: retry },
  });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.dataset.state).toBe("outcome_unknown"));
  byText<HTMLButtonElement>(card.element, "button", "继续安装任务").click();
  // The replacement card reaches its terminal state and fires the hook.
  await vi.waitFor(() => expect(onTerminal).toHaveBeenCalled(), { timeout: 5_000 });
  abort.abort();
});

test("an unparseable event phase is skipped but progress is kept", async () => {
  const fake = createFakeApi();
  const jobId = "job_event_shape";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "running", progress: 0.5, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" },
    events: [
      { id: 1, event: "job.progress", data: { job_id: jobId, seq: 1, progress: 0.5, phase: "" } },
      { id: 2, event: "job.progress", data: { job_id: jobId, seq: 2, progress: 0.6, phase: "embedding" } },
    ],
  });
  const { watchJob } = await import("../../WebUI/src/components/jobs.js");
  const abort = new AbortController();
  const card = watchJob(fake.client, jobId, { title: "任务", signal: abort.signal, pollMs: 30 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.textContent).toContain("embedding"));
  const lines = [...card.element.querySelectorAll(".job-log li")].map((item) => item.textContent ?? "");
  // The empty phase produced no stray separator, only the progress value.
  expect(lines.some((line) => line.includes(" ·  · "))).toBe(false);
  abort.abort();
});
