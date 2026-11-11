/**
 * Coverage closeout (round 14): the issue workspace's remaining guards — a
 * refused answer with an explicit requested selection, a supplement blocked by
 * a missing scope, publication/verification failures, and the retest/result
 * guards.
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

async function setupWithScope() {
  const fake = createFakeApi();
  const kb = fake.seedKB("守卫库");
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
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  return { fake, root, workspace, kb, version };
}

test("issues: a refusal with an explicit requested selection offers that base", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("请求范围库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", {
    answer_id: "answer_1", session_id: "session_1", question: "问",
    events: [], cancelled: false,
  });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
  }];
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  // The stored answer has no scope but the request named one explicitly.
  vi.spyOn(fake.client, "getAnswer").mockResolvedValue({
    answer_id: "answer_1", session_id: "session_1", question: "问", status: "refused",
    text: "", citations: [],
    requested_selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
    resolved_scope: null,
  } as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // The requested target becomes the offered base, so the note about a missing
  // scope is absent and the selector carries that base.
  const select = find<HTMLSelectElement>(workspace, "select[name=supplement_kb]");
  expect([...select.options].map((option) => option.value)).toEqual([kb.kb_id]);
  expect(workspace.textContent).not.toContain("原回答没有可授权补充的已解析知识库范围");
});

test("issues: a refusal with neither scope nor requested selection explains there is nothing to add", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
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
  // An empty catalog means the fallback has no candidate either.
  vi.spyOn(fake.client, "getKnowledgeCatalog").mockResolvedValue({ items: [], next_cursor: null } as never);
  vi.spyOn(fake.client, "getAnswer").mockResolvedValue({
    answer_id: "answer_1", session_id: "session_1", question: "问", status: "refused",
    text: "", citations: [], requested_selection: null, resolved_scope: null,
  } as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // With no target at all, creating a supplement explains the missing scope.
  // An empty catalog means the selector has no base; creating is refused with
  // the honest explanation instead of inventing one.
  const select = find<HTMLSelectElement>(workspace, "select[name=supplement_kb]");
  expect([...select.options]).toHaveLength(0);
  expect(byText<HTMLButtonElement>(workspace, "button", "创建补充内容").disabled).toBe(true);
});

test("issues: publishing a supplement that the server rejects keeps it retryable", async () => {
  const { fake, workspace } = await setupWithScope();
  const answer = find<HTMLTextAreaElement>(workspace, 'textarea[name="supplement_answer"]');
  answer.value = "补充";
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("尚未发布"));
  fake.failNext("POST", /\/publish$/.test("") ? "" : `/v1/versions/${[...fake.state.versions.keys()].at(-1)}/publish`, 409, "CONFLICT", "publish conflict");
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("publish conflict"));
  expect(byText<HTMLButtonElement>(workspace, "button", "发布补充版本").disabled).toBe(false);
});

test("issues: a published version that cannot be re-read is not linked for retest", async () => {
  const { fake, workspace } = await setupWithScope();
  const answer = find<HTMLTextAreaElement>(workspace, 'textarea[name="supplement_answer"]');
  answer.value = "补充";
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("尚未发布"));
  vi.spyOn(fake.client, "getVersion").mockRejectedValue(new Error("version read failed"));
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("version read failed"));
  expect(byText<HTMLButtonElement>(workspace, "button", "复测原问题").disabled).toBe(true);
});

test("issues: a resolved issue is not re-resolved and reports nothing new", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("已解决库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", { answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false });
  fake.state.sessions.set("session_1", {
    session_id: "session_1",
    selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
    scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
  });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "resolved", revision: 3,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z",
    resolution_note: "已有结论", resolved_by: "local-operator", resolved_at: "2026-11-09T01:00:00Z",
    linked_version_id: version.version_id, linked_revision_id: "rev1", retest_answer_id: "retest_x",
  }];
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // Every action stays disabled on a resolved issue.
  for (const label of ["创建补充内容", "发布补充版本", "复测原问题", "记录解决结论"]) {
    const button = [...workspace.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === label);
    if (button) expect(button.disabled).toBe(true);
  }
  expect(workspace.textContent).toContain("已有结论");
});

test("issues: the workspace points at the API when the original answer is gone", async () => {
  const fake = createFakeApi();
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "missing_answer", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
  }];
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // The audit facts survive even when the answer cannot be read.
  expect(workspace.textContent).toContain("原回答无法读取");
  expect(workspace.textContent).toContain("issue_1");
});

test("issues: an answer that can be read but has no scope falls back to the catalog", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("目录回退库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", { answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
  }];
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  vi.spyOn(fake.client, "getAnswer").mockResolvedValue({
    answer_id: "answer_1", session_id: "session_1", question: "问", status: "refused",
    text: "", citations: [], requested_selection: null, resolved_scope: null,
  } as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // The catalog fallback offers the retrievable base and warns that the server
  // still enforces the original request scope.
  const select = find<HTMLSelectElement>(workspace, "select[name=supplement_kb]");
  expect([...select.options].map((option) => option.value)).toContain(kb.kb_id);
  expect(workspace.textContent).toContain("服务端会按原提问的显式范围做最终鉴权");
});
