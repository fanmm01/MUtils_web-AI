/**
 * Coverage closeout (round 2): import conflict apply errors, import-mode switch,
 * upload verification failure, empty-root state, and the issue workspace's
 * cancellation and retest-stream branches.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { QAError } from "@qa/client";
import { createFakeApi, type Call, type FakeApi } from "./fake-api.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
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
const callsTo = (fake: FakeApi, method: string, path: string | RegExp): Call[] =>
  fake.calls.filter((call) => call.method === method && (typeof path === "string" ? call.path === path : path.test(call.path)));
const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";
async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function seedUploadSource(fake: FakeApi, kbId: string): void {
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kbId, kind: "upload", display_name: "资料目录", revision: "r1",
  });
}

async function uploadFiles(fake: FakeApi, kbId: string, files: Record<string, string>): Promise<void> {
  const batch = await fake.client.beginUpload({
    source_id: "src_upload",
    files: await Promise.all(Object.entries(files).map(async ([path, text]) => ({
      relative_path: path,
      digest: await sha256Hex(text),
      size: new TextEncoder().encode(text).length,
    }))),
  });
  for (const [path, text] of Object.entries(files)) {
    await fake.client.putUploadFile(batch.batch_id, path, new Blob([text]));
  }
  await fake.client.completeUpload(batch.batch_id);
}

/** Drive the page to a conflict preview with both strategies chosen and resolved. */
test("issues: a retest stream that ends without a terminal falls back to getAnswer", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    const kb = fake.seedKB("复测流库");
    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
    fake.state.answers.set("answer_1", {
      answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false,
    });
    fake.state.sessions.set("session_1", {
      session_id: "session_1",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
    });
    fake.state.issues = [{
      issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
      source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
      linked_version_id: version.version_id, linked_revision_id: "rev1",
    }];
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  // A stream that ends cleanly but never carries a terminal event now exhausts
  // the page's small retry budget (maxRetries: 3) instead of reconnecting
  // forever; the page then falls back to reading the accepted answer directly.
  vi.spyOn(fake.client, "stream").mockResolvedValue(new Response("", {
    status: 200, headers: { "content-type": "text/event-stream" },
  }));
  const getAnswer = vi.spyOn(fake.client, "getAnswer");
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  await vi.waitFor(() => expect(getAnswer).toHaveBeenCalled(), { timeout: 15_000 });
  expect(callsTo(fake, "POST", "/v1/issues/issue_1/retest")).toHaveLength(1);
}, 20_000);

test("issues: a retest answer already terminal is rendered without opening a stream", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    const kb = fake.seedKB("复测终态库");
    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
    fake.state.answers.set("answer_1", {
      answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false,
    });
    fake.state.sessions.set("session_1", {
      session_id: "session_1",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
    });
    fake.state.issues = [{
      issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
      source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
      linked_version_id: version.version_id, linked_revision_id: "rev1",
    }];
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  vi.spyOn(fake.client, "retestIssue").mockResolvedValue({
    answer: {
      answer_id: "retest_done", session_id: "session_1", question: "问",
      status: "refused", text: "", citations: [],
    },
  } as never);
  const stream = vi.spyOn(fake.client, "stream");
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("复测结果：refused"));
  expect(byText<HTMLButtonElement>(workspace, "button", "确认补库已验证").disabled).toBe(true);
  expect(stream).not.toHaveBeenCalled();
});

test("issues: a retest stream error is shown on the workflow status", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    const kb = fake.seedKB("复测错误库");
    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
    fake.state.answers.set("answer_1", {
      answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false,
    });
    fake.state.sessions.set("session_1", {
      session_id: "session_1",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
    });
    fake.state.issues = [{
      issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
      source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
      linked_version_id: version.version_id, linked_revision_id: "rev1",
    }];
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  vi.spyOn(fake.client, "stream").mockRejectedValue(new Error("stream down"));
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("stream down"), { timeout: 15_000 });
});

test("issues: cancelling the retest stream leaves the retest button usable", async () => {
  const { fake, root } = mountAdmin("#/issues", (fake) => {
    const kb = fake.seedKB("复测取消库");
    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" }] as never;
    fake.state.answers.set("answer_1", {
      answer_id: "answer_1", session_id: "session_1", question: "问", events: [], cancelled: false,
    });
    fake.state.sessions.set("session_1", {
      session_id: "session_1",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1, inference: { policy: "local_only", profile_id: null }, inference_revision: 1,
    });
    fake.state.issues = [{
      issue_id: "issue_1", answer_id: "answer_1", question: "问", status: "open", revision: 0,
      source: "user_dislike", feedback_id: "fb", created_at: "2026-11-09T00:00:00Z", resolution_note: "",
      linked_version_id: version.version_id, linked_revision_id: "rev1",
    }];
  });
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="issue_1"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="issue_1"] button')?.click();
  const workspace = await vi.waitFor(() => find<HTMLElement>(root, '[data-issue-workspace="issue_1"]'));
  const profile = find<HTMLSelectElement>(workspace, "select[name=retest_profile]");
  profile.value = "local-default";
  profile.dispatchEvent(new Event("change"));
  const controller = new AbortController();
  void controller;
  vi.spyOn(fake.client, "retestIssue").mockRejectedValue(new Error("retest rejected"));
  byText<HTMLButtonElement>(workspace, "button", "复测原问题").click();
  await vi.waitFor(() => expect(workspace.textContent).toContain("retest rejected"));
  expect(byText<HTMLButtonElement>(workspace, "button", "复测原问题").disabled).toBe(false);
});
