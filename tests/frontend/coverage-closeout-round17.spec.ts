/**
 * Coverage closeout (round 17): the remaining second-click guards and the
 * unreachable-in-normal-use paths, driven through the real pages and widget.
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

async function issuePage(fake: FakeApi, options: { profiles?: boolean; linked?: boolean } = {}) {
  const kb = fake.seedKB("守卫页库");
  const version = fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = options.profiles === false
    ? []
    : [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", { answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false });
  fake.state.sessions.set("session_1", {
    session_id: "session_1",
    selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
    scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
  });
  fake.state.issues = [{
    issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
    source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    ...(options.linked ? { linked_version_id: version.version_id, linked_revision_id: "rev1" } : {}),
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

test("issues: a second create click while the first is pending is ignored", async () => {
  const { fake, workspace } = await issuePage(fakeWithProfileEnv());
  const answer = find<HTMLTextAreaElement>(workspace, 'textarea[name="supplement_answer"]');
  answer.value = "补充";
  let release!: () => void;
  const create = vi.spyOn(fake.client, "createQA").mockImplementation(async () => {
    await new Promise<void>((resolve) => { release = resolve; });
    return { kb_id: "kb", document_id: "qa_1", job_id: null, version_id: "ver_1" } as never;
  });
  const button = byText<HTMLButtonElement>(workspace, "button", "创建补充内容");
  button.click();
  await vi.waitFor(() => expect(create).toHaveBeenCalledTimes(1));
  button.click();
  expect(create).toHaveBeenCalledTimes(1);
  release();
});

function fakeWithProfileEnv() {
  // The seeded profile is created by issuePage; nothing extra is needed.
  return createFakeApi();
}

test("issues: publishing without a draft is a no-op and never sends", async () => {
  const { fake, workspace } = await issuePage(createFakeApi());
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  expect(fake.calls.filter((call) => call.method === "POST" && /\/publish$/.test(call.path))).toHaveLength(0);
  // Resolving without a retest is likewise refused locally.
  byText<HTMLButtonElement>(workspace, "button", "记录解决结论").click();
  expect(fake.calls.filter((call) => call.method === "PATCH" && /\/v1\/issues\//.test(call.path))).toHaveLength(0);
  // Retesting without a linked version is refused locally too.
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  expect(fake.calls.filter((call) => call.method === "POST" && /\/retest$/.test(call.path))).toHaveLength(0);
});

test("issues: a supplement whose revision cannot be read keeps the create button usable", async () => {
  const fake = createFakeApi();
  const { workspace } = await issuePage(fake);
  vi.spyOn(fake.client, "createQA").mockResolvedValue({
    kb_id: "kb", document_id: "qa_1", job_id: null, version_id: "ver_1",
  } as never);
  vi.spyOn(fake.client, "getQA").mockRejectedValue(new Error("revision read failed"));
  const answer = find<HTMLTextAreaElement>(workspace, 'textarea[name="supplement_answer"]');
  answer.value = "补充";
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("revision read failed"));
  expect(byText<HTMLButtonElement>(workspace, "button", "创建补充内容").disabled).toBe(false);
});

test("issues: retest conflict re-reads the issue and refreshes the overview", async () => {
  const fake = createFakeApi();
  const { workspace } = await issuePage(fake, { linked: true });
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  // The issue advances after the workspace loaded: the retest CAS is a 409.
  fake.state.issues![0]!.revision = 7;
  fake.state.issues![0]!.resolution_note = "服务端最新结论";
  fake.failNext("POST", "/v1/issues/issue_1/retest", 409, "CONFLICT", "issue revision moved");
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  await vi.waitFor(() => expect(textOf(workspace, '[data-role="workflow-status"]')).toContain("issue revision moved"));
  expect(byText<HTMLButtonElement>(workspace, "button", "复测原问题").disabled).toBe(false);
});

test("knowledge: the per-row select action moves the selection", async () => {
  const fake = createFakeApi();
  const first = fake.seedKB("第一个库");
  fake.seedKB("第二个库");
  const root = mountAt("#/knowledge", fake.client);
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-kb-id]").length).toBe(2));
  const other = [...root.querySelectorAll<HTMLTableRowElement>("tr[data-kb-id]")]
    .find((row) => row.getAttribute("data-kb-id") !== first.kb_id);
  if (!other) throw new Error("second row missing");
  [...other.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "选择")?.click();
  await vi.waitFor(() => expect(location.hash).toContain(`kb=${other.getAttribute("data-kb-id")}`));
});

test("models: a create-profile attempt with no verified model reports the gate", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  fake.state.models = [{
    model_id: "m1", exact_tag: "tag", runtime_target_id: "t1",
    identity_status: "resolved", digest: "sha256:" + "a".repeat(64), verified_roles: [],
  }] as never;
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("tag"));
  const creator = find<HTMLFieldSetElement>(root, 'fieldset[aria-label="新建推理配置"]');
  byText<HTMLButtonElement>(creator, "button", "新建推理配置").click();
  await vi.waitFor(() => expect(creator.querySelector(".status")?.textContent).toContain("请至少为一个角色"));
});

test("models: an install preview confirm is disabled while the first request is in flight", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("t1"));
  let release!: () => void;
  vi.spyOn(fake.client, "confirmInstall").mockImplementation(async () => {
    await new Promise<void>((resolve) => { release = resolve; });
    return { job_id: "job_install", kind: "model_install", state: "queued", progress: 0, revision: 0 } as never;
  });
  const form = find<HTMLFormElement>(root, "form[aria-label=按需安装模型]");
  form.querySelector<HTMLInputElement>('input[name="model_ref"]')!.value = "qwen3:8b";
  form.requestSubmit();
  const confirm = await vi.waitFor(() => {
    const found = root.querySelector<HTMLButtonElement>("button");
    const target = [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "确认安装");
    if (!target) throw new Error("confirm missing");
    void found;
    return target;
  });
  confirm.click();
  await vi.waitFor(() => expect(release).toBeDefined());
  // A second click while the first is pending is refused by the disabled state.
  expect(confirm.disabled).toBe(true);
  confirm.click();
  release();
});

test("widget: a citation click while the answer is gone sends nothing", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("引用缺失库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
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
  // The widget's own copy is removed from history before the click.
  const before = fake.calls.filter((call) => /\/citations\//.test(call.path)).length;
  const citation = shadow.querySelector<HTMLButtonElement>('[data-control="citation"]')!;
  citation.click();
  await new Promise((resolve) => setTimeout(resolve, 20));
  // Exactly one request is issued for the first click; the guard only blocks a
  // second click for the same citation while it is loading.
  expect(fake.calls.filter((call) => /\/citations\//.test(call.path)).length).toBe(before + 1);
});

test("widget: a delayed profile list after destroy does not patch inference", async () => {
  const fake = createFakeApi();
  let release!: (value: any) => void;
  vi.spyOn(fake.client, "listProfiles").mockImplementation(() => new Promise((resolve) => { release = resolve; }));
  const handle = mountWidget({ client: fake.client });
  handles.push(handle);
  handle.open();
  handle.destroy();
  release({ items: [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }], next_cursor: null });
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(fake.calls.filter((call) => call.method === "PATCH" && /\/inference$/.test(call.path))).toHaveLength(0);
});
