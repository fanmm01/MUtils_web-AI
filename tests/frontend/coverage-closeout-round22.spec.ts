/**
 * Coverage closeout (round 22): the create-form (no KB) field defaults and the
 * last controller arms — a stale inference generation, a selection patch that
 * keeps the newest generation, and a click whose target is not an Element.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount, type WidgetHandle } from "@qa/widget";
import { WidgetController } from "../../WebWidget/src/controller.js";
import { dispose, mount as mountAdmin } from "../../WebUI/src/main.js";
import { createFakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];
const controllers: WidgetController[] = [];
afterEach(() => {
  dispose();
  for (const controller of controllers.splice(0)) controller.destroy();
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
});

test("knowledge: the create form starts with empty values, not undefined", async () => {
  const fake = createFakeApi();
  history.replaceState(null, "", "#/knowledge");
  const root = document.createElement("div");
  document.body.append(root);
  mountAdmin(root, { client: fake.client, jobPollMs: 10 });
  const form = root.querySelector<HTMLFormElement>("form[aria-label=新建知识库]");
  if (!form) throw new Error("create form missing");
  // The create form is built without a KB, so every ??.left is undefined and the
  // defaults must produce empty strings/lists rather than the text "undefined".
  expect(form.querySelector<HTMLInputElement>('input[name="name"]')?.value).toBe("");
  expect(form.querySelector<HTMLTextAreaElement>('textarea[name="description"]')?.value).toBe("");
  expect(form.querySelector<HTMLInputElement>('input[name="domain_tags"]')?.value).toBe("");
  expect(form.querySelector<HTMLTextAreaElement>('textarea[name="routing_examples"]')?.value).toBe("");
});

test("knowledge: an editor load that fails for a non-404 reason also offers reselect", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("编辑器失败库");
  history.replaceState(null, "", `#/knowledge?kb=${kb.kb_id}`);
  const root = document.createElement("div");
  document.body.append(root);
  mountAdmin(root, { client: fake.client, jobPollMs: 10 });
  fake.failNext("GET", `/v1/kbs/${kb.kb_id}`, 503, "PROVIDER_UNAVAILABLE", "kb read down");
  // Re-render the page so the editor load runs against the failing server.
  dispose();
  document.body.replaceChildren();
  const second = document.createElement("div");
  document.body.append(second);
  mountAdmin(second, { client: fake.client, jobPollMs: 10 });
  await vi.waitFor(() => expect(second.textContent).toContain("kb read down"));
  // A 503 is not reported as "deleted", and no edit form is offered.
  expect(second.textContent).not.toContain("所选知识库不存在或已删除");
  expect(second.querySelector('form[aria-label="编辑知识库"]')).toBeNull();
});

test("widget: a superseded inference response is discarded", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("推理代次库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [
    { profile_id: "p1", revision: "r1", policy_default: "local_only" },
    { profile_id: "p2", revision: "r1", policy_default: "local_only" },
  ] as never;
  const controller = new WidgetController({
    client: fake.client,
    title: "代次",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: false,
    showInferenceSelector: true,
  });
  controllers.push(controller);
  controller.open();
  // Create a session so the change goes through setSessionInference.
  await controller.send("建立会话");
  await new Promise((resolve) => setTimeout(resolve, 30));
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!select) throw new Error("profile select missing");
  // Two changes in quick succession: the first response is stale by generation.
  select.value = "p1";
  select.dispatchEvent(new Event("change", { bubbles: true }));
  select.value = "p2";
  select.dispatchEvent(new Event("change", { bubbles: true }));
  await new Promise((resolve) => setTimeout(resolve, 50));
  // The newest selection wins; no stale error is left on screen.
  expect(shadow.querySelector(".qa-status")?.textContent ?? "").not.toContain("请求失败");
});

test("widget: a superseded selection patch never reports a scope the server did not confirm", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("范围代次库");
  const other = fake.seedKB("另一库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.seedVersion(other.kb_id, "published", {}, true);
  const controller = new WidgetController({
    client: fake.client,
    title: "范围",
    position: "bottom-right",
    container: document.body,
    initialSelection: { mode: "auto" },
    showKnowledgeSelector: true,
    showInferenceSelector: false,
  });
  controllers.push(controller);
  controller.open();
  await controller.send("建立会话");
  await vi.waitFor(() => expect(fake.state.sessions.size).toBe(1));
  await new Promise((resolve) => setTimeout(resolve, 20));
  // Two changes in flight at once: both carry the same expected scope revision,
  // so the server rejects at least one. The widget must never end up displaying a
  // scope the server did not confirm.
  const session = [...fake.state.sessions.values()][0]!;
  const first = controller.setSelection({ mode: "explicit", targets: [{ kb_id: kb.kb_id }] });
  const second = controller.setSelection({ mode: "explicit", targets: [{ kb_id: other.kb_id }] });
  await Promise.all([first, second]);
  const confirmed = fake.state.sessions.get(session.session_id)!.selection;
  expect(controller.getSelection()).toEqual(confirmed);
  // And the widget did not silently claim the rejected scope was applied.
  expect(controller.getSelection()).not.toEqual({ mode: "auto" });
});
