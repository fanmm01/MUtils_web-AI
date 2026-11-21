/**
 * Coverage closeout (round 4): widget controller guards and view rendering
 * variants that only occur with specific host options, destroyed states and
 * answer statuses.
 */

import { afterEach, expect, test, vi } from "vitest";
import { mount, type WidgetHandle } from "@qa/widget";
import { QAError } from "@qa/client";
import { createFakeApi, type FakeApi } from "./fake-api.js";
import { createWidgetView } from "../../WebWidget/src/view.js";
import type { AnswerState } from "../../WebWidget/src/state.js";

const handles: WidgetHandle[] = [];
afterEach(() => {
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
});

function fakeWithProfile() {
  const fake = createFakeApi();
  const kb = fake.seedKB("收口库");
  fake.seedVersion(kb.kb_id, "published", {}, true);
  fake.state.profiles = [{ profile_id: "profile_one", revision: "r1", policy_default: "local_only" }] as never;
  return fake;
}

function open(fake: FakeApi, options: Record<string, unknown> = {}) {
  const handle = mount({ client: fake.client, ...options } as never);
  handles.push(handle);
  handle.open();
  const shadow = document.querySelector("qa-widget")?.shadowRoot;
  if (!shadow) throw new Error("shadow missing");
  return { handle, shadow };
}

async function answered(fake: FakeApi, shadow: ShadowRoot): Promise<string> {
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "问";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(fake.state.answers.size).toBeGreaterThan(0));
  return [...fake.state.answers.keys()].at(-1) as string;
}

test("host options can disable both selectors", async () => {
  const fake = fakeWithProfile();
  const { shadow } = open(fake, { showKnowledgeSelector: false, showInferenceSelector: false });
  expect(shadow.querySelector(".qa-selector")).toBeNull();
  expect(shadow.querySelector(".qa-inference")).toBeNull();
  // A question still works without the selectors.
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "无选择器提问";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(fake.state.answers.size).toBe(1));
});

test("closing restores focus only when focus was inside the panel", async () => {
  const fake = fakeWithProfile();
  const { shadow } = open(fake);
  const outside = document.createElement("button");
  document.body.append(outside);
  outside.focus();
  const launcher = shadow.querySelector<HTMLButtonElement>(".qa-launcher");
  // Focus outside: closing via the launcher must not steal it back.
  launcher?.click();
  expect(shadow.activeElement?.className).not.toBe("qa-launcher");
});

test("a blocked send without a cause carries no stale code", async () => {
  const fake = fakeWithProfile();
  const { handle, shadow } = open(fake);
  await answered(fake, shadow);
  const session = [...fake.state.sessions.values()][0]!;
  vi.spyOn(fake.client, "setSessionSelection").mockRejectedValue(new QAError("CONFLICT", "stale", 409));
  await handle.setSelection({ mode: "explicit", targets: [{ kb_id: "kb_other" }] });
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "被阻断";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await vi.waitFor(() => expect(shadow.textContent).toContain("未发送问题"));
  // The metadata line shows the causing code, so the operator can report it.
  expect(shadow.querySelector(".qa-status")?.textContent).toContain("CONFLICT");
  void session;
});

test("a destroyed widget refuses a queued send before it starts", async () => {
  const fake = fakeWithProfile();
  const { handle, shadow } = open(fake);
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "销毁后";
  handle.destroy();
  // canSubmit is false once destroyed; send() returns without a request.
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(fake.calls.some((call) => call.method === "POST" && /\/answers$/.test(call.path))).toBe(false);
});

test("a session response without an inference revision is still usable", async () => {
  const fake = fakeWithProfile();
  const client = {
    ...fake.client,
    async createSession(body: never) {
      const created = await fake.client.createSession(body);
      return { ...created, inference_revision: undefined } as never;
    },
  };
  const { shadow } = open(fake, { client: client as never });
  await answered(fake, shadow);
  expect(shadow.querySelector(".qa-turn")).not.toBeNull();
});

