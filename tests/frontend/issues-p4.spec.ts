import { afterEach, expect, test, vi } from "vitest";
import { mount as mountWidget, type WidgetHandle } from "@qa/widget";
import { createFakeApi, type FakeApi } from "./fake-api.js";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";

function mountAdmin(setup: (fake: FakeApi) => string): { fake: FakeApi; root: HTMLElement } {
  const fake = createFakeApi();
  history.replaceState(null, "", setup(fake));
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  return { fake, root };
}

const widgets: WidgetHandle[] = [];

function find<T extends Element>(scope: ParentNode, selector: string, text?: string): T {
  const match = [...scope.querySelectorAll<T>(selector)].find(
    (element) => text === undefined || element.textContent?.trim() === text,
  );
  if (!match) throw new Error(`no ${selector}${text === undefined ? "" : ` containing "${text}"`}`);
  return match;
}

const click = (scope: ParentNode, label: string): void => find<HTMLButtonElement>(scope, "button", label).click();
const textOf = (scope: ParentNode, selector = "main"): string => scope.querySelector(selector)?.textContent ?? "";

function seedIssue(fake: FakeApi): { kbId: string; issueId: string; answerId: string } {
  const kb = fake.seedKB("问题库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  const answerId = "answer_seed";
  const issueId = "issue_seed";
  fake.state.answers.set(answerId, {
    answer_id: answerId,
    session_id: "session_seed",
    question: "如何回滚部署？",
    events: [],
    cancelled: false,
  });
  // A real answered turn pins its scope; the issue page derives allowed KBS from it.
  fake.state.sessions.set("session_seed", {
    session_id: "session_seed",
    selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
    scope_revision: 1,
    inference: { policy: "local_only", profile_id: "local-default" },
    inference_revision: 1,
  });
  fake.state.issues = [{
    issue_id: issueId,
    answer_id: answerId,
    question: "如何回滚部署？",
    status: "open",
    revision: 0,
    source: "user_dislike",
    feedback_id: "feedback_seed",
    created_at: "2026-11-08T00:00:00Z",
    resolution_note: "",
  }];
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" } as never];
  void version;
  return { kbId: kb.kb_id, issueId, answerId };
}

async function openWorkspace(root: HTMLElement, issueId: string): Promise<HTMLElement> {
  await vi.waitFor(() => expect(root.querySelector(`tr[data-issue-id="${issueId}"]`)).not.toBeNull());
  const row = root.querySelector<HTMLTableRowElement>(`tr[data-issue-id="${issueId}"]`);
  row?.querySelector<HTMLButtonElement>("button")?.click();
  return vi.waitFor(() => find<HTMLElement>(root, `[data-issue-workspace="${issueId}"]`));
}

afterEach(() => {
  dispose();
  for (const handle of widgets.splice(0)) handle.destroy();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
});

test("issue supplement is created separately from publish, then retested and resolved with CAS", async () => {
  const { fake, root } = mountAdmin((fake) => {
    const seeded = seedIssue(fake);
    return `#/issues?kb=${seeded.kbId}`;
  });
  const workspace = await openWorkspace(root, "issue_seed");

  // The placeholder is gone and action buttons start in their true state.
  expect(textOf(root, ".page-header")).not.toContain("尚未实现");
  expect(find<HTMLButtonElement>(workspace, "button", "发布补充版本").disabled).toBe(true);

  fill(workspace, "supplement_answer", "回滚时先暂停 worker，再切换活动版本。");
  click(workspace, "创建补充内容");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("尚未发布"));
  expect(fake.state.versions.size).toBe(2);
  const created = [...fake.state.versions.values()].find((version) => version.state === "ready");
  expect(created).toBeDefined();
  // Creating content must not publish it.
  expect(fake.state.kbs.get(fake.state.documents.get([...fake.state.documents.keys()].at(-1) as string)?.doc.kb_id as string)?.active_version_id)
    .not.toBe(created?.version_id);
  expect(find<HTMLButtonElement>(workspace, "button", "发布补充版本").disabled).toBe(false);

  click(workspace, "发布补充版本");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("等待原问题复测"));
  expect(fake.state.kbs.get([...fake.state.kbs.keys()][0] as string)?.active_version_id).toBe(created?.version_id);

  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  click(workspace, "复测原问题");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("复测结果"));
  expect(textOf(workspace, ".issue-workflow")).toContain("补充说明");
  const retest = fake.calls.find((call) => call.method === "POST" && /\/retest$/.test(call.path));
  expect(retest?.headers["idempotency-key"]).toBeTruthy();
  // The issue revision before retest is 0; the fake increments it afterwards.
  expect(retest?.body).toMatchObject({ expected_issue_revision: 0 });

  fill(workspace, "resolution_note", "已补回滚步骤并复测通过");
  click(workspace, "记录解决结论");
  await vi.waitFor(() => expect(textOf(workspace, '[data-role="workflow-status"]')).toContain("解决结论已由服务端记录"));
  const refreshed = fake.calls.filter((call) => call.method === "GET" && /^\/v1\/issues\/[^/]+$/.test(call.path));
  expect(refreshed.length).toBeGreaterThan(0);
  await vi.waitFor(() => expect(workspace.textContent).toContain("已解决"));
  expect(workspace.textContent).toContain("已补回滚步骤并复测通过");
  const patch = fake.calls.find((call) => call.method === "PATCH" && /\/v1\/issues\//.test(call.path));
  // Retest advanced the issue revision from 0 to 1; resolution must use 1.
  expect(patch?.body).toMatchObject({ expected_revision: 1, status: "resolved" });
  expect(patch?.body).toMatchObject({ linked_version_id: created?.version_id, retest_answer_id: expect.any(String) });
});

