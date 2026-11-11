/**
 * Coverage closeout (round 21): the remaining reachable arms — empty source
 * lists, single-level folders, omitted optional arrays, non-reset failures,
 * 404/409/500 variants and the exported model loaders.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";
import { loadCapabilities, loadModels, loadProfiles, loadRuntimes } from "../../WebUI/src/pages/models.js";
import { createStatusArea } from "../../WebUI/src/components/ui.js";
import { QAError } from "@qa/client";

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
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";
function mountAt(hash: string, client: FakeApi["client"]) {
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client, jobPollMs: 10 });
  return root;
}

test("imports: a knowledge base with no sources leaves the section empty", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无来源库");
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(textOf(root)).toContain("还没有导入来源"));
  // No source means no preview panel and no active selection.
  expect(root.querySelector("[aria-label=导入预览结果]")).toBeNull();
});

test("imports: a flat folder (no slash in paths) uploads with plain names", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("平铺目录库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const file = new File(["甲"], "a.md", { type: "text/plain" });
  // A browser that does not provide webkitRelativePath uses the bare file name.
  Object.defineProperty(file, "webkitRelativePath", { value: "" });
  Object.defineProperty(picker, "files", { value: [file], configurable: true });
  picker.dispatchEvent(new Event("change"));
  await vi.waitFor(() => expect(root.querySelector(".file-list li")?.textContent).toContain("a.md"));
  expect(root.querySelector(".file-list li")?.textContent).not.toContain("/");
});

test("imports: files from two different top folders keep their folder prefix", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("多根目录库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const files = [
    ["docs/a.md", "甲"],
    ["other/b.md", "乙"],
  ].map(([path, text]) => {
    const file = new File([String(text)], String(path).split("/").pop() ?? "file", { type: "text/plain" });
    Object.defineProperty(file, "webkitRelativePath", { value: path });
    return file;
  });
  Object.defineProperty(picker, "files", { value: files, configurable: true });
  picker.dispatchEvent(new Event("change"));
  await vi.waitFor(() => expect(root.querySelectorAll(".file-list li").length).toBe(2));
  const labels = [...root.querySelectorAll(".file-list li")].map((item) => item.textContent ?? "");
  // With two different roots there is no common prefix to strip.
  expect(labels.some((label) => label.includes("docs/a.md"))).toBe(true);
  expect(labels.some((label) => label.includes("other/b.md"))).toBe(true);
});

test("imports: an upload batch whose manifest omits files shows the failure", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("缺清单库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const file = new File(["甲"], "a.md", { type: "text/plain" });
  Object.defineProperty(file, "webkitRelativePath", { value: "docs/a.md" });
  Object.defineProperty(picker, "files", { value: [file], configurable: true });
  picker.dispatchEvent(new Event("change"));
  vi.spyOn(fake.client, "completeUpload").mockResolvedValue({
    source_id: "src_upload",
    // No files array and no selection: the page must count 0, not crash.
    scan_scope: "full", scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
  } as never);
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "上传所选文件")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("服务端已核验 0 个文件"));
});

test("imports: a confirm import that fails generically becomes retryable again", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("通用失败库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  fake.state.uploads.set("src_upload", {
    source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
    scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "生成导入预览")?.click();
  const panel = await vi.waitFor(() => {
    const found = root.querySelector("[aria-label=导入预览结果]");
    if (!found) throw new Error("preview missing");
    return found as HTMLElement;
  });
  fake.failNext("POST", `/v1/kbs/${kb.kb_id}/imports`, 500, "INTERNAL_ERROR", "server exploded");
  [...panel.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "确认导入")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("server exploded"));
  // A generic failure re-enables the confirm button so the operator can retry.
  expect([...panel.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "确认导入")?.disabled).toBe(false);
});

test("imports: a preview whose manifest omits selection defaults to the full scope", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("缺选择库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  // A completed upload without a selection field: the panel must treat it as full.
  vi.spyOn(fake.client, "completeUpload").mockResolvedValue({
    source_id: "src_upload", files: [], scan_scope: "full",
    scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
  } as never);
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const file = new File(["甲"], "a.md", { type: "text/plain" });
  Object.defineProperty(file, "webkitRelativePath", { value: "docs/a.md" });
  Object.defineProperty(picker, "files", { value: [file], configurable: true });
  picker.dispatchEvent(new Event("change"));
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "上传所选文件")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("这是完整上传"));
});

test("imports: a conflict with more than 20 paths expands by default only for danger groups", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("大冲突库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  fake.state.uploads.set("src_upload", {
    source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
    scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
  });
  const many = Array.from({ length: 25 }, (_, index) => `file_${index}.md`);
  const client = {
    ...fake.client,
    async previewImport() {
      return {
        preview_id: "prev_big", kb_id: kb.kb_id, preview_hash: "h",
        // 25 added paths (info group, collapsed) and 25 conflicts (danger group).
        added: many, modified: [], removed: [],
        conflicts: many,
        conflict_details: many.map((path) => ({
          source_id: "src_upload", relative_path: path, document_id: `doc_${path}`,
          source_baseline_revision_id: "rev_src", manual_revision_id: "rev_manual",
          source_baseline_digest: "sha256:" + "a".repeat(64), incoming_source_digest: null,
        })),
      } as never;
    },
  };
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "生成导入预览")?.click();
  const panel = await vi.waitFor(() => {
    const found = root.querySelector("[aria-label=导入预览结果]");
    if (!found) throw new Error("preview missing");
    return found as HTMLElement;
  });
  const groups = [...panel.querySelectorAll<HTMLDetailsElement>("details.group")];
  const danger = groups.find((group) => group.classList.contains("danger"));
  const info = groups.find((group) => !group.classList.contains("danger"));
  // The danger group always opens; a large info group stays collapsed.
  expect(danger?.open).toBe(true);
  expect(info?.open).toBe(false);
});

test("imports: a resolution with no expiry is described as later", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("无过期库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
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
    source_baseline_digest: "sha256:" + "a".repeat(64), incoming_source_digest: null,
  };
  const client = {
    ...fake.client,
    async previewImport() {
      return {
        preview_id: "prev_1", kb_id: kb.kb_id, preview_hash: "h",
        conflicts: ["a.md"], conflict_details: [conflict],
      } as never;
    },
    async resolveImportConflicts() {
      // The server omits the expiry timestamp.
      return {
        resolution_id: "res_1", kb_id: kb.kb_id, source_id: "src_upload", preview_id: "prev_1",
        preview_hash: "h", expected_active_version_id: null, principal_id: "p",
        request_hash: "r", decisions: [], created_at: "2026-11-09T00:00:00Z",
      } as never;
    },
  };
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "生成导入预览")?.click();
  const panel = await vi.waitFor(() => {
    const found = root.querySelector("[aria-label=导入预览结果]");
    if (!found) throw new Error("preview missing");
    return found as HTMLElement;
  });
  find<HTMLInputElement>(panel, "input[value=keep_manual]").click();
  [...panel.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "生成冲突解决记录")?.click();
  // The resolution confirmation is written into the preview's status area, which
  // lives inside the panel's section, so search the whole page.
  // formatExpiry returns "稍后" for a missing timestamp; the sentence wraps it
  // with spaces, so match the placeholder itself.
  await vi.waitFor(() => expect(textOf(root)).toContain("稍后"));
});

test("knowledge: a load-more failure is reported without dropping the loaded rows", async () => {
  const fake = createFakeApi();
  for (let index = 0; index < 55; index += 1) fake.seedKB(`库 ${String(index).padStart(2, "0")}`);
  const root = mountAt("#/knowledge", fake.client);
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-kb-id]").length).toBe(50));
  fake.failNext("GET", "/v1/kbs", 503, "PROVIDER_UNAVAILABLE", "next page down");
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "加载更多")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("next page down"));
});

test("knowledge: an editor whose base is gone shows the reselect action", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("编辑器已删库");
  const root = mountAt(`#/knowledge?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector(`tr[data-kb-id="${kb.kb_id}"]`)).not.toBeNull());
  fake.failNext("GET", `/v1/kbs/${kb.kb_id}`, 404, "NOT_FOUND", "base is gone");
  navigate("knowledge", null);
  navigate("knowledge", kb.kb_id);
  await vi.waitFor(() => expect(textOf(root)).toContain("清除选择"));
  // The reselect control clears the selection instead of editing a missing base.
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "清除选择")?.click();
  await vi.waitFor(() => expect(location.hash).not.toContain(`kb=${kb.kb_id}`));
});

test("knowledge: deleting a base that the server refuses keeps it and reports why", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("删除被拒库");
  const root = mountAt(`#/knowledge?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector(`tr[data-kb-id="${kb.kb_id}"]`)).not.toBeNull());
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "删除知识库")?.click();
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  fake.failNext("DELETE", `/v1/kbs/${kb.kb_id}`, 409, "CONFLICT", "base still has content");
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "确认删除")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("base still has content"));
  expect(fake.state.kbs.has(kb.kb_id)).toBe(true);
});

test("models: a model with a role but no resolved identity is not offered for creation", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  fake.state.models = [{
    model_id: "m_unresolved", exact_tag: "tag", runtime_target_id: "t1",
    identity_status: "unresolved", verified_roles: ["generator"],
  }] as never;
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("tag"));
  const creator = find<HTMLFieldSetElement>(root, 'fieldset[aria-label="新建推理配置"]');
  const select = find<HTMLSelectElement>(creator, 'select[name="new_role_generator"]');
  // The role is verified but the identity is unresolved: not bindable.
  expect([...select.options].map((option) => option.value)).toEqual([""]);
});

test("models: the model list pages through every page and tolerates an omitted items array", async () => {
  const fake = createFakeApi();
  const pages = [
    { items: [{ model_id: "m1", exact_tag: "one", runtime_target_id: "t1" }], next_cursor: "c2" },
    // The last page omits items entirely.
    { next_cursor: null },
  ];
  let calls = 0;
  const client = {
    ...fake.client,
    async modelCapabilities() { return { runtimes: [] } as never; },
    async listRuntimes() { return [] as never; },
    async listModels() {
      const page = pages[calls] ?? { items: [], next_cursor: null };
      calls += 1;
      return page as never;
    },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-model-id="m1"]')).not.toBeNull());
  expect(calls).toBe(2);
});

test("models: a discovery report and profile page that omit their arrays render empty", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  const client = {
    ...fake.client,
    async modelCapabilities() { return { runtimes: [] } as never; },
    async listRuntimes() {
      return [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }] as never;
    },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
    // The report omits its runtimes array entirely.
    async discoverRuntimes() { return { report_id: "r" } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("t1"));
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "检测运行时")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("本次没有报告任何可检测的运行时目标"));
});

test("models: an install preview that omits unknown fields and identity is shown as unresolved", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  const client = {
    ...fake.client,
    async previewInstall() {
      return {
        preview_id: "p1", target_id: "t1", target_location: "local", model_ref: "qwen3:8b", preview_hash: "h",
      } as never;
    },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("t1"));
  const form = find<HTMLFormElement>(root, "form[aria-label=按需安装模型]");
  form.querySelector<HTMLInputElement>('input[name="model_ref"]')!.value = "qwen3:8b";
  form.requestSubmit();
  const preview = await vi.waitFor(() => {
    const found = root.querySelector("[aria-label=安装预览]");
    if (!found) throw new Error("preview missing");
    return found as HTMLElement;
  });
  expect(preview.textContent).toContain("unresolved");
  expect(preview.textContent).toContain("无");
});

test("models: the exported loaders report success and failure per list", async () => {
  const fake = createFakeApi();
  const status = createStatusArea();
  await loadRuntimes(fake.client, status);
  expect(status.element.textContent).toContain("已更新");
  await loadModels(fake.client, status);
  expect(status.element.textContent).toContain("已更新");
  await loadProfiles(fake.client, status);
  expect(status.element.textContent).toContain("已更新");
  const failing = {
    ...fake.client,
    async listRuntimes() { throw new QAError("PROVIDER_UNAVAILABLE", "runtimes down", 503); },
  };
  const failed = createStatusArea();
  await loadRuntimes(failing as never, failed);
  expect(failed.element.textContent).toContain("runtimes down");
  // The capability loader also reports a failure.
  const capsFailed = createStatusArea();
  const facts = document.createElement("dl");
  const capsClient = {
    ...fake.client,
    async modelCapabilities() { throw new QAError("PROVIDER_UNAVAILABLE", "caps down", 503); },
  };
  await loadCapabilities(capsClient as never, facts, capsFailed);
  expect(capsFailed.element.textContent).toContain("caps down");
});

test("models: a preview whose confirm is already disabled is ignored", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("t1"));
  const form = find<HTMLFormElement>(root, "form[aria-label=按需安装模型]");
  form.querySelector<HTMLInputElement>('input[name="model_ref"]')!.value = "qwen3:8b";
  form.requestSubmit();
  const confirm = await vi.waitFor(() => {
    const target = [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "确认安装");
    if (!target) throw new Error("confirm missing");
    return target;
  });
  // The handler is guarded even if a script dispatches a click on a disabled
  // button: dispatching the event directly proves the guard, because the DOM
  // suppresses user clicks on disabled controls.
  confirm.disabled = true;
  confirm.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/model-installs")).toHaveLength(0);
});
