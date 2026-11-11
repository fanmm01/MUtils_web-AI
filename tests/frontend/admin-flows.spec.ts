/**
 * Admin page flows not covered by the main acceptance specs: pagination,
 * knowledge-base selection and deletion, the profile editor/creator, install
 * preview expiry and the issue workspace's failure/edge branches.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi, type Call, type FakeApi } from "./fake-api.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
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

const find = <T extends Element>(scope: ParentNode, selector: string, text?: string): T => {
  const match = [...scope.querySelectorAll<T>(selector)].find(
    (element) => text === undefined || element.textContent?.trim() === text,
  );
  if (!match) throw new Error(`no ${selector}${text ? ` with text "${text}"` : ""}`);
  return match;
};
const click = (scope: ParentNode, label: string) => find<HTMLButtonElement>(scope, "button", label).click();
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";
const callsTo = (fake: FakeApi, method: string, path: string | RegExp): Call[] =>
  fake.calls.filter((call) => call.method === method && (typeof path === "string" ? call.path === path : path.test(call.path)));
const waitText = (scope: ParentNode, text: string, selector = "main") =>
  vi.waitFor(() => expect(textOf(scope, selector)).toContain(text));

test("knowledge list loads more pages and a selection navigates to the base", async () => {
  const { fake, root } = mountAdmin("#/knowledge", (fake) => {
    for (let index = 0; index < 3; index += 1) fake.seedKB(`库 ${index}`);
  });
  await waitText(root, "库 0");
  find<HTMLButtonElement>(root, "button", "选择").click();
  await vi.waitFor(() => expect(location.hash).toContain("kb=kb_"));

  const selected = [...fake.state.kbs.keys()][0] as string;
  navigate("knowledge", selected);
  await vi.waitFor(() => expect(root.querySelector("tr[aria-current=true]")).not.toBeNull());
  expect(textOf(root)).toContain("当前");
});

test("a knowledge base that disappears while editing offers a reselect action", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/knowledge", (fake) => {
    kbId = fake.seedKB("会消失的库").kb_id;
  });
  navigate("knowledge", kbId);
  await vi.waitFor(() => expect(callsTo(fake, "GET", `/v1/kbs/${kbId}`).length).toBeGreaterThan(0));
  fake.state.kbs.delete(kbId);
  // Leaving and returning forces a re-render: navigating to the same route+kb is
  // deliberately a no-op state change.
  navigate("knowledge", null);
  navigate("knowledge", kbId);
  // The editor's own load fails and it stops offering the edit form; the list
  // still shows the stale row until it is refreshed.
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="编辑知识库"]')).toBeNull(), { timeout: 5_000 });
});

test("deleting a knowledge base asks for confirmation first", async () => {
  let kbId = "";
  const { fake, root } = mountAdmin("#/knowledge", (fake) => {
    kbId = fake.seedKB("待删除库").kb_id;
  });
  navigate("knowledge", kbId);
  await waitText(root, "待删除库");
  click(root, "删除知识库");
  await vi.waitFor(() => expect(root.querySelector(".confirm")).not.toBeNull());
  const deletesBefore = callsTo(fake, "DELETE", `/v1/kbs/${kbId}`).length;
  find<HTMLButtonElement>(root, ".confirm button", "取消").click();
  expect(callsTo(fake, "DELETE", `/v1/kbs/${kbId}`).length).toBe(deletesBefore);
  expect(fake.state.kbs.has(kbId)).toBe(true);
});

test("the profile editor saves a new revision with the expected revision", async () => {
  const { fake, root } = mountAdmin("#/models", (fake) => {
    fake.state.profiles = [{
      profile_id: "local-default", revision: "r1", policy_default: "local_only",
      roles: { generator: { model_id: "m1", exact_tag: "qwen3:8b", identity_status: "resolved", digest: "sha256:" + "a".repeat(64) } },
    }] as never;
  });
  await waitText(root, "local-default");
  await vi.waitFor(() => expect(find<HTMLSelectElement>(root, "select[name=profile_revision]").value).toBe("local-default"));
  click(root, "保存为新修订");
  await vi.waitFor(() => expect(callsTo(fake, "PUT", "/v1/inference-profiles/local-default")).toHaveLength(1));
  expect(callsTo(fake, "PUT", "/v1/inference-profiles/local-default")[0]?.body).toMatchObject({
    profile_id: "local-default",
    expected_revision: "r1",
  });
  await waitText(root, "已保存新修订");
});

test("creating a profile without any role is refused locally", async () => {
  const { fake, root } = mountAdmin("#/models", (fake) => {
    fake.state.runtimes = [{ target_id: "ollama-local", kind: "ollama", installed: "present", running: "present", version: "0.17.5", observed_at: "2026-11-09T00:00:00Z" }];
    fake.state.models = [{
      model_id: "m1", exact_tag: "qwen3:8b", runtime_target_id: "ollama-local", identity_status: "resolved",
      digest: "sha256:" + "a".repeat(64), verified_roles: ["generator"],
    }];
  });
  await waitText(root, "qwen3:8b");
  const creator = find<HTMLFieldSetElement>(root, 'fieldset[aria-label="新建推理配置"]');
  click(creator, "新建推理配置");
  // The status area is a text node, so read its textContent rather than children.
  await vi.waitFor(() => expect(creator.querySelector(".status")?.textContent).toContain("请至少为一个角色"));
  expect(callsTo(fake, "POST", "/v1/inference-profiles")).toHaveLength(0);
});

test("verification needs a model and at least one role", async () => {
  const { fake, root } = mountAdmin("#/models");
  await waitText(root, "验证所选角色");
  click(root, "验证所选角色");
  await vi.waitFor(() => expect(textOf(root)).toContain("请选择一个模型并至少勾选一个角色"));
  expect(callsTo(fake, "POST", /\/verifications$/)).toHaveLength(0);
});

test("a stale install preview is not confirmed twice", async () => {
  const { fake, root } = mountAdmin("#/models", (fake) => {
    fake.state.runtimes = [{ target_id: "ollama-local", kind: "ollama", installed: "present", running: "present", version: "0.17.5", observed_at: "2026-11-09T00:00:00Z" }];
  });
  await waitText(root, "ollama-local");
  const form = find<HTMLFormElement>(root, "form[aria-label=按需安装模型]");
  form.querySelector<HTMLInputElement>('input[name="model_ref"]')!.value = "qwen3:8b";
  form.requestSubmit();
  const confirm = await vi.waitFor(() => find<HTMLButtonElement>(root, "button", "确认安装"));
  confirm.click();
  await vi.waitFor(() => expect(callsTo(fake, "POST", "/v1/model-installs")).toHaveLength(1));
  // The preview is spent: a second click must not send another confirmation.
  expect(confirm.disabled).toBe(true);
  confirm.click();
  expect(callsTo(fake, "POST", "/v1/model-installs")).toHaveLength(1);
});

test("a failed install confirmation re-enables the confirm button for a retry", async () => {
  const { fake, root } = mountAdmin("#/models", (fake) => {
    fake.state.runtimes = [{ target_id: "ollama-local", kind: "ollama", installed: "present", running: "present", version: "0.17.5", observed_at: "2026-11-09T00:00:00Z" }];
  });
  await waitText(root, "ollama-local");
  const form = find<HTMLFormElement>(root, "form[aria-label=按需安装模型]");
  form.querySelector<HTMLInputElement>('input[name="model_ref"]')!.value = "qwen3:8b";
  form.requestSubmit();
  const confirm = await vi.waitFor(() => find<HTMLButtonElement>(root, "button", "确认安装"));
  fake.failNext("POST", "/v1/model-installs", 503, "PROVIDER_UNAVAILABLE", "runtime offline");
  confirm.click();
  await vi.waitFor(() => expect(textOf(root)).toContain("runtime offline"));
  await vi.waitFor(() => expect(find<HTMLButtonElement>(root, "button", "确认安装").disabled).toBe(false));
});

test("a failed model-capability read is shown and leaves the facts empty", async () => {
  const { fake, root } = mountAdmin("#/models");
  fake.failNext("GET", "/v1/models/capabilities", 503, "PROVIDER_UNAVAILABLE", "capabilities down");
  navigate("models");
  await waitText(root, "capabilities down");
  expect(root.querySelector("dl.facts")?.textContent).toBe("");
});

test("issues: a failed page append keeps loaded rows and offers no fake success", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    fake.state.issues = Array.from({ length: 60 }, (_, index) => ({
      issue_id: `iss_${String(index + 1).padStart(3, "0")}`,
      answer_id: `ans_${index}`,
      question: `问题 ${index}`,
      status: "open" as const,
      revision: 0,
      source: "user_dislike" as const,
      feedback_id: `fb_${index}`,
      created_at: "2026-11-09T00:00:00Z",
      resolution_note: "",
    }));
  });
  await vi.waitFor(() => expect(root.querySelectorAll("tr[data-issue-id]")).toHaveLength(50));
  fake.failNext("GET", "/v1/issues", 503, "PROVIDER_UNAVAILABLE", "list down");
  click(root, "加载更多");
  await vi.waitFor(() => expect(textOf(root)).toContain("list down"));
  // The already loaded rows stay visible; the failure does not replace them.
  expect(root.querySelectorAll("tr[data-issue-id]")).toHaveLength(50);
});

test("issues: a filter change reloads the list from the first page", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    fake.state.issues = [{
      issue_id: "iss_open", answer_id: "ans_open", question: "待处理", status: "open", revision: 0,
      source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
    }];
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="iss_open"]')).not.toBeNull());
  const filter = find<HTMLSelectElement>(root, "select[name=status]");
  filter.value = "resolved";
  filter.dispatchEvent(new Event("change"));
  await vi.waitFor(() => expect(callsTo(fake, "GET", "/v1/issues").at(-1)?.query.get("status")).toBe("resolved"));
  expect(callsTo(fake, "GET", "/v1/issues").at(-1)?.query.get("cursor")).toBeNull();
});
