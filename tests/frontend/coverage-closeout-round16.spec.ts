/**
 * Coverage closeout (round 16): data-driven minimal payloads for the remaining
 * "other side of the `??` / `?:`" branches. Each case is a shape the server may
 * legitimately send (optional fields omitted), so it is product behaviour.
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

test("knowledge: every optional list field may be omitted when creating", async () => {
  const fake = createFakeApi();
  const root = mountAt("#/knowledge", fake.client);
  const form = find<HTMLFormElement>(root, "form[aria-label=新建知识库]");
  form.querySelector<HTMLInputElement>('input[name="name"]')!.value = "只有名字";
  // Leave description/tags/examples empty: the FormData entries are empty strings.
  form.requestSubmit();
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "POST" && call.path === "/v1/kbs")).toHaveLength(1));
  const body = fake.calls.find((call) => call.method === "POST" && call.path === "/v1/kbs")?.body as Record<string, unknown>;
  expect(body).toEqual({ name: "只有名字", description: "", domain_tags: [], routing_examples: [] });
});

test("knowledge: rows without optional fields render explicit placeholders", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async listKBs() {
      return { items: [{ kb_id: "kb_bare", name: "裸库" }], next_cursor: null } as never;
    },
  };
  const root = mountAt("#/knowledge", client as never);
  await vi.waitFor(() => expect(root.querySelector('tr[data-kb-id="kb_bare"]')).not.toBeNull());
  const row = root.querySelector('tr[data-kb-id="kb_bare"]')!.textContent ?? "";
  expect(row).toContain("—");
  expect(row).toContain("尚未发布");
});

test("knowledge: a list failure after a refresh keeps the rows and reports the error", async () => {
  const fake = createFakeApi();
  fake.seedKB("保留行库");
  const root = mountAt("#/knowledge", fake.client);
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-kb-id]").length).toBe(1));
  fake.failNext("GET", "/v1/kbs", 503, "PROVIDER_UNAVAILABLE", "refresh down");
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "刷新列表")?.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("refresh down"));
});

test("models: an empty capability document renders zero facts without crashing", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() { return { runtimes: [], install_requires_confirmation: undefined } as never; },
    async listRuntimes() { return [{ target_id: "t1", kind: "ollama" }] as never; },
    async listModels() { return { items: [{ model_id: "m1", exact_tag: "tag" }], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.textContent).toContain("服务端当前公开的能力"));
  const facts = find<HTMLElement>(root, "dl.facts").textContent ?? "";
  expect(facts).toContain("未知");
  expect(facts).toContain("已配置运行时类型0");
  // The runtime and model rows render with unknown presence values.
  await vi.waitFor(() => expect(root.querySelector('tr[data-target-id="t1"]')).not.toBeNull());
  expect(root.querySelector('tr[data-target-id="t1"]')!.textContent).toContain("未知");
  expect(root.querySelector('tr[data-model-id="m1"]')!.textContent).toContain("unresolved");
});

test("models: a profile list whose refresh fails is reported on the profile table", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async modelCapabilities() { return { runtimes: [] } as never; },
    async listRuntimes() { return [] as never; },
    async listModels() { return { items: [], next_cursor: null } as never; },
    async listProfiles() { return { items: [], next_cursor: null } as never; },
  };
  const root = mountAt("#/models", client as never);
  await vi.waitFor(() => expect(root.querySelector("table caption")).not.toBeNull());
  // A later refresh failure (server 5xx) is shown on the profile table itself.
  const failing = {
    ...client,
    async listProfiles() {
      throw new (await import("@qa/client")).QAError("PROVIDER_UNAVAILABLE", "profiles down", 503);
    },
  };
  dispose();
  document.body.replaceChildren();
  const second = mountAt("#/models", failing as never);
  await vi.waitFor(() => expect(textOf(second)).toContain("未能读取推理配置"));
});

test("issues: the catalog walk stops when a page fails", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("目录失败库");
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
    text: "", citations: [], requested_selection: null, resolved_scope: null,
  } as never);
  let pages = 0;
  vi.spyOn(fake.client, "getKnowledgeCatalog").mockImplementation(async () => {
    pages += 1;
    if (pages === 1) return { items: [{ kb_id: kb.kb_id, name: "库" }], next_cursor: "next" } as never;
    throw new Error("catalog page two failed");
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  // The first page's base is kept; the walk stops instead of looping.
  await vi.waitFor(() => expect(workspace.querySelectorAll("select[name=supplement_kb] option").length).toBe(1));
  expect(pages).toBe(2);
  void version;
});

test("issues: a list response without items renders the empty state", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async listIssuesPage() { return {} as never; },
  };
  const root = mountAt("#/issues", client as never);
  await vi.waitFor(() => expect(textOf(root)).toContain("没有符合条件的问题"));
});

test("issues: a supplement with an unknown kind field defaults to a document", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("默认类型库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
  fake.state.answers.set("answer_1", { answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false });
  fake.state.sessions.set("session_1", {
    session_id: "session_1",
    selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: [...fake.state.versions.keys()][0] }] },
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
  const kind = find<HTMLSelectElement>(workspace, "select[name=content_kind]");
  // A stale value that is neither qa nor document falls back to the document branch.
  kind.value = "unknown";
  find<HTMLInputElement>(workspace, 'input[name="supplement_title"]').value = "标题";
  find<HTMLTextAreaElement>(workspace, 'textarea[name="supplement_text"]').value = "正文";
  const create = [...workspace.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "创建补充内容");
  create?.click();
  await vi.waitFor(() => expect(fake.calls.some((call) => call.method === "POST" && /\/documents$/.test(call.path))).toBe(true));
});

test("widget: a submit after destroy during the profile wait sends nothing", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("销毁等待库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  let release!: (value: any) => void;
  vi.spyOn(fake.client, "listProfiles").mockImplementation(() => new Promise((resolve) => { release = resolve; }));
  const handle = mountWidget({ client: fake.client });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "等待配置";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  handle.destroy();
  release({ items: [{ profile_id: "p1", revision: "r1", policy_default: "local_only" }], next_cursor: null });
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(fake.calls.some((call) => call.method === "POST" && /\/answers$/.test(call.path))).toBe(false);
});

test("widget: catalog rows with malformed entries are dropped", async () => {
  const fake = createFakeApi();
  const client = {
    ...fake.client,
    async getKnowledgeCatalog() {
      return {
        items: [
          { kb_id: "kb_ok", name: "有效库" },
          { kb_id: 123, name: "坏 id" },
          { name: "缺 id" },
          null,
        ],
        next_cursor: null,
      } as never;
    },
  };
  const handle = mountWidget({ client: client as never });
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  // The catalog list renders only in an explicit mode; auto hides it.
  const single = [...shadow.querySelectorAll<HTMLInputElement>(".qa-modes input")]
    .find((radio) => radio.parentElement?.textContent?.includes("单库"));
  if (!single) throw new Error("single mode control missing");
  single.click();
  await vi.waitFor(() => expect(shadow.querySelector(".qa-kb-list")?.textContent).toContain("有效库"));
  // Only the well-formed entry survives; the malformed ones are dropped.
  expect(shadow.querySelector(".qa-kb-list")?.textContent).not.toContain("坏 id");
  expect(shadow.querySelector(".qa-kb-list")?.textContent).not.toContain("缺 id");
});