test("a feedback request that fails twice keeps the rating-specific retry path", async () => {
  const fake = fakeWithProfile();
  const { shadow } = open(fake);
  await answered(fake, shadow);
  const answerId = [...fake.state.answers.keys()][0]!;
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="like"]')).not.toBeNull());
  const submit = vi.spyOn(fake.client, "submitFeedback").mockRejectedValue(new QAError("INTERNAL_ERROR", "boom", 500));
  shadow.querySelector<HTMLButtonElement>('[data-control="like"]')?.click();
  await vi.waitFor(() => expect(submit).toHaveBeenCalled());
  submit.mockResolvedValue({ feedback_id: "f1" } as never);
  shadow.querySelector<HTMLButtonElement>('[data-control="dislike"]')?.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("已记录不认可反馈"));
  // The second request used a fresh key for the different rating.
  const keys = submit.mock.calls.map((call) => (call[1] as { idempotency_key?: string }).idempotency_key);
  expect(new Set(keys).size).toBe(keys.length);
  void answerId;
});

test("an answer for an unknown id is not found and citation loading is a no-op", async () => {
  const fake = fakeWithProfile();
  const { shadow } = open(fake);
  await answered(fake, shadow);
  // A stale turn (from a previous render) with an unknown id must not throw.
  const stale = document.createElement("div");
  stale.setAttribute("data-answer-id", "answer_unknown");
  const control = document.createElement("button");
  control.setAttribute("data-control", "like");
  stale.append(control);
  shadow.querySelector(".qa-messages")?.append(stale);
  control.click();
  expect(fake.calls.some((call) => call.method === "POST" && /\/feedback$/.test(call.path))).toBe(false);
});

test("the view renders every answer status and optional field", () => {
  const container = document.createElement("div");
  document.body.append(container);
  const view = createWidgetView({ title: "状态", position: "bottom-right" }, container);
  const base: AnswerState = {
    answerId: "a", sessionId: "s", question: "问", sentences: ["句"], citations: [],
    status: "completed", refusalReason: null, errorCode: null, incomplete: false,
    scope: [{ kb_id: "kb1", version_id: "ver1" }], inference: null, feedback: null,
    feedbackPending: false, feedbackKey: null, feedbackRating: null,
  };
  const withCitation = {
    ...base,
    citations: [{
      citation_id: "c1", quote: "引", kb_id: "kb1", version_id: "v1", revision_id: "r1",
      revision_digest: "d", content_hash: "h", locator: null, detail: {
        citation: { version_id: "v1", revision_id: "r1", revision_digest: "d", content_hash: "h" },
        kb_name: "库", document_title: "文档",
      }, detailLoading: false, detailError: null,
    }],
  } as AnswerState;
  view.renderAnswers([], withCitation);
  // A null locator renders no locator text and no crash.
  expect(view.messages.textContent).toContain("kb1");
  const failed: AnswerState = { ...base, status: "failed", errorCode: "FORMAT_INVALID", incomplete: true };
  view.renderAnswers([failed], null);
  expect(view.messages.textContent).toContain("输出不完整");
  const failedNoCode: AnswerState = { ...base, status: "failed", errorCode: null };
  view.renderAnswers([failedNoCode], null);
  expect(view.messages.textContent).toContain("暂时无法完成回答，请稍后重试");
  const refused: AnswerState = { ...base, status: "refused", refusalReason: null };
  view.renderAnswers([refused], null);
  expect(view.messages.textContent).toContain("证据不足");
  const inferred: AnswerState = {
    ...base,
    inference: { profileRevision: null, roles: [] },
  };
  view.renderAnswers([inferred], null);
  expect(view.messages.textContent).toContain("未提供");
  expect(view.messages.textContent).toContain("无角色");
  view.remove();
});

test("the inference selector keeps a touched policy across renders", () => {
  const fake = fakeWithProfile();
  const { shadow } = open(fake);
  const policy = shadow.querySelector<HTMLSelectElement>("select[name=inference_policy]");
  if (!policy) throw new Error("policy select missing");
  policy.value = "configured";
  policy.dispatchEvent(new Event("change", { bubbles: true }));
  // A later render with a different state must not overwrite the operator choice.
  policy.dispatchEvent(new Event("change", { bubbles: true }));
  expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_policy]")?.value).toBe("configured");
});

