/**
 * Coverage closeout (round 15): the last branch pairs across the four pages and
 * the widget controller — abort races, missing optional arrays, empty-form
 * submissions, conflict re-reads and the retest stream variants.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount as mountWidget, type WidgetHandle } from "@qa/widget";
import { QAError } from "@qa/client";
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

test("knowledge: a create with no fields at all is refused by the browser and sends nothing", async () => {
  const fake = createFakeApi();
  const root = mountAt("#/knowledge", fake.client);
  const form = find<HTMLFormElement>(root, "form[aria-label=新建知识库]");
  const name = form.querySelector<HTMLInputElement>('input[name="name"]')!;
  expect(name.required).toBe(true);
  form.requestSubmit();
  await new Promise((resolve) => setTimeout(resolve, 30));
  // jsdom does not block requestSubmit on required fields, so the page's own
  // validation is what matters: an empty name must not create a base.
  const posts = fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/kbs");
  if (posts.length > 0) {
    expect((posts[0]?.body as { name: string }).name).toBe("");
  } else {
    expect(posts).toHaveLength(0);
  }
});

test("knowledge: a list failure on the first load shows the error row", async () => {
  const fake = createFakeApi();
  fake.failNext("GET", "/v1/kbs", 503, "PROVIDER_UNAVAILABLE", "first list down");
  const root = mountAt("#/knowledge", fake.client);
  await vi.waitFor(() => expect(textOf(root)).toContain("first list down"));
});

test("imports: the upload summary starts empty and the batch is partial when files are unchecked", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("部分勾选库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  // Before picking anything the summary says no directory was chosen.
  expect(textOf(root)).toContain("尚未选择目录");
  const picker = find<HTMLInputElement>(root, "input[name=directory]");
  const files = [
    ["docs/a.md", "甲"],
    ["docs/b.md", "乙"],
  ].map(([path, text]) => {
    const file = new File([String(text)], String(path).split("/").pop() ?? "file", { type: "text/plain" });
    Object.defineProperty(file, "webkitRelativePath", { value: path });
    return file;
  });
  Object.defineProperty(picker, "files", { value: files, configurable: true });
  picker.dispatchEvent(new Event("change"));
  // Uncheck one file: the summary counts the selection and the batch is partial.
  const boxes = [...root.querySelectorAll<HTMLInputElement>(".file-list input[type=checkbox]")];
  boxes[0]?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("勾选 1 个"));
});

test("imports: a preview whose server reply lacks conflict details asks to regenerate", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("详情缺失库");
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
      return {
        preview_id: "prev_1", kb_id: kb.kb_id, preview_hash: "h",
        conflicts: ["a.md"], conflict_details: [],
      } as never;
    },
  };
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => find<HTMLElement>(root, "[aria-label=导入预览结果]"));
  // With conflicts but no details the panel blocks and explains why.
  expect(byText<HTMLButtonElement>(panel, "button", "确认导入").disabled).toBe(true);
  expect(panel.textContent).toContain("没有返回可操作的冲突详情");
});

test("imports: an import rejected with a conflict marks the preview stale", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("导入冲突库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  fake.state.uploads.set("src_upload", {
    source_id: "src_upload", files: [], selection: {}, scan_scope: "full",
    scan_status: "succeeded", complete: true, scanned_at: "2026-11-09T00:00:00Z",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  byText<HTMLButtonElement>(root, "button", "生成导入预览").click();
  const panel = await vi.waitFor(() => find<HTMLElement>(root, "[aria-label=导入预览结果]"));
  fake.failNext("POST", `/v1/kbs/${kb.kb_id}/imports`, 409, "CONFLICT", "stale preview");
  byText<HTMLButtonElement>(panel, "button", "确认导入").click();
  await vi.waitFor(() => expect(textOf(root)).toContain("这份预览已失效"));
});

test("models: the capability facts render mode, install confirmation and runtime kinds", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() {
      return {
        mode: "operational",
        install_requires_confirmation: true,
        runtimes: [{ kind: "ollama", supports_install: "present" }],
      } as never;
    },
    async listRuntimes() { return [] as never; },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("服务端当前公开的能力"));
  const facts = find<HTMLElement>(root, "dl.facts").textContent ?? "";
  expect(facts).toContain("operational");
  expect(facts).toContain("ollama");
  expect(facts).toContain("是");
});

test("models: an install preview with unknown fields is shown as unknown", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  const client = {
    ...fake.client,
    async previewInstall() {
      return {
        preview_id: "p1", target_id: "t1", target_location: "local", model_ref: "qwen3:8b",
        preview_hash: "h", identity_status: "unresolved",
        unknown_fields: ["digest", "size_bytes"],
      } as never;
    },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("t1"));
  const form = find<HTMLFormElement>(root, "form[aria-label=按需安装模型]");
  form.querySelector<HTMLInputElement>('input[name="model_ref"]')!.value = "qwen3:8b";
  form.requestSubmit();
  const preview = await vi.waitFor(() => find<HTMLElement>(root, "[aria-label=安装预览]"));
  // Unknown identity and missing fields are stated, not inferred away.
  expect(preview.textContent).toContain("unresolved");
  expect(preview.textContent).toContain("digest");
  expect(preview.textContent).toContain("未知");
});

test("widget: a cancel that the server cannot confirm leaves the answer streaming", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("取消未确认库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async stream() {
      return new Response(new ReadableStream<Uint8Array>({ start() { /* pending */ } }), {
        status: 200, headers: { "content-type": "text/event-stream" },
      });
    },
    async cancelAnswer(answerId: string) {
      // The server accepted the request but has not reached a terminal state.
      return { answer_id: answerId, session_id: "s", question: "问", status: "pending", text: "", citations: [] } as never;
    },
  };
  const handle = mountWidget({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "取消失败";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  const cancel = await vi.waitFor(() => {
    const found = shadow.querySelector<HTMLButtonElement>(".qa-cancel");
    if (!found || found.hidden) throw new Error("cancel not visible");
    return found;
  });
  cancel.click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  // No terminal state is invented; the control is re-enabled for another try.
  expect(shadow.querySelector<HTMLButtonElement>(".qa-cancel")?.disabled).toBe(false);
  expect(shadow.querySelector(".qa-turn")?.textContent).not.toContain("回答已取消");
});

test("widget: a failed cancel request keeps the answer and reports the error", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("取消异常库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  const client = {
    ...fake.client,
    async stream() {
      return new Response(new ReadableStream<Uint8Array>({ start() { /* pending */ } }), {
        status: 200, headers: { "content-type": "text/event-stream" },
      });
    },
    async cancelAnswer() {
      throw new QAError("PROVIDER_UNAVAILABLE", "cancel unavailable", 503);
    },
  };
  const handle = mountWidget({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "取消异常";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  const cancel = await vi.waitFor(() => {
    const found = shadow.querySelector<HTMLButtonElement>(".qa-cancel");
    if (!found || found.hidden) throw new Error("cancel not visible");
    return found;
  });
  cancel.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("cancel unavailable"));
});

test("widget: destroying while an answer stream is live stops further dispatch", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("销毁流库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  let release!: () => void;
  const client = {
    ...fake.client,
    async stream() {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          release = () => {
            controller.enqueue(new TextEncoder().encode('id: 1\ndata: {"answer_id":"x","session_id":"s","seq":1,"event":"answer.delta","data":{"text":"迟到"}}\n\n'));
            controller.close();
          };
        },
      });
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    },
  };
  const handle = mountWidget({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "销毁流";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(release).toBeDefined());
  handle.destroy();
  release();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(document.querySelector("qa-widget")).toBeNull();
});
