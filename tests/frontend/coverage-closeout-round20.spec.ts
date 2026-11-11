/**
 * Coverage closeout (round 20): the "other operand" branches — the right-hand
 * side of `??` and `&&` where the left side was non-null in every earlier test.
 * Each case feeds a payload that omits exactly one optional field, which the
 * server may legitimately do.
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
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";
function mountAt(hash: string, client: FakeApi["client"]) {
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client, jobPollMs: 10 });
  return root;
}

test("issues: an issue without a status falls back to open", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async listIssuesPage() {
      return { items: [{ issue_id: "iss_bare", answer_id: "ans", question: "问题" }], next_cursor: null } as never;
    },
  };
  const root = mountAt("#/issues", client as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="iss_bare"]')).not.toBeNull());
  expect(root.querySelector('tr[data-issue-id="iss_bare"]')!.textContent).toContain("待处理");
});

test("issues: a catalog page without items still contributes nothing and pages on", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("目录缺项库");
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
  let pages = 0;
  vi.spyOn(fake.client, "getKnowledgeCatalog").mockImplementation(async () => {
    pages += 1;
    if (pages === 1) return { next_cursor: "next" } as never;
    return { items: [{ kb_id: kb.kb_id, name: "第二页库" }], next_cursor: null } as never;
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  await vi.waitFor(() => expect(workspace.querySelectorAll("select[name=supplement_kb] option").length).toBe(1));
  expect(pages).toBe(2);
});

test("issues: a base whose name cannot be read is shown by id", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("名字失败库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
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
    text: "", citations: [],
    requested_selection: null,
    resolved_scope: { targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
  } as never);
  vi.spyOn(fake.client, "getKB").mockRejectedValue(new Error("kb read failed"));
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // The id is used as the label when the name cannot be read.
  const option = workspace.querySelector<HTMLOptionElement>('select[name=supplement_kb] option');
  expect(option?.value).toBe(kb.kb_id);
  expect(option?.textContent).toBe(kb.kb_id);
});

test("issues: a profile list without items leaves the retest selector empty", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("配置缺项库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.answers.set("answer_1", { answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
  }];
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  vi.spyOn(fake.client, "listProfiles").mockResolvedValue({} as never);
  vi.spyOn(fake.client, "getAnswer").mockResolvedValue({
    answer_id: "answer_1", session_id: "session_1", question: "问", status: "refused",
    text: "", citations: [],
    requested_selection: null,
    resolved_scope: { targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
  } as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  const select = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  expect([...select.options]).toHaveLength(1);
  expect(select.options[0]?.value).toBe("");
});

test("issues: a retest whose answer arrives without a status is labelled unknown", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无状态复测库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", { answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    linked_version_id: version.version_id, linked_revision_id: "rev1",
  }];
  history.replaceState(null, "", "#/issues");
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client, jobPollMs: 10 });
  vi.spyOn(fake.client, "retestIssue").mockResolvedValue({
    answer: { answer_id: "retest_no_status", session_id: "s", question: "问", text: "复测文本" },
  } as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  [...workspace.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "复测原问题")?.click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("复测结果：未知"));
});

test("knowledge: parsing the form never reads a missing field as undefined", async () => {
  const fake = createFakeApi();
  const root = mountAt("#/knowledge", fake.client);
  const form = find<HTMLFormElement>(root, "form[aria-label=新建知识库]");
  // Only the required name is present; every other input stays empty.
  form.querySelector<HTMLInputElement>('input[name="name"]')!.value = "最简库";
  form.requestSubmit();
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/kbs")).toHaveLength(1));
  const body = fake.calls.find((call) => call.method === "POST" && call.path === "/v1/kbs")!.body as Record<string, unknown>;
  expect(body.description).toBe("");
  expect(body.domain_tags).toEqual([]);
  expect(body.routing_examples).toEqual([]);
});

test("knowledge: a first-page failure is shown in the list table", async () => {
  const fake = createFakeApi();
  const root = mountAt("#/knowledge", fake.client);
  await vi.waitFor(() => expect(root.querySelector("table")).not.toBeNull());
  // Clicking refresh performs a reset load (the failure branch).
  fake.failNext("GET", "/v1/kbs", 503, "PROVIDER_UNAVAILABLE", "reset list down");
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "刷新列表")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("reset list down"));
});

test("models: a profile role without an adapter is still listed for that role", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  fake.state.models = [{
    model_id: "m1", exact_tag: "tag", runtime_target_id: "t1",
    identity_status: "resolved", digest: "sha256:" + "a".repeat(64),
    // The role is served by a deterministic local adapter, not a runtime probe.
    locally_adapted_roles: ["reranker"],
  }] as never;
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.querySelector('option[value="m1"]')).not.toBeNull());
  const creator = find<HTMLFieldSetElement>(root, 'fieldset[aria-label="新建推理配置"]');
  const reranker = find<HTMLSelectElement>(creator, 'select[name="new_role_reranker"]');
  expect([...reranker.options].map((option) => option.value)).toContain("m1");
});

test("models: a capability document without runtimes renders zero configured kinds", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() { return {} as never; },
    async listRuntimes() { return [] as never; },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("服务端当前公开的能力"));
  expect(textOf(root)).toContain("已配置运行时类型0");
  expect(textOf(root)).toContain("未知");
});

test("models: runtimes that omit running/installed render unknown presence", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() { return { runtimes: [] } as never; },
    async listRuntimes() { return [{ target_id: "t_bare", kind: "ollama" }] as never; },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-target-id="t_bare"]')).not.toBeNull());
  const row = root.querySelector('tr[data-target-id="t_bare"]')!.textContent ?? "";
  expect(row).toContain("未知");
});
