/**
 * Remaining page branches: imports source switching and upload failures, issue
 * supplement/publish/retest refusals, and the models page's exported refresh
 * helpers and profile-editor guards.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi, type Call, type FakeApi } from "./fake-api.js";
import { loadCapabilities, loadModels, loadProfiles, loadRuntimes } from "../../WebUI/src/pages/models.js";
import { createStatusArea } from "../../WebUI/src/components/ui.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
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
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? '';
const callsTo = (fake: FakeApi, method: string, path: string | RegExp): Call[] =>
  fake.calls.filter((call) => call.method === method && (typeof path === "string" ? call.path === path : path.test(call.path)));

function seedUploadSource(fake: FakeApi, kbId: string): void {
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kbId, kind: "upload", display_name: "资料目录", revision: "r1",
  });
}

test("switching the active upload source keeps the page on the chosen one", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/imports", (fake) => {
    kbId = fake.seedKB("多来源库").kb_id;
    seedUploadSource(fake, kbId);
    fake.state.sources.set("src_second", {
      source_id: "src_second", kb_id: kbId, kind: "upload", display_name: "第二个来源", revision: "r1",
    });
  });
  navigate("imports", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("第二个来源"));
  // The first source (by id) starts active; switching to the other one renders
  // its panel and leaves exactly one row marked active.
  const activeRow = (): string | null =>
    [...root.querySelectorAll('tr[data-source-id] .badge')]
      .map((badge) => badge.closest("tr")?.getAttribute("data-source-id") ?? null)[0] ?? null;
  await vi.waitFor(() => expect(activeRow()).not.toBeNull());
  const before = activeRow();
  const other = before === "src_second" ? "src_upload" : "src_second";
  find<HTMLTableRowElement>(root, `tr[data-source-id="${other}"] button`).click();
  await vi.waitFor(() => expect(activeRow()).toBe(other));
  expect(root.querySelectorAll('tr[data-source-id] .badge')).toHaveLength(1);
  // The rendered panel belongs to the newly selected source.
  await vi.waitFor(() => expect(root.textContent).toContain(
    other === "src_upload" ? "上传本机目录 · 资料目录" : "上传本机目录 · 第二个来源",
  ));
});

test("a source list failure is reported in the table", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/imports", (fake) => {
    kbId = fake.seedKB("来源失败库").kb_id;
    seedUploadSource(fake, kbId);
  });
  fake.failNext("GET", `/v1/kbs/${kbId}/sources`, 503, "PROVIDER_UNAVAILABLE", "sources down");
  navigate("imports", kbId);
  await vi.waitFor(() => expect(textOf(root)).toContain("sources down"));
});

test("uploading without a selection explains why nothing happens", async () => {
  let kbId = "";
  const { root } = mountAdmin("#/imports", (fake) => {
    kbId = fake.seedKB("空上传库").kb_id;
    seedUploadSource(fake, kbId);
  });
  navigate("imports", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("上传本机目录 · 资料目录"));
  const upload = byText<HTMLButtonElement>(root, "button", "上传所选文件");
  expect(upload.disabled).toBe(true);
});

test("uploading in a context without Web Crypto refuses with an explanation", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/imports", (fake) => {
    kbId = fake.seedKB("无加密库").kb_id;
    seedUploadSource(fake, kbId);
  });
  navigate("imports", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("上传本机目录 · 资料目录"));
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const file = new File(["内容"], "a.md", { type: "text/plain" });
  Object.defineProperty(file, "webkitRelativePath", { value: "docs/a.md" });
  Object.defineProperty(picker, "files", { value: [file], configurable: true });
  vi.stubGlobal("crypto", {});
  picker.dispatchEvent(new Event("change"));
  byText<HTMLButtonElement>(root, "button", "上传所选文件").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("Web Crypto"));
  expect(callsTo(fake, "POST", "/v1/uploads")).toHaveLength(0);
});

test("a source-root sync without a job id does not pretend to track progress", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/imports", (fake) => {
    kbId = fake.seedKB("根目录库").kb_id;
    fake.state.roots = ["root_docs"];
    fake.state.sources.set("src_root", {
      source_id: "src_root", kb_id: kbId, kind: "local_root", root_id: "root_docs",
      display_name: "服务端目录", revision: "r1",
    });
  });
  navigate("imports", kbId);
  await vi.waitFor(() => expect(root.textContent).toContain("服务端目录"));
  vi.spyOn(fake.client, "syncSource").mockResolvedValue({ kb_id: kbId, document_id: null, job_id: null, version_id: null, requires_publish: true } as never);
  byText<HTMLButtonElement>(root, "button", "立即同步（合并）").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("没有返回任务 ID"));
  expect(callsTo(fake, "POST", "/sync")).toHaveLength(0);
});

test("issue supplement: empty QA answer is refused before any request", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    const kb = fake.seedKB("补充库");
    kbId = kb.kb_id;
    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.answers.set("answer_seed", {
      answer_id: "answer_seed", session_id: "session_seed", question: "问", events: [], cancelled: false,
    });
    fake.state.sessions.set("session_seed", {
      session_id: "session_seed",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
    });
    fake.state.issues = [{
      issue_id: "issue_seed", answer_id: "answer_seed", question: "问", status: "open", revision: 0,
      source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    }];
  });
  navigate("issues", kbId);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_seed"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_seed"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_seed"]'));
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("请填写补充答案"));
  expect(callsTo(fake, "POST", /\/qa-pairs$/)).toHaveLength(0);
});

test("issue supplement: empty document body is refused before any request", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    const kb = fake.seedKB("文档补充库");
    kbId = kb.kb_id;
    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.answers.set("answer_doc", {
      answer_id: "answer_doc", session_id: "session_doc", question: "问", events: [], cancelled: false,
    });
    fake.state.sessions.set("session_doc", {
      session_id: "session_doc",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
    });
    fake.state.issues = [{
      issue_id: "issue_doc", answer_id: "answer_doc", question: "问", status: "open", revision: 0,
      source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    }];
  });
  navigate("issues", kbId);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_doc"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_doc"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_doc"]'));
  const kind = find<HTMLSelectElement>(workspace, "select[name=content_kind]");
  kind.value = "document";
  kind.dispatchEvent(new Event("change"));
  byText<HTMLButtonElement>(workspace, "button", "创建补充内容").click();
  await vi.waitFor(() => expect(textOf(workspace, ".issue-workflow")).toContain("请填写文档标题和正文"));
  expect(callsTo(fake, "POST", "/documents")).toHaveLength(0);
});

test("issue workspace explains when there is no usable profile for a retest", async () => {
  let kbId = "";
  const { root } = mountAdmin("#/issues", (fake) => {
    const kb = fake.seedKB("无配置库");
    kbId = kb.kb_id;
    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [];
    fake.state.answers.set("answer_np", {
      answer_id: "answer_np", session_id: "session_np", question: "问", events: [], cancelled: false,
    });
    fake.state.sessions.set("session_np", {
      session_id: "session_np",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
    });
    fake.state.issues = [{
      issue_id: "issue_np", answer_id: "answer_np", question: "问", status: "open", revision: 0,
      source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    }];
  });
  navigate("issues", kbId);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_np"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_np"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_np"]'));
  expect(textOf(workspace, ".issue-workflow")).toContain("PROVIDER_UNAVAILABLE");
  expect(byText<HTMLButtonElement>(workspace, "button", "复测原问题")).toBeTruthy();
});

test("the models page exposes refresh helpers that report what the server returned", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "ollama-local", kind: "ollama", installed: "present", running: "present", version: "0.17.5", observed_at: "2026-11-09T00:00:00Z" }];
  fake.state.models = [{ model_id: "m1", exact_tag: "qwen3:8b", runtime_target_id: "ollama-local", identity_status: "resolved", digest: "sha256:" + "a".repeat(64) }] as never;
  const status = createStatusArea();
  await loadRuntimes(fake.client, status);
  expect(status.element.textContent).toContain("已更新");
  const modelStatus = createStatusArea();
  await loadModels(fake.client, modelStatus);
  expect(modelStatus.element.textContent).toContain("已更新");
  const profileStatus = createStatusArea();
  await loadProfiles(fake.client, profileStatus);
  expect(profileStatus.element.textContent).toContain("已更新");
});

test("the models page capability loader reports a failed read", async () => {
  const fake = createFakeApi();
  const facts = document.createElement("dl");
  const status = createStatusArea();
  fake.failNext("GET", "/v1/models/capabilities", 503, "PROVIDER_UNAVAILABLE", "caps down");
  await loadCapabilities(fake.client, facts, status);
  expect(status.element.textContent).toContain("caps down");
  expect(facts.textContent).toBe("");
});