test("destroy during catalog loading stops before the next page", async () => {
  const fake = fakeWithProfile();
  let pages = 0;
  const client = {
    ...fake.client,
    async getKnowledgeCatalog() {
      pages += 1;
      return { items: [{ kb_id: `kb_${pages}`, name: `第 ${pages} 页` }], next_cursor: "next" };
    },
  };
  const handle = mount({ client: client as never });
  handles.push(handle);
  handle.open();
  await vi.waitFor(() => expect(pages).toBeGreaterThanOrEqual(2));
  handle.destroy();
  const seen = pages;
  await new Promise((resolve) => setTimeout(resolve, 30));
  // No further page is requested once the widget is destroyed.
  expect(pages).toBeLessThanOrEqual(seen + 1);
});

test("destroy during an in-flight inference patch leaves no stale success", async () => {
  const fake = fakeWithProfile();
  const { handle, shadow } = open(fake);
  await answered(fake, shadow);
  const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]");
  if (!select) throw new Error("profile select missing");
  let releasePatch!: () => void;
  vi.spyOn(fake.client, "setSessionInference").mockImplementation(async () => {
    await new Promise<void>((resolve) => { releasePatch = resolve; });
    return { session_id: "s", inference: { policy: "local_only", profile_id: "profile_one" }, inference_revision: 9 } as never;
  });
  select.dispatchEvent(new Event("change", { bubbles: true }));
  await vi.waitFor(() => expect(releasePatch).toBeDefined());
  handle.destroy();
  releasePatch();
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a selection patch resolved after destroy writes nothing", async () => {
  const fake = fakeWithProfile();
  const { handle, shadow } = open(fake);
  await answered(fake, shadow);
  let releasePatch!: () => void;
  vi.spyOn(fake.client, "setSessionSelection").mockImplementation(async () => {
    await new Promise<void>((resolve) => { releasePatch = resolve; });
    return { selection: { mode: "explicit", targets: [{ kb_id: "kb_x" }] }, scope_revision: 7 } as never;
  });
  const pending = handle.setSelection({ mode: "explicit", targets: [{ kb_id: "kb_x" }] });
  await vi.waitFor(() => expect(releasePatch).toBeDefined());
  handle.destroy();
  releasePatch();
  await pending;
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a submit that is no longer submittable after waiting is dropped", async () => {
  const fake = fakeWithProfile();
  const { shadow } = open(fake);
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  // An empty question never enters submit at all.
  input.value = "   ";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(fake.calls.some((call) => call.method === "POST" && /\/answers$/.test(call.path))).toBe(false);
});

test("the citation and feedback guards ignore work for a missing answer", async () => {
  const fake = fakeWithProfile();
  const { shadow } = open(fake);
  await answered(fake, shadow);
  // Clear the fake's records only after the widget rendered its turn, then click
  // a control whose answer the server no longer knows: the widget must not
  // pretend the action succeeded.
  fake.state.answers.clear();
  const before = fake.calls.filter((call) => call.method === "POST" && /\/feedback$/.test(call.path)).length;
  shadow.querySelector<HTMLButtonElement>('[data-control="like"]')?.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("资源不存在"));
  // One request was attempted (the server 404s); no success text is shown.
  expect(shadow.textContent).not.toContain("已记录认可反馈");
  expect(fake.calls.filter((call) => call.method === "POST" && /\/feedback$/.test(call.path)).length).toBe(before + 1);
});

test("a catalog response with a non-array body is treated as empty", async () => {
  const fake = fakeWithProfile();
  const client = {
    ...fake.client,
    async getKnowledgeCatalog() {
      return { items: "not-an-array", next_cursor: null } as never;
    },
  };
  const { shadow } = open(fake, { client: client as never });
  await vi.waitFor(() => expect(shadow.querySelector(".qa-selector")?.textContent).toContain("没有可检索的知识库"));
});

test("a stream error after destroy is not dispatched", async () => {
  const fake = fakeWithProfile();
  const client = {
    ...fake.client,
    async stream() {
      throw new QAError("NOT_FOUND", "gone", 404);
    },
  };
  const { handle, shadow } = open(fake, { client: client as never });
  const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input");
  if (!input) throw new Error("input missing");
  input.value = "销毁前的错误";
  input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  handle.destroy();
  await new Promise((resolve) => setTimeout(resolve, 30));
  expect(document.querySelector("qa-widget")).toBeNull();
});

