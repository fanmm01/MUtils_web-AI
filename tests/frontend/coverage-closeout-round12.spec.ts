/**
 * Coverage closeout (round 12): the last reachable guards — null receipts,
 * source-root read failure, direct uploadSelection validation, sync failure,
 * unresolved-model profile creation, and the widget's remaining abort paths.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount as mountWidget, type WidgetHandle } from "@qa/widget";
import { dispose, mount } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";
import { uploadSelection } from "../../WebUI/src/pages/imports.js";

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
function mountAt(hash: string, client: FakeApi["client"]) {
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client, jobPollMs: 10 });
  return root;
}

test("content: a create that returns no receipt does not reset the document form", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("空回执库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector("form[aria-label=新建文档]")).not.toBeNull());
  vi.spyOn(fake.client, "createDocument").mockResolvedValue(null as never);
  const form = find<HTMLFormElement>(root, "form[aria-label=新建文档]");
  form.querySelector<HTMLInputElement>('input[name="title"]')!.value = "保留标题";
  form.querySelector<HTMLTextAreaElement>('textarea[name="text"]')!.value = "正文";
  form.requestSubmit();
  await new Promise((resolve) => setTimeout(resolve, 50));
  // No receipt means the handler returns before reset: the operator's text stays.
  expect(form.querySelector<HTMLInputElement>('input[name="title"]')?.value).toBe("保留标题");
});

test("content: a QA create that returns no receipt does not reset the QA form", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("QA 空回执库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const root = mountAt(`#/content?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="新建问答对"]')).not.toBeNull());
  vi.spyOn(fake.client, "createQA").mockResolvedValue(null as never);
  const form = find<HTMLFormElement>(root, 'form[aria-label="新建问答对"]');
  form.querySelector<HTMLTextAreaElement>('textarea[name="question"]')!.value = "保留问题";
  form.querySelector<HTMLTextAreaElement>('textarea[name="answer"]')!.value = "答案";
  form.requestSubmit();
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(form.querySelector<HTMLTextAreaElement>('textarea[name="question"]')?.value).toBe("保留问题");
});

test("imports: a failed authorized-root read leaves the upload-only note out", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("根读取失败库");
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.querySelector("form[aria-label=新建上传来源]")).not.toBeNull());
  fake.failNext("GET", "/v1/source-roots", 503, "PROVIDER_UNAVAILABLE", "roots down");
  // Reload the page section by navigating away and back.
  dispose();
  document.body.replaceChildren();
  const second = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(second.querySelector("form[aria-label=新建上传来源]")).not.toBeNull());
  // The failure must not be rendered as "no roots configured".
  expect(second.textContent).not.toContain("只能上传本机目录");
});

test("imports: uploadSelection refuses an empty selection before hashing", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("空选择校验库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  const source = fake.state.sources.get("src_upload")!;
  const ctx = {
    client: fake.client,
    route: "imports",
    kbId: kb.kb_id,
    signal: new AbortController().signal,
    onDispose: () => undefined,
    navigate: () => undefined,
    jobPollMs: 10,
  } as never;
  await expect(uploadSelection(ctx, source, { files: [] }, () => undefined)).rejects.toThrow("没有勾选任何文件");
  expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/uploads")).toHaveLength(0);
});

test("imports: a sync request failure is reported on the source panel", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("同步失败库");
  fake.state.roots = ["root_docs"];
  fake.state.sources.set("src_root", {
    source_id: "src_root", kb_id: kb.kb_id, kind: "local_root", root_id: "root_docs",
    display_name: "根目录", revision: "r1",
  });
  const root = mountAt(`#/imports?kb=${kb.kb_id}`, fake.client);
  await vi.waitFor(() => expect(root.textContent).toContain("根目录"));
  fake.failNext("POST", "/v1/sources/src_root/sync", 503, "PROVIDER_UNAVAILABLE", "sync down");
  [...root.querySelectorAll<HTMLButtonElement>("button")]
    .find((item) => item.textContent?.includes("立即同步"))?.click();
  await vi.waitFor(() => expect(root.textContent).toContain("sync down"));
});

test("models: creating a profile from a model that lost its identity is refused", async () => {
  const fake = createFakeApi();
  fake.state.runtimes = [{ target_id: "t1", kind: "ollama", installed: "present", running: "present", version: "1", observed_at: "2026-11-09T00:00:00Z" }];
  fake.state.models = [{
    model_id: "m1", exact_tag: "tag", runtime_target_id: "t1",
    identity_status: "resolved", digest: "sha256:" + "a".repeat(64), verified_roles: ["generator"],
  }] as never;
  const root = mountAt("#/models", fake.client);
  await vi.waitFor(() => expect(root.querySelector('option[value="m1"]')).not.toBeNull());
  const creator = find<HTMLFieldSetElement>(root, 'fieldset[aria-label="新建推理配置"]');
  const select = find<HTMLSelectElement>(creator, 'select[name="new_role_generator"]');
  select.value = "m1";
  // The selected model's identity becomes unresolved before the click.
  select.dispatchEvent(new Event("change", { bubbles: true }));
  fake.state.models = [{ ...fake.state.models[0]!, identity_status: "unresolved", digest: null } as never];
  byText<HTMLButtonElement>(creator, "button", "新建推理配置").click();
  await vi.waitFor(() => expect(creator.querySelector(".status")?.textContent).toBeTruthy());
  expect(creator.querySelector(".status")?.textContent).not.toContain("已新建");
});

test("widget: closing while focus is outside keeps focus where it is", async () => {
  const fake = createFakeApi();
  const handle = mountWidget({ client: fake.client });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const outside = document.createElement("button");
  document.body.append(outside);
  outside.focus();
  const close = shadow.querySelector<HTMLButtonElement>(".qa-close");
  close?.click();
  await vi.waitFor(() => expect(shadow.querySelector<HTMLElement>(".qa-panel")?.hidden).toBe(true));
  expect(shadow.activeElement).toBeNull();
});

test("widget: a non-object stream frame is ignored by the answer guard", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("非对象帧库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  let frames = "";
  const client = {
    ...fake.client,
    async submitAnswer(sessionId: string, body: never) {
      const accepted = await fake.client.submitAnswer(sessionId, body);
      const answerId = accepted.handle?.answer_id ?? "";
      const session = [...fake.state.answers.values()].at(-1)?.session_id ?? sessionId;
      const terminal = JSON.stringify({
        answer_id: answerId, session_id: session, seq: 2, event: "answer.completed",
        data: { answer: { answer_id: answerId, session_id: session, question: "问", status: "completed", text: "有效答案", citations: [] } },
      });
      // First frame is valid JSON but not an answer event shape.
      frames = `id: 1\ndata: {"note":"not an answer"}\n\nid: 2\ndata: ${terminal}\n\n`;
      return accepted;
    },
    async stream() {
      return new Response(frames, { status: 200, headers: { "content-type": "text/event-stream" } });
    },
  };
  const handle = mountWidget({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "问";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(shadow.textContent).toContain("有效答案"));
});

test("widget: a destroyed widget ignores a late catalog page", async () => {
  const fake = createFakeApi();
  let release!: (value: unknown) => void;
  vi.spyOn(fake.client, "getKnowledgeCatalog").mockImplementation(() => new Promise((resolve) => { release = resolve as (value: unknown) => void; }));
  const handle = mountWidget({ client: fake.client });
  handles.push(handle);
  handle.open();
  await vi.waitFor(() => expect(release).toBeDefined());
  handle.destroy();
  release({ items: [{ kb_id: "kb_late", name: "迟到" }], next_cursor: null });
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(document.querySelector("qa-widget")).toBeNull();
});
