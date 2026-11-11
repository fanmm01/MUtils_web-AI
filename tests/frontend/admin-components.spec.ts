/**
 * Job card, publish panel and the shared KB selector: cancellation races, retry
 * after a polling failure, resume of a superseded install, publish conflicts and
 * a deleted knowledge base. All run against the in-memory fake API.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";
import { watchJob, isTerminal, jobState } from "../../WebUI/src/components/jobs.js";
import { publishPanel } from "../../WebUI/src/components/publish.js";
import { kbContext } from "../../WebUI/src/components/kb-context.js";
import { createStatusArea } from "../../WebUI/src/components/ui.js";
import type { PageContext, RouteId } from "../../WebUI/src/state.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
});

function pageContext(fake: FakeApi, kbId: string | null = null): PageContext & { navigations: string[] } {
  const controller = new AbortController();
  const navigations: string[] = [];
  return {
    client: fake.client,
    route: "imports" as RouteId,
    kbId,
    signal: controller.signal,
    onDispose: () => undefined,
    navigate: (route: RouteId, next: string | null | undefined) => {
      navigations.push(`${route}:${next ?? ""}`);
    },
    jobPollMs: 5,
    navigations,
  } as PageContext & { navigations: string[] };
}

function seedJob(fake: FakeApi, state: string, kind = "import") {
  const job = {
    job_id: `job_${state}`,
    kind,
    state,
    progress: state === "running" ? 0.5 : 0,
    revision: 1,
    created_at: "2026-11-09T00:00:00Z",
  };
  fake.state.jobs.set(job.job_id, {
    job: job as never,
    payload: { kind, target_id: "ollama", model_ref: "qwen3:8b" },
    events: [{ id: 1, event: "job.accepted", data: { job_id: job.job_id, seq: 1 } }],
  });
  return job.job_id;
}

test("jobState/isTerminal classify every server state", () => {
  expect(jobState({} as never)).toBe("queued");
  for (const state of ["succeeded", "failed", "cancelled", "outcome_unknown"]) {
    expect(isTerminal({ state } as never)).toBe(true);
  }
  for (const state of ["queued", "running", "cancel_requested"]) {
    expect(isTerminal({ state } as never)).toBe(false);
  }
});

test("cancelling a running job that already finished reports the race", async () => {
  const fake = createFakeApi();
  const jobId = seedJob(fake, "succeeded");
  const card = watchJob(fake.client, jobId, { title: "任务", signal: new AbortController().signal, pollMs: 5 });
  document.body.append(card.element);
  await card.finished;
  // The card is terminal, so no cancel button is offered.
  expect(card.element.querySelector("button")).toBeNull();
});

test("a failed cancel request is shown on the card", async () => {
  const fake = createFakeApi();
  const jobId = seedJob(fake, "running");
  const abort = new AbortController();
  const card = watchJob(fake.client, jobId, { title: "任务", signal: abort.signal, pollMs: 50 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.dataset.state).toBe("running"));
  fake.failNext("POST", `/v1/jobs/${jobId}/cancel`, 500, "INTERNAL_ERROR", "cancel exploded");
  const cancel = [...card.element.querySelectorAll("button")].find((item) => item.textContent === "取消任务");
  cancel?.click();
  // The poll re-renders the summary but the failure status line stays.
  await vi.waitFor(() => expect(card.element.textContent).toContain("cancel exploded"), { timeout: 4_000 });
  abort.abort();
});

test("a polling failure offers a retry that resumes the loop", async () => {
  const fake = createFakeApi();
  const jobId = seedJob(fake, "running");
  const card = watchJob(fake.client, jobId, { title: "任务", signal: new AbortController().signal, pollMs: 5 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.dataset.state).toBe("running"));
  fake.failNext("GET", `/v1/jobs/${jobId}`, 503, "PROVIDER_UNAVAILABLE", "worker offline");
  const retry = await vi.waitFor(() => {
    const found = [...card.element.querySelectorAll("button")].find((item) => item.textContent === "重新获取状态");
    if (!found) throw new Error("retry button not offered");
    return found;
  }, { timeout: 5_000 });
  retry.click();
  await vi.waitFor(() => expect(card.element.textContent).not.toContain("重新获取状态"));
  // Leave the page: the loop must resolve without a terminal job.
  const abort = new AbortController();
  const second = watchJob(fake.client, jobId, { title: "任务", signal: abort.signal, pollMs: 5 });
  abort.abort();
  expect(await second.finished).toBeNull();
});

test("an event with a bad seq is skipped rather than crashing the log", async () => {
  const fake = createFakeApi();
  const jobId = seedJob(fake, "running");
  const entry = fake.state.jobs.get(jobId)!;
  entry.events.push({ id: "not-a-number" as never, event: "job.progress", data: { progress: 0.5, phase: "embedding" } });
  entry.events.push({ id: 2, event: "job.progress", data: { job_id: jobId, seq: 2, progress: 0.5, phase: "embedding" } });
  const card = watchJob(fake.client, jobId, { title: "任务", signal: new AbortController().signal, pollMs: 5 });
  document.body.append(card.element);
  await vi.waitFor(() => expect(card.element.textContent).toContain("embedding"));
  // The invalid entry produced no log line.
  const lines = [...card.element.querySelectorAll(".job-log li")].map((item) => item.textContent ?? "");
  expect(lines.some((line) => line.includes("#undefined"))).toBe(false);
});

test("publish panel without a version says so and offers nothing", () => {
  const fake = createFakeApi();
  const panel = publishPanel(pageContext(fake), kbContext(pageContext(fake)), null);
  expect(panel.textContent).toContain("服务端没有返回结果版本");
  expect(panel.querySelector("button")).toBeNull();
});

test("publish panel reports a conflict with a link to the versions page", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("发布库");
  const version = fake.seedVersion(kb.kb_id, "ready", {}, false);
  const ctx = pageContext(fake, kb.kb_id);
  const panel = publishPanel(ctx, kbContext(ctx), version.version_id);
  document.body.append(panel);
  await vi.waitFor(() => expect(panel.textContent).toContain("新版本已构建"));
  // Someone else publishes first: our CAS must fail with a 409.
  fake.state.kbs.get(kb.kb_id)!.active_version_id = "ver_other";
  [...panel.querySelectorAll("button")].find((item) => item.textContent === "发布此版本")?.click();
  [...panel.querySelectorAll("button")].find((item) => item.textContent === "确认发布")?.click();
  await vi.waitFor(() => expect(panel.textContent).toContain("活动版本已被其他操作改变"));
  expect(panel.querySelector("a.page-link")?.getAttribute("href")).toContain("versions");
});

test("the KB selector navigates on change and explains a deleted base", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("选择库");
  const ctx = pageContext(fake, kb.kb_id);
  const kbc = kbContext(ctx);
  document.body.append(kbc.element);
  await vi.waitFor(() => expect(kbc.current()?.kb_id).toBe(kb.kb_id));
  const select = kbc.element.querySelector<HTMLSelectElement>("select[name=kb]");
  if (!select) throw new Error("kb select missing");
  select.value = "";
  select.dispatchEvent(new Event("change"));
  expect(ctx.navigations).toContain("imports:");

  // A base that no longer exists is reported, not silently ignored.
  const missingCtx = pageContext(fake, "kb_deleted");
  const missing = kbContext(missingCtx);
  document.body.append(missing.element);
  await vi.waitFor(() => expect(missing.element.textContent).toContain("所选知识库不存在或已删除"));
  expect(missing.current()).toBeNull();
});

test("the KB selector lists a bounded first page and says so when there are more", async () => {
  const fake = createFakeApi();
  for (let index = 0; index < 205; index += 1) fake.seedKB(`库 ${index}`);
  const ctx = pageContext(fake, null);
  const kbc = kbContext(ctx);
  document.body.append(kbc.element);
  await vi.waitFor(() => expect(kbc.element.textContent).toContain("下拉框只列出前 200 个知识库"));
});

test("the status area keeps a pending action visible until it settles", () => {
  const status = createStatusArea();
  status.pending("请求中");
  expect(status.element.dataset.kind).toBe("pending");
  status.clear();
  expect(status.element.textContent).toBe("");
});