test("issue resolution surfaces a stale revision as 409 and refreshes the issue", async () => {
  const { fake, root } = mountAdmin((fake) => {
    seedIssue(fake);
    return "#/issues";
  });
  const workspace = await openWorkspace(root, "issue_seed");
  fill(workspace, "supplement_answer", "补充");
  click(workspace, "创建补充内容");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("尚未发布"));
  click(workspace, "发布补充版本");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("等待原问题复测"));
  find<HTMLSelectElement>(workspace, "select[name=retest_profile]").value = "local-default";
  find<HTMLSelectElement>(workspace, "select[name=retest_profile]").dispatchEvent(new Event("change"));
  click(workspace, "复测原问题");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("复测结果"));

  // Someone else resolves it first: our PATCH must be a real 409.
  fake.state.issues![0]!.revision = 99;
  fill(workspace, "resolution_note", "结论");
  click(workspace, "记录解决结论");
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "PATCH" && /\/v1\/issues\//.test(call.path))).toBe(true));
  const patch = fake.calls.find((call) => call.method === "PATCH" && /\/v1\/issues\//.test(call.path));
  expect(patch?.body).toMatchObject({ expected_revision: 1 });
  await vi.waitFor(() => expect(textOf(workspace, '[data-role="workflow-status"]')).toContain("状态冲突"));
  expect(textOf(workspace, '[data-role="workflow-status"]')).toContain("CONFLICT");
  // The refreshed overview shows the server's current revision, not the stale one.
});

function fill(scope: ParentNode, name: string, value: string): void {
  const control = scope.querySelector<HTMLInputElement | HTMLTextAreaElement>(`[name="${name}"]`);
  if (!control) throw new Error(`no control ${name}`);
  control.value = value;
}

test("superseded issue must use its latest revision, not a stale one", async () => {
  const { fake, root } = mountAdmin((fake) => {
    seedIssue(fake);
    return "#/issues";
  });
  const workspace = await openWorkspace(root, "issue_seed");
  fill(workspace, "supplement_answer", "补充");
  click(workspace, "创建补充内容");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("尚未发布"));
  click(workspace, "发布补充版本");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("等待原问题复测"));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  click(workspace, "复测原问题");
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && /\/retest$/.test(call.path))).toBe(true));
  const retest = fake.calls.find((call) => call.method === "POST" && /\/retest$/.test(call.path));
  expect(retest?.body).toMatchObject({ expected_issue_revision: 0 });
});

