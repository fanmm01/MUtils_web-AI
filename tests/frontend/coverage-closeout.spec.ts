/**
 * Coverage closeout for the reusable components: resume paths, polling retry
 * aborts, publish-panel abort/auto-published branches and the shell badge.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";
import { watchJob } from "../../WebUI/src/components/jobs.js";
import { publishPanel } from "../../WebUI/src/components/publish.js";
import { kbContext } from "../../WebUI/src/components/kb-context.js";
import type { PageContext, RouteId } from "../../WebUI/src/state.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
});

function ctxOf(fake: FakeApi, kbId: string | null = null, signal?: AbortSignal): PageContext {
  return {
    client: fake.client,
    route: "imports" as RouteId,
    kbId,
    signal: signal ?? new AbortController().signal,
    onDispose: () => undefined,
    navigate: () => undefined,
    jobPollMs: 5,
  } as PageContext;
}

function unresolvedInstall(fake: FakeApi): string {
  const jobId = "job_unresolved";
  fake.state.jobs.set(jobId, {
    job: {
      job_id: jobId, kind: "model_install", state: "outcome_unknown", progress: 0.4,
      revision: 1, created_at: "2026-11-09T00:00:00Z",
    } as never,
    payload: { kind: "model_install", target_id: "ollama", model_ref: "qwen3:8b" },
    events: [{ id: 1, event: "job.outcome_unknown", data: { job_id: jobId, seq: 1 } }],
  });
  return jobId;
}

const clickLabel = (scope: ParentNode, label: string) => {
  const found = [...scope.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === label);
  if (!found) throw new Error(`no button "${label}"`);
  found.click();
  return found;
};

test("resume that returns the same job re-renders it once", async () => {
  const fake = createFakeApi();
  const jobId = unresolvedInstall(fake);
  const controller = new AbortController();
  vi.spyOn(fake.client, "resumeJob").mockImplementation(async () => {
    const updated = {
      job_id: jobId, kind: "model_install", state: "running", progress: 0.5, revision: 2,
      created_at: "2026-11-09T00:00:00Z",
    };
    const record = fake.state.jobs.get(jobId);
    if (record) record.job = updated as never;
    return updated as never;
  });
  const card = watchJob(fake.client, jobId, { title: "安装", signal: controller.signal, pollMs: 20 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.dataset.state).toBe("outcome_unknown"));
  clickLabel(card.element, "继续安装任务");
  await vi.waitFor(() => expect(card.element.textContent).toContain("已请求继续安装"));
  expect(card.element.dataset.state).toBe("running");
  expect(card.element.querySelectorAll("article.job")).toHaveLength(0);
  controller.abort();
});

test("a failed resume is reported and the button can be used again", async () => {
  const fake = createFakeApi();
  const jobId = unresolvedInstall(fake);
  fake.failNext("POST", `/v1/jobs/${jobId}/resume`, 503, "PROVIDER_UNAVAILABLE", "runtime offline");
  const card = watchJob(fake.client, jobId, { title: "安装", signal: new AbortController().signal, pollMs: 20 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.dataset.state).toBe("outcome_unknown"));
  clickLabel(card.element, "继续安装任务");
  await vi.waitFor(() => expect(card.element.textContent).toContain("runtime offline"));
  await vi.waitFor(() => {
    const retry = [...card.element.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "继续安装任务");
    if (!retry) throw new Error("resume button not restored");
    expect(retry.disabled).toBe(false);
  });
});

test("a duplicate event seq is skipped instead of duplicated in the log", async () => {
  const fake = createFakeApi();
  const jobId = "job_events";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "running", progress: 0.2, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" },
    events: [
      { id: 1, event: "job.accepted", data: { job_id: jobId, seq: 1 } },
      { id: 1, event: "job.accepted", data: { job_id: jobId, seq: 1 } },
      { id: 2, event: "job.progress", data: { job_id: jobId, seq: 2, progress: 0.5 } },
    ],
  });
  const card = watchJob(fake.client, jobId, { title: "任务", signal: new AbortController().signal, pollMs: 20 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.querySelectorAll(".job-log li").length).toBe(2));
  // seq 1 appears once, seq 2 once.
  expect(card.element.querySelectorAll(".job-log li")).toHaveLength(2);
});

test("leaving the page while waiting for a retry resolves without a terminal", async () => {
  const fake = createFakeApi();
  const jobId = "job_retry_abort";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "running", progress: 0, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" },
    events: [],
  });
  const abort = new AbortController();
  const card = watchJob(fake.client, jobId, { title: "任务", signal: abort.signal, pollMs: 20 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.dataset.state).toBe("running"));
  fake.failNext("GET", `/v1/jobs/${jobId}`, 503, "PROVIDER_UNAVAILABLE", "poll down");
  await vi.waitFor(() => expect(card.element.textContent).toContain("重新获取状态"));
  abort.abort();
  expect(await card.finished).toBeNull();
});

test("aborting during the poll sleep ends the loop", async () => {
  const fake = createFakeApi();
  const jobId = "job_sleep_abort";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "running", progress: 0, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" },
    events: [],
  });
  const abort = new AbortController();
  const card = watchJob(fake.client, jobId, { title: "任务", signal: abort.signal, pollMs: 5_000 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.dataset.state).toBe("running"));
  const started = Date.now();
  abort.abort();
  expect(await card.finished).toBeNull();
  // The sleep resolved on abort instead of waiting the full 5 s.
  expect(Date.now() - started).toBeLessThan(1_000);
});

test("an event without a numeric seq is dropped from the log", async () => {
  const fake = createFakeApi();
  const jobId = "job_bad_seq";
  fake.state.jobs.set(jobId, {
    job: { job_id: jobId, kind: "import", state: "running", progress: 0, revision: 1, created_at: "2026-11-09T00:00:00Z" } as never,
    payload: { kind: "import" },
    events: [
      { id: null as never, event: "job.accepted", data: { job_id: jobId } },
      { id: 2, event: "job.progress", data: { job_id: jobId, seq: 2, progress: 0.3, diagnostic: "embedding" } },
    ],
  });
  const card = watchJob(fake.client, jobId, { title: "任务", signal: new AbortController().signal, pollMs: 20 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.textContent).toContain("embedding"));
  expect(card.element.querySelectorAll(".job-log li")).toHaveLength(1);
});

test("the publish panel does nothing when the confirmation is cancelled", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("取消发布库");
  const version = fake.seedVersion(kb.kb_id, "ready", {}, false);
  const ctx = ctxOf(fake, kb.kb_id);
  const panel = publishPanel(ctx, kbContext(ctx), version.version_id);
  document.body.append(panel);
  await vi.waitFor(() => expect(panel.textContent).toContain("新版本已构建"));
  clickLabel(panel, "发布此版本");
  await vi.waitFor(() => expect(panel.querySelector(".confirm")).not.toBeNull());
  clickLabel(panel, "取消");
  expect(fake.calls.filter((call) => call.method === "POST" && /\/publish$/.test(call.path))).toHaveLength(0);
  // The publish button is usable again after cancelling.
  expect([...panel.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "发布此版本")?.disabled).toBe(false);
});

test("the publish panel reports an already-active version without asking to publish", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("已发布库");
  const version = fake.seedVersion(kb.kb_id, "ready", { }, true);
  const ctx = ctxOf(fake, kb.kb_id);
  const panel = publishPanel(ctx, kbContext(ctx), version.version_id);
  document.body.append(panel);
  await vi.waitFor(() => expect(panel.textContent).toContain("已是活动版本"));
  expect(panel.textContent).toContain(version.version_id);
  expect(panel.querySelector("button")).toBeNull();
});

test("the publish panel stops after a refresh when the page was left", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("离开页面库");
  const version = fake.seedVersion(kb.kb_id, "ready", {}, false);
  const abort = new AbortController();
  const ctx = ctxOf(fake, kb.kb_id, abort.signal);
  const panel = publishPanel(ctx, kbContext(ctx), version.version_id);
  document.body.append(panel);
  abort.abort();
  await new Promise((resolve) => setTimeout(resolve, 30));
  // No publish affordance was rendered after the page was left.
  expect(panel.textContent).toBe("");
});

test("the service badge shows an offline error when capabilities fail", async () => {
  const fake = createFakeApi();
  vi.spyOn(fake.client, "capabilities").mockRejectedValue(new Error("socket closed"));
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client: fake.client });
  await vi.waitFor(() => expect(root.querySelector(".service-badge")?.textContent).toContain("服务不可用"));
  expect(root.querySelector(".service-badge")?.getAttribute("data-kind")).toBe("offline");
});
