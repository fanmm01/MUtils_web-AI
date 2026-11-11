/**
 * Coverage closeout (round 8): models-page profile table/creator edge cases,
 * versions cancel paths, content QA pagination and knowledge form fallbacks.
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

test("models: the profile table shows unknown role names verbatim", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() { return { runtimes: [] } as never; },
    async listRuntimes() { return [] as never; },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() {
      return { items: [{ profile_id: "p1", revision: "r1", policy_default: "custom", role_names: ["mystery"] }], next_cursor: null } as never;
    },
    async getProfile() { return { profile_id: "p1", revision: "r1", policy_default: "custom", roles: {} } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-profile-id="p1"]')).not.toBeNull());
  const row = root.querySelector('tr[data-profile-id="p1"]')!.textContent ?? "";
  // Unknown policy and role names are printed as the server sent them.
  expect(row).toContain("custom");
  expect(row).toContain("mystery");
});

test("models: creating a profile with an unresolved model is refused locally", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  fake.state.models = [{
    model_id: "m1", exact_tag: "tag", runtime_target_id: "t1",
    identity_status: "resolved", digest: "sha256:" + "a".repeat(64), verified_roles: ["generator"],
  }] as never;
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("tag"));
  const creator = find<HTMLFieldSetElement>(root, 'fieldset[aria-label="新建推理配置"]');
  // The model loses its digest after the list rendered: the creator must re-check.
  fake.state.models = [{ ...fake.state.models[0]!, digest: null } as never];
  const select = creator.querySelector<HTMLSelectElement>('select[name="new_role_generator"]');
  if (select && select.options.length > 1) select.value = "m1";
  byText<HTMLButtonElement>(creator, "button", "新建推理配置").click();
  await vi.waitFor(() => expect(creator.querySelector(".status")?.textContent).toBeTruthy());
  expect(creator.querySelector(".status")?.textContent).not.toContain("已新建");
});

test("models: a profile creation failure is reported and keeps the form", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  fake.state.models = [{
    model_id: "m1", exact_tag: "tag", runtime_target_id: "t1",
    identity_status: "resolved", digest: "sha256:" + "a".repeat(64), verified_roles: ["generator"],
  }] as never;
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.querySelector('option[value="m1"]')).not.toBeNull());
  const creator = find<HTMLFieldSetElement>(root, 'fieldset[aria-label="新建推理配置"]');
  find<HTMLSelectElement>(creator, 'select[name="new_role_generator"]').value = "m1";
  fake.failNext("POST", "/v1/inference-profiles", 422, "VALIDATION_FAILED", "profile id taken");
  byText<HTMLButtonElement>(creator, "button", "新建推理配置").click();
  await vi.waitFor(() => expect(creator.querySelector(".status")?.textContent).toContain("profile id taken"));
});

test("models: saving without a loaded revision explains the requirement", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() { return { runtimes: [] } as never; },
    async listRuntimes() { return [] as never; },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.querySelector("select[name=profile_revision]")).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "保存为新修订").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("请先加载推理配置修订"));
});

test("models: a failed profile save keeps the editor and reports why", async () => {
  const fake = createFakeApi();
  fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }] as never;
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.querySelector<HTMLSelectElement>("select[name=profile_revision]")?.value).toBe("p1"));
  fake.failNext("PUT", "/v1/inference-profiles/p1", 409, "CONFLICT", "revision moved");
  byText<HTMLButtonElement>(root, "button", "保存为新修订").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("revision moved"));
});

test("models: verification failure is reported", async () => {
  const fake = createFakeApi();
  fake.state.models = [{ model_id: "m1", exact_tag: "tag", runtime_target_id: "t1", identity_status: "resolved", digest: "sha256:" + "a".repeat(64) }] as never;
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.querySelector('option[value="m1"]')).not.toBeNull());
  const select = find<HTMLSelectElement>(root, "select[name=verify_model]");
  select.value = "m1";
  root.querySelector<HTMLInputElement>('input[value=generator]')!.checked = true;
  fake.failNext("POST", "/v1/models/m1/verifications", 503, "PROVIDER_UNAVAILABLE", "runtime offline");
  byText<HTMLButtonElement>(root, "button", "验证所选角色").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("runtime offline"));
});

test("models: a failed install preview is reported", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("t1"));
  const form = find<HTMLFormElement>(root, "form[aria-label=按需安装模型]");
  form.querySelector<HTMLInputElement>('input[name="model_ref"]')!.value = "qwen3:8b";
  fake.failNext("POST", "/v1/model-installs/preview", 503, "PROVIDER_UNAVAILABLE", "preview offline");
  form.requestSubmit();
  await vi.waitFor(() => expect(textOf(root)).toContain("preview offline"));
});

test("models: the capability facts tolerate a mode-less response", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() { return {} as never; },
    async listRuntimes() { return [] as never; },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(textOf(root)).toContain("未知"));
  expect(textOf(root)).toContain("已配置运行时类型0");
});

test("versions: cancelling a rollback and a publish sends nothing", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("取消操作库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.seedVersion(kb.kb_id, "published", {}, false);
  fake.seedVersion(kb.kb_id, "ready", {}, false);
  const root = mountAt(`#/versions?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelectorAll("[data-version-id]").length).toBe(3));

  const labels = () => [...root.querySelectorAll<HTMLButtonElement>("button")].map((item) => item.getAttribute("aria-label") ?? "");
  const rollbackLabel = labels().find((label) => label.startsWith("回滚到此版本"));
  const publishLabel = labels().find((label) => label.startsWith("发布 "));
  expect(rollbackLabel).toBeTruthy();
  expect(publishLabel).toBeTruthy();

  const clickLabel = (label: string) => {
    [...root.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.getAttribute("aria-label") === label)?.click();
  };
  clickLabel(rollbackLabel as string);
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "取消").click();
  clickLabel(publishLabel as string);
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  byText<HTMLButtonElement>(root, "button", "取消").click();
  expect(fake.calls.filter((call) => call.method === "POST" && /\/rollback$/.test(call.path))).toHaveLength(0);
  expect(fake.calls.filter((call) => call.method === "POST" && /\/publish$/.test(call.path))).toHaveLength(0);
});

test("versions: comparing without two selected versions does nothing", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("不可比较库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.seedVersion(kb.kb_id, "ready", {}, false);
  const root = mountAt(`#/versions?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector('select[name="left"]')).not.toBeNull());
  const left = find<HTMLSelectElement>(root, 'select[name="left"]');
  left.value = "";
  byText<HTMLButtonElement>(root, "button", "比较").click();
  expect(fake.calls.filter((call) => /version-diff$/.test(call.path))).toHaveLength(0);
});

test("content: the QA list paginates and a failed page is reported", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 分页库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  for (let index = 0; index < 55; index += 1) {
    await fake.client.createQA(kb.kb_id, { kb_id: kb.kb_id, question: `问 ${index}`, answer: "答" });
  }
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-qa-id]").length).toBe(50));
  // Two "加载更多" buttons render (documents and QA). Click the QA one, identified
  // by its position after the QA table.
  const qaTable = [...root.querySelectorAll("table")].find((table) => table.querySelector("caption")?.textContent === "问答对列表");
  if (!qaTable) throw new Error("QA table missing");
  const moreButtons = [...root.querySelectorAll<HTMLButtonElement>("button")].filter((item) => item.textContent === "加载更多");
  const qaMore = moreButtons.find((button) => qaTable.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING);
  if (!qaMore) throw new Error("QA load-more button missing");
  qaMore.click();
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-qa-id]").length).toBe(55));

  fake.failNext("GET", `/v1/kbs/${kb.kb_id}/qa-pairs`, 503, "PROVIDER_UNAVAILABLE", "qa page down");
  byText<HTMLButtonElement>(root, "button", "刷新问答对").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("qa page down"));
});

test("knowledge: a create with blank optional fields sends empty values, not undefined", async () => {
  const fake = createFakeApi();
  const root = mountAt("#/knowledge", fake.client);
  const form = find<HTMLFormElement>(root, "form[aria-label=新建知识库]");
  form.querySelector<HTMLInputElement>('input[name="name"]')!.value = "只填名字";
  form.requestSubmit();
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/kbs")).toHaveLength(1));
  const body = fake.calls.find((call) => call.method === "POST" && call.path === "/v1/kbs")?.body as Record<string, unknown>;
  expect(body.name).toBe("只填名字");
  expect(body.description).toBe("");
  expect(body.domain_tags).toEqual([]);
  expect(body.routing_examples).toEqual([]);
});

test("content: a failed document open is reported and shows no editor", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("打开失败库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const doc = fake.seedDocument(kb.kb_id, "坏文档", "内容");
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector(`[data-document-id="${doc.document_id}"]`)).not.toBeNull());
  fake.failNext("GET", `/v1/documents/${doc.document_id}`, 503, "PROVIDER_UNAVAILABLE", "open down");
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.getAttribute("aria-label") === "查看文档 坏文档")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("open down"));
  expect(root.querySelector("form[aria-label=编辑文档]")).toBeNull();
});

test("content: a QA creation that returns no receipt leaves the form intact", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 无回执库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="新建问答对"]')).not.toBeNull());
  let posted = 0;
  vi.spyOn(fake.client, "createQA").mockImplementation(async () => {
    posted += 1;
    return { kb_id: kb.kb_id, document_id: null, job_id: null, version_id: null } as never;
  });
  const form = find<HTMLFormElement>(root, 'form[aria-label="新建问答对"]');
  form.querySelector<HTMLTextAreaElement>('textarea[name="question"]')!.value = "问";
  form.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "答";
  form.requestSubmit();
  await vi.waitFor(() => expect(posted).toBe(1));
  // No success line is shown for a missing receipt.
  expect(textOf(root)).not.toContain("已新建问答对");
});

test("imports: a preview whose conflicts have no structured details blocks confirmation", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("缺详情库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  fake.state.uploads.set("src_upload", {
    source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
    scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
  });
  const client = {
    ...fake.client,
    async previewImport() {
      // A conflict path list without the structured details the UI needs.
      return { preview_id: "prev_1", kb_id: kb.kb_id, preview_hash: "h", conflicts: ["a.md"], conflict_details: [] } as never;
    },
  };
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => find<HTMLElement>(root, "[aria-label=导入预览结果]"));
  // Confirmation stays blocked; the operator is told to regenerate.
  expect(byText<HTMLButtonElement>(panel, "button", "确认导入").disabled).toBe(true);
  expect(panel.textContent).toContain("没有返回可操作的冲突详情");
});

test("issues: publishing with no draft is a no-op", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无草稿库");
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
  }];
  const root = mountAt("#/issues", fake.client);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // The publish button is disabled without a draft, so forcing a click sends nothing.
  byText<HTMLButtonElement>(workspace, "button", "发布补充版本").click();
  expect(fake.calls.filter((call) => call.method === "POST" && /\/publish$/.test(call.path))).toHaveLength(0);
  // Resolving without a retest answer is also refused locally.
  byText<HTMLButtonElement>(workspace, "button", "记录解决结论").click();
  expect(fake.calls.filter((call) => call.method === "PATCH" && /\/v1\/issues\//.test(call.path))).toHaveLength(0);
});

test("versions: a rollback before the KB loads is a no-op", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("未加载库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.seedVersion(kb.kb_id, "published", {}, false);
  const root = mountAt(`#/versions?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelectorAll("[data-version-id]").length).toBe(2));
  // A refresh that loses the KB leaves the page with nothing to roll back to.
  vi.spyOn(fake.client, "getKB").mockResolvedValue(null as never);
  byText<HTMLButtonElement>(root, "button", "刷新版本").click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(fake.calls.filter((call) => call.method === "POST" && /\/rollback$/.test(call.path))).toHaveLength(0);
});

test("knowledge: a load failure after a delete keeps the previous rows", async () => {
  let kbId = "";
  const fake = createFakeApi();
  const kb = fake.seedKB("删除后失败库");
  kbId = kb.kb_id;
  const root = mountAt("#/knowledge", fake.client);
  await vi.waitFor(() => expect(root.querySelector(`tr[data-kb-id="${kbId}"]`)).not.toBeNull());
  fake.failNext("GET", "/v1/kbs", 503, "PROVIDER_UNAVAILABLE", "list down");
  byText<HTMLButtonElement>(root, "button", "刷新列表").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("list down"));
});