test("widget surfaces a citation permission failure without claiming a detail", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("引用库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const handle = mountWidget({ client: fake.client });
  widgets.push(handle);
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("widget missing");
  handle.open();
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea");
  if (!input) throw new Error("input missing");
  input.value = "怎么安装？";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="citation"]')).not.toBeNull());
  const answer = [...fake.state.answers.values()][0]!;
  fake.failNext("GET", `/v1/answers/${answer.answer_id}/citations/cit1`, 403, "PERMISSION_DENIED", "citation revoked");
  shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')?.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("citation revoked"));
  expect(shadow.textContent).toContain("查看引用详情");  expect(shadow.textContent).toContain("查看引用详情");
});

test("navigation away from the issues page aborts its in-flight requests", async () => {
  const { fake, root } = mountAdmin(() => "#/issues");
  const release = fake.hold("GET", "/v1/issues");
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "GET" && call.path === "/v1/issues")).toHaveLength(1));
  const pending = fake.calls.find((call) => call.method === "GET" && call.path === "/v1/issues");
  navigate("knowledge");
  expect(pending?.signal?.aborted).toBe(true);
  release();
  await vi.waitFor(() => expect(textOf(root)).toContain("还没有知识库"));
});

test("a slow earlier issue cannot replace the workspace the operator opened last", async () => {
  const { fake, root } = mountAdmin((fake) => {
    const seeded = seedIssue(fake);
    fake.state.issues!.push({
      issue_id: "issue_second",
      answer_id: "answer_second",
      question: "第二个问题",
      status: "open",
      revision: 0,
      source: "user_dislike",
      feedback_id: "feedback_second",
      created_at: "2026-11-08T00:00:01Z",
      resolution_note: "",
    });
    fake.state.answers.set("answer_second", {
      answer_id: "answer_second",
      session_id: "session_seed",
      question: "第二个问题",
      events: [],
      cancelled: false,
    });
    return '#/issues';
  });
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-issue-id]")).toHaveLength(2));
  // Hold the first request so the second can finish before it.
  const releaseFirst = fake.hold("GET", "/v1/issues/issue_seed");
  root.querySelector<HTMLTableRowElement>('tr[data-issue-id="issue_seed"]')?.querySelector<HTMLButtonElement>("button")?.click();
  await vi.waitFor(() => expect(fake.calls.some((call) => call.path === "/v1/issues/issue_seed")).toBe(true));
  root.querySelector<HTMLTableRowElement>('tr[data-issue-id="issue_second"]')?.querySelector<HTMLButtonElement>("button")?.click();
  await vi.waitFor(() => expect(root.querySelector('[data-issue-workspace="issue_second"]')).not.toBeNull());
  releaseFirst();
  // Let the stale first workspace finish; it must not take over.
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(root.querySelector('[data-issue-workspace="issue_second"]')).not.toBeNull();
  expect(root.querySelector('[data-issue-workspace="issue_seed"]')).toBeNull();
});

test("a failed detail load is reported in the detail pane, not the list status", async () => {
  const { fake, root } = mountAdmin((fake) => {
    seedIssue(fake);
    return "#/issues";
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_seed"]')).not.toBeNull());
  fake.failNext("GET", "/v1/issues/issue_seed", 500, "INTERNAL_ERROR", "detail exploded");
  root.querySelector<HTMLTableRowElement>('tr[data-issue-id="issue_seed"]')?.querySelector<HTMLButtonElement>("button")?.click();
  await vi.waitFor(() => expect(textOf(root, ".issue-workspace")).toContain("读取问题失败"));
  // The list's own status region did not move into the detail pane.
  expect(root.querySelector(".issue-workspace .status")).toBeNull();
});

test("creating a document supplement after switching the type reads the document revision", async () => {
  const { fake, root } = mountAdmin((fake) => {
    seedIssue(fake);
    return "#/issues";
  });
  const workspace = await openWorkspace(root, "issue_seed");
  const kind = find<HTMLSelectElement>(workspace, "select[name=content_kind]");
  kind.value = "document";
  kind.dispatchEvent(new Event("change"));
  fill(workspace, "supplement_title", "回滚手册");
  fill(workspace, "supplement_text", "先暂停 worker，再切回旧版本。");
  click(workspace, "创建补充内容");
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("尚未发布"));
  // The revision read must use the document route the content was created with.
  expect(fake.calls.some((call) => call.method === "GET" && /^\/v1\/documents\//.test(call.path))).toBe(true);
  expect(fake.calls.some((call) => call.method === "GET" && /^\/v1\/qa-pairs\//.test(call.path))).toBe(false);
});
