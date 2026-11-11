import { afterEach, expect, test, vi } from "vitest";
import { mount, type WidgetHandle } from "@qa/widget";
import { createFakeApi, type FakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];
afterEach(() => {
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

function setup() {
  const fake = createFakeApi();
  const kb = fake.seedKB("原知识库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  const other = fake.seedKB("切换目标知识库");
  fake.seedVersion(other.kb_id, "published", {}, true);
  fake.state.profiles = [
    { profile_id: "profile_one", revision: "r1", policy_default: "local_only" },
    { profile_id: "profile_two", revision: "r1", policy_default: "local_only" },
  ] as never;
  const handle = mount({ client: fake.client, initialSelection: { mode: "explicit", targets: [{ kb_id: kb.kb_id }] } });
  handles.push(handle);
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("widget shadow missing");
  handle.open();
  return { fake, shadow, kb, other, handle };
}

function sent(fake: FakeApi) {
  return fake.calls.filter((call) => call.method === "POST" && /\/sessions\/[^/]+\/answers$/.test(call.path));
}
function input(shadow: ShadowRoot) {
  const field = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!field) throw new Error("question input missing");
  return field;
}
function ask(shadow: ShadowRoot, question: string) {
  const field = input(shadow);
  field.value = question;
  field.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
}
async function firstTurn(fake: FakeApi, shadow: ShadowRoot) {
  ask(shadow, "第一问");
  await vi.waitFor(() => {
    expect(sent(fake)).toHaveLength(1);
    expect(shadow.querySelector(".qa-turn")?.textContent).toContain("第一问");
  });
  const session = [...fake.state.sessions.values()][0];
  if (!session) throw new Error("session missing");
  return session;
}

test("a rejected scope PATCH never sends a new question under the previous scope", async () => {
  const { fake, shadow, kb, other, handle } = setup();
  const session = await firstTurn(fake, shadow);
  const path = `/v1/sessions/${session.session_id}/selection`;
  fake.failNext("PATCH", path, 409, "CONFLICT", "scope changed");
  await handle.setSelection({ mode: "explicit", targets: [{ kb_id: other.kb_id }] });
  expect(fake.calls.filter((call) => call.method === "PATCH" && call.path === path)).toHaveLength(1);
  expect(handle.getSelection()).toEqual({ mode: "explicit", targets: [{ kb_id: kb.kb_id }] });
  ask(shadow, "不可沿旧范围发送");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("未发送问题"));
  expect(sent(fake)).toHaveLength(1);
  expect(shadow.querySelector<HTMLInputElement>(".qa-input")?.value).toBe("不可沿旧范围发送");
  // Retry the same scope update; only a confirmed CAS may unlock the next turn.
  await handle.setSelection({ mode: "explicit", targets: [{ kb_id: other.kb_id }] });
  ask(shadow, "改用新范围");
  await vi.waitFor(() => expect(sent(fake)).toHaveLength(2));
  expect(fake.state.sessions.get(session.session_id)?.selection).toEqual({ mode: "explicit", targets: [{ kb_id: other.kb_id }] });
});

test("an inference PATCH rejection blocks sending with the previous profile", async () => {
  const { fake, shadow } = setup();
  const session = await firstTurn(fake, shadow);
  const path = `/v1/sessions/${session.session_id}/inference`;
  await vi.waitFor(() => expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("profile_one"));
  fake.failNext("PATCH", path, 409, "CONFLICT", "profile revision changed");
  const profile = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!profile) throw new Error("profile selector missing");
  profile.value = "profile_two";
  profile.dispatchEvent(new Event("change", { bubbles: true }));
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "PATCH" && call.path === path)).toHaveLength(1));
  ask(shadow, "不可沿旧配置发送");
  await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("未发送问题"));
  expect(sent(fake)).toHaveLength(1);
  expect(fake.state.sessions.get(session.session_id)?.inference.profile_id).toBe("profile_one");
  // Re-select the intended profile: a confirmed PATCH permits the next answer.
  const retry = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!retry) throw new Error("profile selector missing after render");
  retry.value = "profile_two";
  retry.dispatchEvent(new Event("change", { bubbles: true }));
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "PATCH" && call.path === path)).toHaveLength(2));
  ask(shadow, "确认后发问");
  await vi.waitFor(() => expect(sent(fake)).toHaveLength(2));
  expect(sent(fake)[1]?.body).toMatchObject({ inference: { profile_id: "profile_two", policy: "local_only" } });
});

test("sending while scope PATCH is pending waits for the server CAS", async () => {
  const { fake, shadow, other, handle } = setup();
  const session = await firstTurn(fake, shadow);
  const path = `/v1/sessions/${session.session_id}/selection`;
  const release = fake.hold("PATCH", path);
  const changing = handle.setSelection({ mode: "explicit", targets: [{ kb_id: other.kb_id }] });
  await vi.waitFor(() => expect(fake.calls.filter((call) => call.method === "PATCH" && call.path === path)).toHaveLength(1));
  ask(shadow, "等待范围切换");
  await Promise.resolve();
  expect(sent(fake)).toHaveLength(1);
  release();
  await changing;
  await vi.waitFor(() => expect(sent(fake)).toHaveLength(2));
  expect(fake.state.sessions.get(session.session_id)?.selection).toEqual({ mode: "explicit", targets: [{ kb_id: other.kb_id }] });
});