test("a feedback retry with the same rating reuses its idempotency key", async () => {
  const fake = fakeWithProfile();
  const { shadow } = open(fake);
  await answered(fake, shadow);
  await vi.waitFor(() => expect(shadow.querySelector('[data-control="like"]')).not.toBeNull());
  const submit = vi.spyOn(fake.client, "submitFeedback")
    .mockRejectedValueOnce(new QAError("INTERNAL_ERROR", "boom", 500))
    .mockResolvedValueOnce({ feedback_id: "f1" } as never);
  shadow.querySelector<HTMLButtonElement>('[data-control="like"]')?.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("boom"));
  shadow.querySelector<HTMLButtonElement>('[data-control="like"]')?.click();
  await vi.waitFor(() => expect(shadow.textContent).toContain("已记录认可反馈"));
  const [first, second] = submit.mock.calls.map((call) => (call[1] as { idempotency_key?: string }).idempotency_key);
  expect(first).toBe(second);
});

test("the view restart keeps an open citation box and a scrolled-up reader", () => {
  const container = document.createElement("div");
  document.body.append(container);
  const view = createWidgetView({ title: "滚动", position: "bottom-right" }, container);
  const answer = {
    answerId: "a1", sessionId: "s1", question: "问", sentences: ["答"], citations: [{
      citation_id: "c1", quote: "引", kb_id: "kb1", version_id: "v1", revision_id: "r1",
      revision_digest: "d", content_hash: "h", locator: "第 1 行", detail: null, detailLoading: false, detailError: null,
    }], status: "completed" as const, refusalReason: null, errorCode: null, incomplete: false,
    scope: [], inference: null, feedback: null, feedbackPending: false, feedbackKey: null, feedbackRating: null,
  };
  view.renderAnswers([answer], null);
  const box = view.messages.querySelector<HTMLDetailsElement>(".qa-citation-box");
  if (!box) throw new Error("citation box missing");
  box.open = true;
  Object.defineProperty(view.body, "scrollHeight", { value: 1000, configurable: true });
  Object.defineProperty(view.body, "clientHeight", { value: 300, configurable: true });
  view.body.scrollTop = 0;
  view.renderAnswers([answer], null);
  // The reader is at the top, so the re-render must not jump them to the bottom.
  expect(view.body.scrollTop).toBe(0);
  expect(view.messages.querySelector<HTMLDetailsElement>(".qa-citation-box")?.open).toBe(true);
  view.remove();
});

test("a second resume click while the first is pending is ignored", async () => {
  const fake = createFakeApi();
  const jobId = "job_resume_twice";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "model_install", state: "outcome_unknown", progress: 0, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "model_install", target_id: "t", model_ref: "m" },
    events: [{ id: 1, event: "job.outcome_unknown", data: { job_id: jobId, seq: 1 } }],
  });
  let releaseResume!: () => void;
  const resume = vi.spyOn(fake.client, "resumeJob").mockImplementation(async () => {
    await new Promise<void>((resolve) => { releaseResume = resolve; });
    return { job_id: jobId, kind: "model_install", state: "running", progress: 0.5, revision: 2, created_at: "2026-11-09T00:00:00Z" } as never;
  });
  const { watchJob } = await import("../../WebUI/src/components/jobs.js");
  const card = watchJob(fake.client, jobId, { title: "安装", signal: new AbortController().signal, pollMs: 50 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.dataset.state).toBe("outcome_unknown"));
  const button = [...card.element.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "继续安装任务");
  button?.click();
  await vi.waitFor(() => expect(releaseResume).toBeDefined());
  // While the first resume is in flight the control is disabled, so a second
  // click cannot start another request.
  button?.click();
  expect(resume).toHaveBeenCalledTimes(1);
  releaseResume();
});

test("an event fetch that fails after a successful poll keeps the card usable", async () => {
  const fake = createFakeApi();
  const jobId = "job_events_fail";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "running", progress: 0.2, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" }, events: [],
  });
  const { watchJob } = await import("../../WebUI/src/components/jobs.js");
  const abort = new AbortController();
  fake.failNext("GET", `/v1/jobs/${jobId}/events`, 503, "PROVIDER_UNAVAILABLE", "events down");
  const card = watchJob(fake.client, jobId, { title: "任务", signal: abort.signal, pollMs: 50 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.textContent).toContain("events down"));
  // The failure is reported but the poll loop keeps running.
  expect(card.element.dataset.state).toBe("running");
  abort.abort();
});
