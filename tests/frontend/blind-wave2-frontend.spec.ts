/**
 * Blind-review Wave 2 Worker E 1-to-1 regression tests covering all 20 frontend
 * and TypeScript SDK defects:
 *   B-P0-06, B-P1-46, B-P1-47, B-P1-48, B-P1-49, B-P1-50, B-P1-51, B-P1-52,
 *   B-P1-53, B-P1-54, B-P2-27, B-P2-29, B-P2-30, B-P2-31, B-P2-32, B-P2-33,
 *   B-P2-34, B-P2-35, B-P2-36, B-P3-03.
 */

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, test, vi } from "vitest";
import {
  createClient,
  QAError,
  subscribeAnswer,
  subscribeJob,
  type Answer,
  type AnswerEventV2,
  type Citation,
  type Client,
  type Job,
  type RetrievalSelection,
  type SourceEvidence,
} from "@qa/client";
import { createPreviewController, describeLocator, mount as mountWidget, type WidgetHandle } from "@qa/widget";
import { autoMount } from "../../WebWidget/src/loader.js";
import { createState, reduce, type WidgetState } from "../../WebWidget/src/state.js";
import { createWidgetView, safeHttpUrl as widgetSafeHttpUrl } from "../../WebWidget/src/view.js";
import { dataTable, row } from "../../WebUI/src/components/data.js";
import { watchJob } from "../../WebUI/src/components/jobs.js";
import { safeHttpUrl as uiSafeHttpUrl } from "../../WebUI/src/components/ui.js";
import { dispose, mount as mountAdminApp, navigate } from "../../WebUI/src/main.js";
import { parseHash } from "../../WebUI/src/state.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";

const handles: WidgetHandle[] = [];

afterEach(() => {
  vi.useRealTimers();
  dispose();
  for (const handle of handles.splice(0)) handle.destroy();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
});

function mountAdminAt(hash: string, client: Client, jobPollMs = 10): HTMLElement {
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mountAdminApp(root, { client, jobPollMs });
  return root;
}

function findButton(scope: ParentNode, label: string): HTMLButtonElement {
  const found = [...scope.querySelectorAll<HTMLButtonElement>("button")].find(
    (btn) => btn.textContent?.trim() === label,
  );
  if (!found) throw new Error(`button not found: ${label}`);
  return found;
}

function citationFixture(overrides: Partial<Citation> = {}): Citation {
  return {
    citation_id: "cit_real_1",
    chunk_id: "chunk_diff_1",
    kb_id: "kb1",
    version_id: "ver1",
    revision_id: "rev1",
    revision_digest: `sha256:${"d".repeat(64)}`,
    content_hash: `sha256:${"c".repeat(64)}`,
    quote: "标准办理时间为 5 个工作日。",
    locator: { kind: "markdown_lines", start_line: 1, end_line: 2 },
    detail_path: "/v1/answers/a1/citations/cit_real_1",
    ...overrides,
  };
}

function evidenceFixture(citation: Citation, ref = 1): SourceEvidence {
  return {
    evidence_id: `ev_${ref}`,
    ref,
    citation,
    kb_name: "测试库",
    document_title: "办事指南",
    selected: true,
    selection_reason: "匹配办理时间",
  };
}

/* ---- B-P0-06: Protocol enforcement & safeHttpUrl ------------------------- */

describe("B-P0-06: protocol restrictions and safeHttpUrl href guard", () => {
  test("createClient rejects non-http(s) base URLs", () => {
    const fakeFetch = vi.fn() as unknown as typeof fetch;
    for (const bad of [
      "javascript:alert(1)//x",
      "data:text/html,<script>alert(1)</script>",
      "file:///etc/passwd",
      "blob:https://example.com/123",
    ]) {
      expect(() => createClient({ baseUrl: bad, fetch: fakeFetch })).toThrow(/http or https/i);
    }
    expect(() => createClient({ baseUrl: "http://api.test", fetch: fakeFetch })).not.toThrow();
    expect(() => createClient({ baseUrl: "https://api.test/prefix", fetch: fakeFetch })).not.toThrow();
  });

  test("loader autoMount rejects javascript:/data:/file: data-api-base", () => {
    for (const bad of ["javascript:alert(1)//x", "data:text/html,hi", "file:///tmp", "not-a-url"]) {
      const script = document.createElement("script");
      script.dataset.apiBase = bad;
      document.body.append(script);
      expect(() => autoMount(script)).toThrow(/data-api-base/);
      expect(document.querySelector("qa-widget")).toBeNull();
      script.remove();
    }
  });

  test("safeHttpUrl blocks unsafe schemes and protocol-relative URLs in both widget and admin", () => {
    for (const fn of [widgetSafeHttpUrl, uiSafeHttpUrl]) {
      expect(fn("https://api.test/v1/doc#c")).toBe("https://api.test/v1/doc#c");
      expect(fn("http://127.0.0.1:8000/v1/doc")).toBe("http://127.0.0.1:8000/v1/doc");
      expect(fn("/v1/answers/a1/citations/c1/document")).toBe("/v1/answers/a1/citations/c1/document");
      expect(fn("#citation")).toBe("#citation");
      expect(fn("javascript:alert(1)")).toBeNull();
      expect(fn("JAVASCRIPT:alert(1)")).toBeNull();
      expect(fn("java\nscript:alert(1)")).toBeNull();
      expect(fn("data:text/html,<svg onload=alert(1)>")).toBeNull();
      expect(fn("file:///etc/passwd")).toBeNull();
      expect(fn("blob:https://example.com/1")).toBeNull();
      expect(fn("//evil.example/x")).toBeNull();
      expect(fn("/\\evil.example/x")).toBeNull();
      expect(fn("")).toBeNull();
    }
  });

  test("WebWidget view never renders unsafe citation hrefs", () => {
    const view = createWidgetView(
      {
        title: "安全测试",
        position: "bottom-right",
        previewAnchors: {
          citationUrl: () => "javascript:alert(1)//x",
          citationMarkdownUrl: () => "javascript:alert(1)//x",
          citationKey: (a, c) => `${a}:${c}`,
        },
      },
      document.body,
    );
    const cit = citationFixture();
    const state = reduce(
      reduce(createState({}), { type: "submit/start", question: "q" }),
      {
        type: "answer/received",
        answer: {
          answer_id: "",
          session_id: "s1",
          question: "q",
          status: "completed",
          text: "答",
          citations: [cit],
        } as Answer,
      },
    );
    view.renderAnswers(state.history, null);
    expect(view.messages.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(view.messages.querySelector("a.qa-citation-location")).toBeNull();
    view.remove();
  });

  test("WebUI content and issues pages block unsafe href values from reading/citation URL builders", async () => {
    const fake = createFakeApi();
    const kb = fake.seedKB("安全库");
    fake.seedDocument(kb.kb_id, "指南文档", "正文内容");
    const contentClient = {
      ...fake.client,
      getDocumentReadingUrl: () => "javascript:alert(1)//doc",
    };
    const contentRoot = mountAdminAt(`#/content?kb=${kb.kb_id}`, contentClient as Client);
    await vi.waitFor(() => expect(contentRoot.textContent).toContain("指南文档"));
    expect(contentRoot.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(contentRoot.querySelector('span[data-control="document-preview"]')?.textContent).toBe("指南文档");

    dispose();
    document.body.replaceChildren();

    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" } as never];
    fake.state.answers.set("ans_orig", {
      answer_id: "ans_orig",
      session_id: "sess_1",
      question: "安全复测",
      events: [],
      cancelled: false,
    });
    fake.state.sessions.set("sess_1", {
      session_id: "sess_1",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1,
      inference: { policy: "local_only", profile_id: "local-default" },
      inference_revision: 1,
    });
    fake.state.issues = [
      {
        issue_id: "iss_xss",
        answer_id: "ans_orig",
        question: "安全复测",
        status: "open",
        revision: 0,
        source: "user_dislike",
        feedback_id: "fb_1",
        created_at: "2026-11-08T00:00:00Z",
        resolution_note: "",
        linked_version_id: version.version_id,
        linked_revision_id: "rev1",
        retest_answer_id: "ans_retest",
      },
    ];
    const issuesClient = {
      ...fake.client,
      getAnswer: async (id: string) =>
        id === "ans_retest"
          ? ({
              answer_id: "ans_retest",
              session_id: "sess_1",
              question: "安全复测",
              status: "completed",
              text: "复测通过",
              citations: [citationFixture()],
            } as Answer)
          : fake.client.getAnswer(id),
      getCitationDocumentUrl: () => "javascript:alert(2)//cite",
    };
    const issuesRoot = mountAdminAt("#/issues", issuesClient as Client);
    await vi.waitFor(() => expect(issuesRoot.querySelector('tr[data-issue-id="iss_xss"]')).not.toBeNull());
    issuesRoot.querySelector<HTMLButtonElement>('tr[data-issue-id="iss_xss"] button')?.click();
    await vi.waitFor(() => expect(issuesRoot.textContent).toContain("复测通过"));
    expect(issuesRoot.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(issuesRoot.textContent).toContain("引用原文链接不可用");
  });
});

/* ---- B-P1-47: Reject empty & dot-segment path params & unsafe ?kb= ------- */

describe("B-P1-47: dot-segment and empty path parameter rejection", () => {
  test("client methods, URL builders and SSE helpers reject '', '.', '..'", async () => {
    const fetchSpy = vi.fn();
    const client = createClient({
      baseUrl: "http://api.test",
      fetch: fetchSpy as unknown as typeof fetch,
    });
    for (const bad of ["", ".", ".."]) {
      await expect(client.getKB(bad)).rejects.toThrow(/invalid path parameter/);
      await expect(client.deleteKB(bad)).rejects.toThrow(/invalid path parameter/);
      expect(() => client.getCitationDocumentUrl(bad, "c1")).toThrow(/invalid path parameter/);
      expect(() => client.getCitationDocumentUrl("a1", bad)).toThrow(/invalid path parameter/);
      expect(() => client.getCitationMarkdownUrl(bad, "c1")).toThrow(/invalid path parameter/);
      expect(() => client.getCitationMarkdownUrl("a1", bad)).toThrow(/invalid path parameter/);
      expect(() => client.getDocumentReadingUrl(bad, "r1")).toThrow(/invalid path parameter/);
      await expect(subscribeAnswer(client, bad, { onEvent: () => undefined })).rejects.toThrow(/invalid path parameter/);
      await expect(subscribeJob(client, bad, { onEvent: () => undefined })).rejects.toThrow(/invalid path parameter/);
    }
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  test("WebUI parseHash rejects '.', '..', '/', '\\' in ?kb=", () => {
    expect(parseHash("#/content?kb=..")).toEqual({ route: "content", kbId: null });
    expect(parseHash("#/content?kb=.")).toEqual({ route: "content", kbId: null });
    expect(parseHash("#/content?kb=%2e%2e")).toEqual({ route: "content", kbId: null });
    expect(parseHash("#/content?kb=a/b")).toEqual({ route: "content", kbId: null });
    expect(parseHash("#/content?kb=a%2Fb")).toEqual({ route: "content", kbId: null });
    expect(parseHash("#/content?kb=a\\b")).toEqual({ route: "content", kbId: null });
    expect(parseHash("#/content?kb=kb_valid_1")).toEqual({ route: "content", kbId: "kb_valid_1" });
  });

  test("W4B-2 (residual on B-P1-47): raw request()/stream() reject percent-encoded dot segments and enforce baseUrl pathname prefix", async () => {
    const fetchSpy = vi.fn(async (url: string) => {
      if (url.endsWith("/events")) {
        return new Response("", {
          status: 200,
          headers: { "content-type": "text/event-stream" },
        });
      }
      return new Response("{}", {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    for (const baseUrl of ["https://api.test/tenant/api", "https://api.test/tenant/api/"]) {
      const client = createClient({
        baseUrl,
        fetch: fetchSpy as unknown as typeof fetch,
      });

      const badPaths = [
        "/.",
        "/..",
        "/%2e/v1/kbs",
        "/%2E/v1/kbs",
        "/.%2e/admin",
        "/%2e./admin",
        "/.%2E/admin",
        "/%2E./admin",
        "/%2e%2e/admin",
        "/%2E%2E/admin",
        "/%2e%2E/admin",
        "/v1/%2e%2e/%2e%2e/admin",
        "/v1/kbs/%2e%2e",
        "/%2e%2e?from=1",
        "/%2e%2e#frag",
        "/v1/.\t./admin",
        "/v1/%2\ne%2e/admin",
      ];

      for (const badPath of badPaths) {
        await expect(client.request("GET", badPath)).rejects.toThrow(/dot segments|base path/i);
        await expect(client.stream(badPath)).rejects.toThrow(/dot segments|base path/i);
      }
      expect(fetchSpy).not.toHaveBeenCalled();

      // Valid paths under the configured prefix (including dots inside file names and query params) succeed.
      await client.request("GET", "/v1/kbs");
      await client.request("GET", "/v1/kbs/doc.v1..draft");
      await client.request("GET", "/v1/kbs?ref=%2e%2e");
      await client.stream("/v1/answers/a1/events");

      expect(fetchSpy.mock.calls.map(([u]) => u)).toEqual([
        "https://api.test/tenant/api/v1/kbs",
        "https://api.test/tenant/api/v1/kbs/doc.v1..draft",
        "https://api.test/tenant/api/v1/kbs?ref=%2e%2e",
        "https://api.test/tenant/api/v1/answers/a1/events",
      ]);
      fetchSpy.mockClear();
    }
  });
});

/* ---- B-P1-46 + B-P2-33 (SSE): clean EOF retry budget & delay listener ---- */

describe("B-P1-46 & B-P2-33 (sse.ts): clean EOF retry count and abort listener cleanup", () => {
  test("clean EOF with maxRetries: 1 executes 1 initial + 1 retry = 2 requests and removes abort listener", async () => {
    vi.useFakeTimers();
    let requests = 0;
    const client = createClient({
      baseUrl: "http://api.test",
      fetch: (async () => {
        requests += 1;
        return new Response("", { status: 200, headers: { "content-type": "text/event-stream" } });
      }) as unknown as typeof fetch,
    });
    const controller = new AbortController();
    const addSpy = vi.spyOn(controller.signal, "addEventListener");
    const removeSpy = vi.spyOn(controller.signal, "removeEventListener");

    const promise = subscribeAnswer(client, "a1", {
      signal: controller.signal,
      onEvent: () => undefined,
      maxRetries: 1,
    });
    await vi.runAllTimersAsync();
    await promise;

    expect(requests).toBe(2);
    const addedAbort = addSpy.mock.calls.filter(([type]) => type === "abort").length;
    const removedAbort = removeSpy.mock.calls.filter(([type]) => type === "abort").length;
    expect(addedAbort).toBeGreaterThanOrEqual(1);
    expect(removedAbort).toBe(addedAbort);
  });
});

/* ---- B-P2-27: client.ask() timeout scaling with wait_seconds ------------- */

describe("B-P2-27: client.ask() scales internal timeout with wait_seconds", () => {
  test("ask waits at least (wait_seconds + 5) * 1000 ms while honoring caller signal", async () => {
    vi.useFakeTimers();
    let capturedSignal: AbortSignal | undefined;
    const client = createClient({
      baseUrl: "http://api.test",
      timeoutMs: 1_000,
      fetch: ((_url: string, init: RequestInit) => {
        capturedSignal = init.signal ?? undefined;
        return new Promise((_resolve, reject) => {
          init.signal?.addEventListener(
            "abort",
            () => reject(new DOMException("aborted", "AbortError")),
            { once: true },
          );
        });
      }) as unknown as typeof fetch,
    });

    const pending = client.ask({ question: "长回答", wait_seconds: 60 }).catch((e: unknown) => e);
    await vi.advanceTimersByTimeAsync(64_000);
    expect(capturedSignal?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(2_000);
    expect(capturedSignal?.aborted).toBe(true);
    const err = await pending;
    expect((err as Error).name).toBe("AbortError");

    // Caller signal still aborts immediately.
    const external = new AbortController();
    const pending2 = client
      .ask({ question: "可中止", wait_seconds: 60 }, { signal: external.signal })
      .catch((e: unknown) => e);
    await vi.advanceTimersByTimeAsync(10);
    external.abort();
    const err2 = await pending2;
    expect((err2 as Error).name).toBe("AbortError");
  });
});

/* ---- B-P1-48: Superseded PATCH resolving cannot unblock send after 409 --- */

describe("B-P1-48: superseded PATCH cannot clear failure guard of latest PATCH", () => {
  test("superseded selection PATCH resolving after latest PATCH 409 still blocks send()", async () => {
    const fake = createFakeApi();
    const kb1 = fake.seedKB("库一");
    const kb2 = fake.seedKB("库二");
    const kb3 = fake.seedKB("库三");
    fake.seedVersion(kb1.kb_id, "published", {}, true);
    fake.seedVersion(kb2.kb_id, "published", {}, true);
    fake.seedVersion(kb3.kb_id, "published", {}, true);
    fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" } as never];

    let resolveFirst!: (value: unknown) => void;
    let patchCount = 0;
    const client = {
      ...fake.client,
      setSessionSelection: vi.fn((sessionId: string, body: unknown) => {
        patchCount += 1;
        if (patchCount === 1) {
          return new Promise((resolve) => {
            resolveFirst = resolve;
          });
        }
        return Promise.reject(new QAError("CONFLICT", "stale revision", 409));
      }),
    };
    const handle = mountWidget({
      client: client as unknown as Client,
      initialSelection: { mode: "explicit", targets: [{ kb_id: kb1.kb_id }] },
    });
    handles.push(handle);
    handle.open();
    const shadow = document.querySelector("qa-widget")!.shadowRoot!;
    const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")!;
    input.value = "第一轮";
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await vi.waitFor(() =>
      expect(fake.calls.filter((c) => c.method === "POST" && /\/answers$/.test(c.path))).toHaveLength(1),
    );

    const p1 = handle.setSelection({ mode: "explicit", targets: [{ kb_id: kb2.kb_id }] });
    const p2 = handle.setSelection({ mode: "explicit", targets: [{ kb_id: kb3.kb_id }] });
    await p2; // Latest generation fails 409 first
    resolveFirst({
      session_id: [...fake.state.sessions.keys()][0],
      selection: { mode: "explicit", targets: [{ kb_id: kb2.kb_id }] },
      scope_revision: 2,
    });
    await p1; // Superseded generation resolves with higher revision afterwards

    input.value = "不应发送";
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("未发送问题"));
    expect(fake.calls.filter((c) => c.method === "POST" && /\/answers$/.test(c.path))).toHaveLength(1);
  });

  test("superseded inference PATCH resolving after latest PATCH 409 still blocks send()", async () => {
    const fake = createFakeApi();
    const kb = fake.seedKB("推理库");
    fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [
      { profile_id: "p1", revision: "r1", policy_default: "local_only" },
      { profile_id: "p2", revision: "r1", policy_default: "local_only" },
      { profile_id: "p3", revision: "r1", policy_default: "local_only" },
    ] as never;

    let resolveFirst!: (value: unknown) => void;
    let patchCount = 0;
    const client = {
      ...fake.client,
      setSessionInference: vi.fn(() => {
        patchCount += 1;
        if (patchCount === 1) {
          return new Promise((resolve) => {
            resolveFirst = resolve;
          });
        }
        return Promise.reject(new QAError("CONFLICT", "inference conflict", 409));
      }),
    };
    const handle = mountWidget({ client: client as unknown as Client });
    handles.push(handle);
    handle.open();
    const shadow = document.querySelector("qa-widget")!.shadowRoot!;
    await vi.waitFor(() =>
      expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("p1"),
    );
    const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")!;
    input.value = "第一问";
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await vi.waitFor(() =>
      expect(fake.calls.filter((c) => c.method === "POST" && /\/answers$/.test(c.path))).toHaveLength(1),
    );

    const select = shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")!;
    select.value = "p2";
    select.dispatchEvent(new Event("change", { bubbles: true }));
    await vi.waitFor(() => expect(patchCount).toBe(1));

    select.value = "p3";
    select.dispatchEvent(new Event("change", { bubbles: true }));
    await vi.waitFor(() => expect(patchCount).toBe(2));
    await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("inference conflict"));

    resolveFirst({
      session_id: [...fake.state.sessions.keys()][0],
      inference: { policy: "local_only", profile_id: "p2" },
      inference_revision: 2,
    });
    await new Promise((r) => setTimeout(r, 20));

    input.value = "不应使用旧配置发送";
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await vi.waitFor(() => expect(shadow.querySelector(".qa-status")?.textContent).toContain("未发送问题"));
    expect(fake.calls.filter((c) => c.method === "POST" && /\/answers$/.test(c.path))).toHaveLength(1);
  });
});

/* ---- B-P1-49 & B-P2-31: citation_id lookup + colon in answer_id ---------- */

describe("B-P1-49 & B-P2-31: citation lookup uses citation_id and tolerates colons in answer_id", () => {
  test("loadCitation and fetchCitationPreview pass citation_id (not chunk_id) even with ':' in answer_id", async () => {
    const fake = createFakeApi();
    const cit = citationFixture({ citation_id: "cit:real:2", chunk_id: "chunk_other_2" });
    const ansId = "urn:answer:42";
    const getCitation = vi.fn(async () => ({
      citation: cit,
      kb_name: "测试库",
      document_title: "办事指南",
      context: {
        status: "mapped",
        windows: [{ start_line: 1, end_line: 1, lines: [{ line: 1, text: cit.quote, cited: true }] }],
      },
    }));
    const client = {
      ...fake.client,
      getHistory: async () => [],
      submitAnswer: async () => ({
        answer: {
          answer_id: ansId,
          session_id: "s1",
          question: "需要多久？",
          status: "completed",
          text: "5 个工作日。",
          answer_mode: "partial",
          answer_points: [
            { point_id: "p1", text: "5 个工作日。", citation_ids: ["chunk_other_2"], status: "verified" },
          ],
          citations: [cit],
          source_evidence: [evidenceFixture(cit, 1)],
        } as Answer,
        handle: null,
      }),
      getCitation,
      getCitationDocumentUrl: (a: string, c: string) =>
        `http://api.test/v1/answers/${encodeURIComponent(a)}/citations/${encodeURIComponent(c)}/document#citation`,
      getCitationMarkdownUrl: (a: string, c: string) =>
        `http://api.test/v1/answers/${encodeURIComponent(a)}/citations/${encodeURIComponent(c)}/document?format=markdown`,
    };
    const handle = mountWidget({
      client: client as unknown as Client,
      showInferenceSelector: false,
      showKnowledgeSelector: false,
    });
    handles.push(handle);
    handle.open();
    const shadow = document.querySelector("qa-widget")!.shadowRoot!;
    const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")!;
    input.value = "需要多久？";
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));

    const detailBtn = await vi.waitFor(() => {
      const btn = shadow.querySelector<HTMLButtonElement>('[data-control="citation"]');
      expect(btn).not.toBeNull();
      return btn!;
    });
    detailBtn.click();
    await vi.waitFor(() => expect(getCitation).toHaveBeenCalledWith(ansId, "cit:real:2", expect.anything()));

    getCitation.mockClear();
    const previewToggle = shadow.querySelector<HTMLButtonElement>('[data-control="citation-preview-open"]')!;
    previewToggle.click();
    await vi.waitFor(() => expect(getCitation).toHaveBeenCalledWith(ansId, "cit:real:2", expect.anything()));
    await vi.waitFor(() =>
      expect(shadow.querySelector(".qa-hover-preview")?.textContent).toContain(cit.quote),
    );
  });
});

/* ---- B-P1-50 & B-P2-32: Preview defensive lines, clamping, dismissal ----- */

describe("B-P1-50 & B-P2-32: preview resilience, coordinate clamping, Escape/close/outside/widget-close", () => {
  test("missing window.lines does not throw and negative anchor coords clamp to >= 12px", async () => {
    vi.useFakeTimers();
    const preview = createPreviewController();
    document.body.append(preview.element);
    const anchor = document.createElement("a");
    anchor.href = "https://api.test/doc";
    anchor.dataset.previewKey = "k1";
    anchor.getBoundingClientRect = () =>
      ({ top: -100, bottom: -80, left: -60, right: -10, width: 50, height: 20, x: -60, y: -100, toJSON: () => ({}) });
    document.body.append(anchor);

    preview.show(anchor, async () => ({
      status: "mapped",
      windows: [{ start_line: 1, end_line: 2 } as never],
    }));
    await vi.advanceTimersByTimeAsync(250);

    expect(preview.element.hidden).toBe(false);
    expect(preview.element.textContent).toContain("没有可显示的上下文");
    expect(Number.parseInt(preview.element.style.top, 10)).toBeGreaterThanOrEqual(12);
    expect(Number.parseInt(preview.element.style.left, 10)).toBeGreaterThanOrEqual(12);
    preview.destroy();
  });

  test("Escape on preview panel hides synchronously and suppresses immediate focusin reopen", async () => {
    vi.useFakeTimers();
    const preview = createPreviewController();
    document.body.append(preview.element);
    const anchor = document.createElement("button");
    anchor.dataset.previewKey = "esc-key";
    document.body.append(anchor);
    const request = vi.fn(async () => ({
      status: "mapped" as const,
      windows: [{ start_line: 1, end_line: 1, lines: [{ line: 1, text: "预览内容", cited: true }] }],
    }));
    anchor.addEventListener("focusin", () => preview.show(anchor, request));

    preview.show(anchor, request);
    await vi.advanceTimersByTimeAsync(250);
    expect(preview.element.hidden).toBe(false);

    // Move focus into the preview's close button, then press Escape.
    const closeBtn = preview.element.querySelector<HTMLButtonElement>(".qa-hover-preview-close")!;
    expect(closeBtn).not.toBeNull();
    closeBtn.focus();
    closeBtn.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));

    // Hidden synchronously without reopening on anchor.focus() -> focusin.
    expect(preview.element.hidden).toBe(true);
    await vi.advanceTimersByTimeAsync(400);
    expect(preview.element.hidden).toBe(true);
    preview.destroy();
  });

  test("close button and click-outside dismiss button-opened preview", async () => {
    vi.useFakeTimers();
    const preview = createPreviewController();
    document.body.append(preview.element);
    const anchor = document.createElement("button");
    anchor.dataset.previewKey = "btn-key";
    const outside = document.createElement("div");
    document.body.append(anchor, outside);

    const request = async () => ({
      status: "mapped" as const,
      windows: [{ start_line: 1, end_line: 1, lines: [{ line: 1, text: "触屏预览", cited: true }] }],
    });

    // Close button dismissal
    preview.show(anchor, request);
    await vi.advanceTimersByTimeAsync(250);
    expect(preview.element.hidden).toBe(false);
    preview.element.querySelector<HTMLButtonElement>(".qa-hover-preview-close")!.click();
    expect(preview.element.hidden).toBe(true);

    // Click-outside dismissal
    preview.show(anchor, request);
    await vi.advanceTimersByTimeAsync(250);
    expect(preview.element.hidden).toBe(false);
    outside.click();
    expect(preview.element.hidden).toBe(true);
    preview.destroy();
  });

  test("WidgetController.close() hides any open preview immediately", async () => {
    const fake = createFakeApi();
    const cit = citationFixture();
    const client = {
      ...fake.client,
      getHistory: async () => [],
      submitAnswer: async () => ({
        answer: {
          answer_id: "ans_close",
          session_id: "s1",
          question: "q",
          status: "completed",
          text: "答",
          citations: [cit],
        } as Answer,
        handle: null,
      }),
      getCitation: async () => ({
        citation: cit,
        kb_name: "库",
        document_title: "文档",
        context: {
          status: "mapped",
          windows: [{ start_line: 1, end_line: 1, lines: [{ line: 1, text: cit.quote, cited: true }] }],
        },
      }),
    };
    const handle = mountWidget({
      client: client as unknown as Client,
      showInferenceSelector: false,
      showKnowledgeSelector: false,
    });
    handles.push(handle);
    handle.open();
    const shadow = document.querySelector("qa-widget")!.shadowRoot!;
    const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")!;
    input.value = "q";
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    const toggle = await vi.waitFor(() => {
      const btn = shadow.querySelector<HTMLButtonElement>('[data-control="citation-preview-open"]');
      expect(btn).not.toBeNull();
      return btn!;
    });
    toggle.click();
    await vi.waitFor(() =>
      expect(shadow.querySelector<HTMLElement>(".qa-hover-preview")?.hidden).toBe(false),
    );
    handle.close();
    expect(shadow.querySelector<HTMLElement>(".qa-hover-preview")?.hidden).toBe(true);
  });

  test("WebUI content page dismisses document preview on Escape", async () => {
    const fake = createFakeApi();
    const kb = fake.seedKB("预览库");
    fake.seedDocument(kb.kb_id, "可关闭预览文档", "第一段内容");
    const root = mountAdminAt(`#/content?kb=${kb.kb_id}`, fake.client);
    const link = await vi.waitFor(() => {
      const el = root.querySelector<HTMLAnchorElement>('[data-control="document-preview"]');
      expect(el).not.toBeNull();
      return el!;
    });
    link.dispatchEvent(new PointerEvent("pointerover", { bubbles: true }));
    const previewEl = await vi.waitFor(() => {
      const el = root.querySelector<HTMLElement>(".qa-hover-preview");
      expect(el?.hidden).toBe(false);
      return el!;
    });
    link.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    expect(previewEl.hidden).toBe(true);
  });
});

/* ---- B-P1-53, B-P2-30, B-P2-36: Widget state & controller invariants ----- */

describe("B-P1-53, B-P2-30 & B-P2-36: state immutability, refusal clearing, history order & no spurious banner", () => {
  test("B-P1-53: terminal history turns ignore late SSE events and missing event.data never throws", () => {
    const started = reduce(
      reduce(createState({}), { type: "submit/start", question: "q" }),
      { type: "submit/accepted", answerId: "a1" },
    );
    // Missing event.data on pending turn never throws TypeError.
    for (const evName of [
      "selection.resolved",
      "inference.bound",
      "citation.ready",
      "answer.delta",
      "retrieval.completed",
      "answer.completed",
      "answer.failed",
      "answer.cancelled",
      "answer.refused",
    ] as const) {
      expect(() =>
        reduce(started, {
          type: "stream/event",
          event: { schema_version: 2, answer_id: "a1", session_id: "s1", seq: 1, event: evName } as AnswerEventV2,
        }),
      ).not.toThrow();
    }

    // Complete a1, then replay late events against terminal history turn.
    const completed = reduce(started, {
      type: "answer/received",
      answer: {
        answer_id: "a1",
        session_id: "s1",
        question: "q",
        status: "completed",
        text: "最终答案",
        citations: [],
      } as Answer,
    });
    for (const late of [
      { event: "citation.ready", data: { citation: citationFixture() } },
      { event: "selection.resolved", data: { result: { targets: [{ kb_id: "kb_x", version_id: "v_x" }] } } },
      { event: "inference.bound", data: { binding: { profile_revision: "r9", roles: [] } } },
      { event: "answer.refused", data: { reason: "no_evidence" } },
      { event: "answer.failed", data: { reason: "INTERNAL_ERROR" } },
    ]) {
      const next = reduce(completed, {
        type: "stream/event",
        event: {
          schema_version: 2,
          answer_id: "a1",
          session_id: "s1",
          seq: 99,
          ...late,
        } as AnswerEventV2,
      });
      expect(next).toBe(completed);
      expect(next.history[0]?.status).toBe("completed");
      expect(next.history[0]?.sentences).toEqual(["最终答案"]);
    }
  });

  test("B-P1-53: answer/received refused snapshot clears streamed sentences, points, sources, citations, coverageNote", () => {
    const cit = citationFixture();
    let state = reduce(
      reduce(createState({}), { type: "submit/start", question: "q" }),
      { type: "submit/accepted", answerId: "a1" },
    );
    state = reduce(state, {
      type: "stream/event",
      event: {
        schema_version: 2,
        answer_id: "a1",
        session_id: "s1",
        seq: 1,
        event: "retrieval.completed",
        data: { hit_count: 1, source_evidence: [evidenceFixture(cit)] },
      } as AnswerEventV2,
    });
    state = reduce(state, {
      type: "stream/event",
      event: {
        schema_version: 2,
        answer_id: "a1",
        session_id: "s1",
        seq: 2,
        event: "answer.delta",
        data: { text: "残留文本", sentence_id: "s1", point_id: "p1", citation_ids: [cit.chunk_id] },
      } as AnswerEventV2,
    });
    const refused = reduce(state, {
      type: "answer/received",
      answer: {
        answer_id: "a1",
        session_id: "s1",
        question: "q",
        status: "refused",
        refusal_reason: "no_evidence",
        text: "",
        citations: [],
        coverage_note: "旧说明",
      } as Answer,
    });
    const turn = refused.history[0]!;
    expect(turn.status).toBe("refused");
    expect(turn.sentences).toEqual([]);
    expect(turn.points).toEqual([]);
    expect(turn.sources).toEqual([]);
    expect(turn.citations).toEqual([]);
    expect(turn.coverageNote).toBe("");
  });

  test("B-P2-30: first-turn session creation does not display misleading inference-updated banner", async () => {
    const fake = createFakeApi();
    const kb = fake.seedKB("首轮库");
    fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [{ profile_id: "p1", revision: "r1", policy_default: "local_only" } as never];
    const handle = mountWidget({ client: fake.client });
    handles.push(handle);
    handle.open();
    const shadow = document.querySelector("qa-widget")!.shadowRoot!;
    await vi.waitFor(() =>
      expect(shadow.querySelector<HTMLSelectElement>("select[name=inference_profile]")?.value).toBe("p1"),
    );
    const input = shadow.querySelector<HTMLTextAreaElement>("textarea.qa-input")!;
    input.value = "第一问";
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    await vi.waitFor(() => expect(shadow.querySelector(".qa-turn")).not.toBeNull());
    expect(shadow.querySelector(".qa-status")?.textContent ?? "").not.toContain("已更新会话推理配置");
  });

  test("B-P2-36: history/loaded preserves server turn order, excel_range trims whitespace, and selection is deep-cloned", async () => {
    // 1. history/loaded order: server [a_old, a_new] + local [a_new, a_local] -> [a_old, a_new, a_local]
    let state: WidgetState = reduce(
      reduce(createState({}), { type: "submit/start", question: "新问题" }),
      { type: "submit/accepted", answerId: "a_new" },
    );
    state = reduce(state, {
      type: "answer/received",
      answer: { answer_id: "a_new", session_id: "s1", question: "新问题", status: "completed", text: "新答", citations: [] } as Answer,
    });
    state = reduce(
      reduce(state, { type: "submit/start", question: "本地问题" }),
      { type: "submit/accepted", answerId: "a_local" },
    );
    state = reduce(state, {
      type: "answer/received",
      answer: { answer_id: "a_local", session_id: "s1", question: "本地问题", status: "completed", text: "本地答", citations: [] } as Answer,
    });
    const merged = reduce(state, {
      type: "history/loaded",
      turns: [
        { answer_id: "a_old", question: "旧问题", answer_text: "旧答", terminal: "completed" },
        { answer_id: "a_new", question: "新问题", answer_text: "服务器旧副本", terminal: "completed" },
      ],
    });
    expect(merged.history.map((t) => t.answerId)).toEqual(["a_old", "a_new", "a_local"]);
    expect(merged.history[1]?.sentences).toEqual(["新答"]);

    // 2. describeLocator trims whitespace in excel_range
    expect(describeLocator({ kind: "excel_range", sheet: "   ", cell_range: "  " })).toBe("Excel 区域");
    expect(describeLocator({ kind: "excel_range", sheet: " Sheet1 ", cell_range: " A1:C5 " })).toBe("Sheet1 · A1:C5");

    // 3. deep-clone selection in createState and setSelection
    const initial: RetrievalSelection = { mode: "explicit", targets: [{ kb_id: "kb_a" }] };
    const created = createState({ initialSelection: initial });
    initial.targets[0]!.kb_id = "mutated";
    initial.targets.push({ kb_id: "injected" });
    expect(created.selection).toEqual({ mode: "explicit", targets: [{ kb_id: "kb_a" }] });

    const fake = createFakeApi();
    const handle = mountWidget({ client: fake.client, showInferenceSelector: false, showKnowledgeSelector: false });
    handles.push(handle);
    const externalSel: RetrievalSelection = { mode: "explicit", targets: [{ kb_id: "kb_1" }] };
    await handle.setSelection(externalSel);
    externalSel.targets[0]!.kb_id = "corrupted";
    expect(handle.getSelection()).toEqual({ mode: "explicit", targets: [{ kb_id: "kb_1" }] });
  });
});

/* ---- B-P1-51: Cursor deduplication in issues.ts and models.ts ------------ */

describe("B-P1-51: repeated next_cursor guard prevents infinite pagination loops", () => {
  test("issues allCatalogItems stops on repeated next_cursor", async () => {
    const fake = createFakeApi();
    fake.state.profiles = [];
    fake.state.answers.set("ans_no_scope", {
      answer_id: "ans_no_scope",
      session_id: "sess_none",
      question: "无范围问题",
      events: [],
      cancelled: false,
    });
    fake.state.issues = [
      {
        issue_id: "iss_loop",
        answer_id: "ans_no_scope",
        question: "无范围问题",
        status: "open",
        revision: 0,
        source: "refused_answer",
        created_at: "2026-11-08T00:00:00Z",
        resolution_note: "",
      },
    ];
    let catalogCalls = 0;
    const client = {
      ...fake.client,
      getAnswer: async () =>
        ({
          answer_id: "ans_no_scope",
          session_id: "sess_none",
          question: "无范围问题",
          status: "refused",
          text: "",
          citations: [],
        } as Answer),
      getKnowledgeCatalog: vi.fn(async () => {
        catalogCalls += 1;
        return {
          items: [{ kb_id: `kb_${catalogCalls}`, name: `库 ${catalogCalls}` }],
          next_cursor: "stuck_cursor",
        };
      }),
    };
    const root = mountAdminAt("#/issues", client as unknown as Client);
    await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="iss_loop"]')).not.toBeNull());
    root.querySelector<HTMLButtonElement>('tr[data-issue-id="iss_loop"] button')?.click();
    await vi.waitFor(() => expect(root.querySelector('[data-issue-workspace="iss_loop"]')).not.toBeNull());
    expect(catalogCalls).toBe(2);
  });

  test("models refreshModels stops on repeated next_cursor", async () => {
    const fake = createFakeApi();
    let listCalls = 0;
    const client = {
      ...fake.client,
      modelCapabilities: async () => ({ mode: "operational", runtimes: [] }),
      listRuntimes: async () => [],
      listProfiles: async () => ({ items: [], next_cursor: null }),
      listModels: vi.fn(async () => {
        listCalls += 1;
        return {
          items: [
            {
              model_id: `m_${listCalls}`,
              exact_tag: `tag:${listCalls}`,
              runtime_target_id: "ollama",
            },
          ],
          next_cursor: "same_cursor",
        };
      }),
    };
    const root = mountAdminAt("#/models", client as unknown as Client);
    await vi.waitFor(() => expect(root.textContent).toContain("tag:2"));
    expect(listCalls).toBe(2);
  });
});

/* ---- B-P1-52 & B-P2-33 (jobs.ts): resume polling, superseded card & sleep */

describe("B-P1-52 & B-P2-33 (jobs.ts): resume restarts polling, disables superseded parent & cleans abort listeners", () => {
  test("same-ID non-terminal resume() restarts polling until terminal and fires onTerminal", async () => {
    let state: Job["state"] = "outcome_unknown";
    let pollCount = 0;
    const client = {
      getJob: vi.fn(async () => {
        pollCount += 1;
        if (state === "running" && pollCount >= 3) state = "succeeded";
        return {
          job_id: "job_same",
          kind: "model_install",
          state,
          progress: state === "succeeded" ? 1 : 0.5,
          revision: pollCount,
          created_at: "2026-11-08T00:00:00Z",
        } as Job;
      }),
      jobEvents: vi.fn(async () => []),
      resumeJob: vi.fn(async () => {
        state = "running";
        return {
          job_id: "job_same",
          kind: "model_install",
          state: "running",
          progress: 0.5,
          revision: 2,
          created_at: "2026-11-08T00:00:00Z",
        } as Job;
      }),
    } as unknown as Client;

    const onTerminal = vi.fn();
    const ac = new AbortController();
    const card = watchJob(client, "job_same", {
      title: "模型安装",
      signal: ac.signal,
      pollMs: 10,
      onTerminal,
    });
    document.body.append(card.element);
    await vi.waitFor(() => expect(card.element.dataset.state).toBe("outcome_unknown"));
    expect(onTerminal).toHaveBeenCalledTimes(1);

    findButton(card.element, "继续安装任务").click();
    await vi.waitFor(() => expect(card.element.dataset.state).toBe("succeeded"));
    expect(onTerminal).toHaveBeenCalledTimes(2);
    expect(onTerminal.mock.lastCall?.[0]?.state).toBe("succeeded");
    ac.abort();
  });

  test("replacement-ID resume() clears parent actions, updates summary to cancelled, and prevents duplicate triggers", async () => {
    const client = {
      getJob: vi.fn(async (id: string) => ({
        job_id: id,
        kind: "model_install",
        state: id === "job_old" ? "outcome_unknown" : "succeeded",
        progress: id === "job_old" ? 0.3 : 1,
        revision: 1,
        created_at: "2026-11-08T00:00:00Z",
      })) as unknown as Client["getJob"],
      jobEvents: vi.fn(async () => []),
      resumeJob: vi.fn(async () => ({
        job_id: "job_new",
        kind: "model_install",
        state: "queued",
        progress: 0,
        revision: 1,
        created_at: "2026-11-08T00:00:00Z",
      })) as unknown as Client["resumeJob"],
    } as unknown as Client;

    const ac = new AbortController();
    const card = watchJob(client, "job_old", { title: "模型安装", signal: ac.signal, pollMs: 10 });
    document.body.append(card.element);
    await vi.waitFor(() => expect(card.element.dataset.state).toBe("outcome_unknown"));

    findButton(card.element, "继续安装任务").click();
    await vi.waitFor(() => expect(card.element.dataset.state).toBe("cancelled"));
    expect(card.element.querySelector(".job-summary")?.textContent).toContain("已取消");
    expect(card.element.querySelector(".job-summary")?.textContent).not.toContain("结果未知");
    // Parent card's toolbar has no remaining "继续安装任务" button.
    const parentButtons = [...card.element.children]
      .filter((el) => !el.classList.contains("job-replacement"))
      .flatMap((el) => [...el.querySelectorAll("button")]);
    expect(parentButtons).toHaveLength(0);
    await vi.waitFor(() =>
      expect(card.element.querySelector<HTMLElement>(".job-replacement article.job")?.dataset.state).toBe("succeeded"),
    );
    ac.abort();
  });

  test("B-P2-33 (jobs.ts): sleep and waitForRetry clean up abort listeners and return immediately when aborted", async () => {
    const ac = new AbortController();
    const addSpy = vi.spyOn(ac.signal, "addEventListener");
    const removeSpy = vi.spyOn(ac.signal, "removeEventListener");

    let calls = 0;
    const client = {
      getJob: vi.fn(async () => {
        calls += 1;
        if (calls === 1) throw new Error("temporary network glitch");
        if (calls === 2) {
          return {
            job_id: "job_clean",
            kind: "import",
            state: "running",
            progress: 0.5,
            revision: 1,
            created_at: "2026-11-08T00:00:00Z",
          } as Job;
        }
        return {
          job_id: "job_clean",
          kind: "import",
          state: "succeeded",
          progress: 1,
          revision: 2,
          created_at: "2026-11-08T00:00:00Z",
        } as Job;
      }),
      jobEvents: vi.fn(async () => []),
    } as unknown as Client;

    const card = watchJob(client, "job_clean", { title: "清理测试", signal: ac.signal, pollMs: 5 });
    document.body.append(card.element);
    const retryBtn = await vi.waitFor(() => findButton(card.element, "重新获取状态"));
    retryBtn.click();
    expect(await card.finished).toMatchObject({ state: "succeeded" });

    // Both waitForRetry and sleep registered and removed their abort listeners.
    const addedAbort = addSpy.mock.calls.filter(([t]) => t === "abort").length;
    const removedAbort = removeSpy.mock.calls.filter(([t]) => t === "abort").length;
    expect(addedAbort).toBe(2);
    expect(removedAbort).toBe(2);
  });
});

/* ---- B-P1-54: streamRetest error retention & missing retestAnswerId ------ */

describe("B-P1-54: issues retest preserves SSE error status and keeps answerSlot in workflow", () => {
  function setupRetestIssue(fake: FakeApi): { versionId: string } {
    const kb = fake.seedKB("复测库");
    const version = fake.seedVersion(kb.kb_id, "published", {}, true);
    fake.state.profiles = [{ profile_id: "local-default", revision: "r1", policy_default: "local_only" } as never];
    fake.state.answers.set("ans_1", {
      answer_id: "ans_1",
      session_id: "sess_1",
      question: "复测问题",
      events: [],
      cancelled: false,
    });
    fake.state.sessions.set("sess_1", {
      session_id: "sess_1",
      selection: { mode: "explicit", targets: [{ kb_id: kb.kb_id, version_id: version.version_id }] },
      scope_revision: 1,
      inference: { policy: "local_only", profile_id: "local-default" },
      inference_revision: 1,
    });
    fake.state.issues = [
      {
        issue_id: "iss_retest",
        answer_id: "ans_1",
        question: "复测问题",
        status: "open",
        revision: 0,
        source: "user_dislike",
        created_at: "2026-11-08T00:00:00Z",
        resolution_note: "",
        linked_version_id: version.version_id,
        linked_revision_id: "rev_1",
      },
    ];
    return { versionId: version.version_id };
  }

  test("SSE error in streamRetest is NOT wiped by attempt()", async () => {
    const fake = createFakeApi();
    setupRetestIssue(fake);
    const client = {
      ...fake.client,
      retestIssue: async () => ({ handle: { answer_id: "retest_err_1" }, answer: null }),
      stream: async () => {
        throw new QAError("NOT_FOUND", "stream missing on host", 404);
      },
      getAnswer: async (id: string) =>
        id === "retest_err_1"
          ? Promise.reject(new QAError("NOT_FOUND", "gone", 404))
          : fake.client.getAnswer(id),
    };
    const root = mountAdminAt("#/issues", client as unknown as Client);
    await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="iss_retest"]')).not.toBeNull());
    root.querySelector<HTMLButtonElement>('tr[data-issue-id="iss_retest"] button')?.click();
    const workspace = await vi.waitFor(() => {
      const ws = root.querySelector<HTMLElement>('[data-issue-workspace="iss_retest"]');
      expect(ws).not.toBeNull();
      return ws!;
    });
    const select = workspace.querySelector<HTMLSelectElement>("select[name=retest_profile]")!;
    select.value = "local-default";
    select.dispatchEvent(new Event("change"));
    findButton(workspace, "复测原问题").click();

    await vi.waitFor(() =>
      expect(workspace.querySelector('[data-role="workflow-status"]')?.textContent).toContain("stream missing on host"),
    );
  });

  test("missing retestAnswerId reports in workflowStatus without reparenting answerSlot", async () => {
    const fake = createFakeApi();
    setupRetestIssue(fake);
    let call = 0;
    const client = {
      ...fake.client,
      retestIssue: async () => {
        call += 1;
        if (call === 1) return { handle: null, answer: null };
        return {
          handle: null,
          answer: {
            answer_id: "retest_ok_2",
            session_id: "sess_1",
            question: "复测问题",
            status: "completed",
            text: "第二次复测成功",
            citations: [],
          },
        };
      },
    };
    const root = mountAdminAt("#/issues", client as unknown as Client);
    await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="iss_retest"]')).not.toBeNull());
    root.querySelector<HTMLButtonElement>('tr[data-issue-id="iss_retest"] button')?.click();
    const workspace = await vi.waitFor(() => {
      const ws = root.querySelector<HTMLElement>('[data-issue-workspace="iss_retest"]');
      expect(ws).not.toBeNull();
      return ws!;
    });
    const select = workspace.querySelector<HTMLSelectElement>("select[name=retest_profile]")!;
    select.value = "local-default";
    select.dispatchEvent(new Event("change"));

    findButton(workspace, "复测原问题").click();
    await vi.waitFor(() =>
      expect(workspace.querySelector('[data-role="workflow-status"]')?.textContent).toContain("服务端没有返回复测回答 ID"),
    );
    // Retrying must still render into answerSlot inside .issue-workflow!
    findButton(workspace, "复测原问题").click();
    await vi.waitFor(() =>
      expect(workspace.querySelector(".issue-workflow")?.textContent).toContain("第二次复测成功"),
    );
  });
});

/* ---- B-P2-29: Load-more double click, DataTable.appendRows & openDocument */

describe("B-P2-29: DataTable placeholder strip, load-more dedup & openDocument race", () => {
  test("DataTable.appendRows strips .empty placeholder rows before appending real rows", () => {
    const tbl = dataTable("测试表", ["列1", "列2"]);
    tbl.setRows([], "暂无内容");
    expect(tbl.element.querySelectorAll("tbody td.empty")).toHaveLength(1);
    tbl.appendRows([]);
    expect(tbl.element.querySelectorAll("tbody td.empty")).toHaveLength(1);
    tbl.appendRows([row(["A", "B"])]);
    expect(tbl.element.querySelectorAll("tbody td.empty")).toHaveLength(0);
    expect(tbl.element.querySelectorAll("tbody tr")).toHaveLength(1);
  });

  test("double-clicking '加载更多' in content documents/QA and knowledge sends only one request and strips empty placeholder", async () => {
    const fake = createFakeApi();
    const kb = fake.seedKB("分页库");
    let releaseDocPage2!: () => void;
    let docCalls = 0;
    let releaseQaPage2!: () => void;
    let qaCalls = 0;
    const contentClient = {
      ...fake.client,
      listDocuments: vi.fn(async (_kbId: string, query?: { cursor?: string }) => {
        docCalls += 1;
        if (!query?.cursor) {
          // Page 1 has only qa_pair (filtered out) -> empty placeholder shown, but next_cursor exists.
          return {
            items: [{ document_id: "qa_doc", kb_id: kb.kb_id, title: "QA", content_kind: "qa_pair", latest_revision_id: "r1", updated_at: "2026-11-08T00:00:00Z" }],
            next_cursor: "doc_c2",
          };
        }
        await new Promise<void>((r) => {
          releaseDocPage2 = r;
        });
        return {
          items: [{ document_id: "real_doc", kb_id: kb.kb_id, title: "真实文档", content_kind: "document", latest_revision_id: "r2", updated_at: "2026-11-08T00:00:00Z" }],
          next_cursor: null,
        };
      }),
      listQA: vi.fn(async (_kbId: string, query?: { cursor?: string }) => {
        qaCalls += 1;
        if (!query?.cursor) {
          return {
            items: [{ qa_id: "q1", kb_id: kb.kb_id, question: "问1", answer: "答1", revision_id: "r1", updated_at: "2026-11-08T00:00:00Z" }],
            next_cursor: "qa_c2",
          };
        }
        await new Promise<void>((r) => {
          releaseQaPage2 = r;
        });
        return {
          items: [{ qa_id: "q2", kb_id: kb.kb_id, question: "问2", answer: "答2", revision_id: "r2", updated_at: "2026-11-08T00:00:00Z" }],
          next_cursor: null,
        };
      }),
    };
    const root = mountAdminAt(`#/content?kb=${kb.kb_id}`, contentClient as unknown as Client);
    const moreButtons = await vi.waitFor(() => {
      const btns = [...root.querySelectorAll<HTMLButtonElement>("button")].filter(
        (b) => b.textContent?.trim() === "加载更多" && !b.hidden,
      );
      expect(btns).toHaveLength(2);
      return btns;
    });
    moreButtons[0]!.click();
    moreButtons[0]!.click();
    expect(moreButtons[0]!.disabled).toBe(true);
    moreButtons[1]!.click();
    moreButtons[1]!.click();
    expect(moreButtons[1]!.disabled).toBe(true);
    await vi.waitFor(() => {
      expect(releaseDocPage2).toBeDefined();
      expect(releaseQaPage2).toBeDefined();
    });
    releaseDocPage2();
    releaseQaPage2();
    await vi.waitFor(() => expect(root.textContent).toContain("真实文档"));
    await vi.waitFor(() => expect(root.textContent).toContain("问2"));
    expect(docCalls).toBe(2);
    expect(qaCalls).toBe(2);
    // Empty placeholder row in documents table was stripped before appending real_doc!
    const docTable = root.querySelectorAll("table")[0]!;
    expect(docTable.querySelector("td.empty")).toBeNull();
    expect(docTable.querySelectorAll("tbody tr")).toHaveLength(1);

    // Knowledge page double-click guard
    dispose();
    document.body.replaceChildren();
    let releaseKbPage2!: () => void;
    let kbCalls = 0;
    const kbClient = {
      ...fake.client,
      listKBs: vi.fn(async (query?: { cursor?: string }) => {
        kbCalls += 1;
        if (!query?.cursor) return { items: [kb], next_cursor: "kb_c2" };
        await new Promise<void>((r) => {
          releaseKbPage2 = r;
        });
        return { items: [{ ...kb, kb_id: "kb_page2", name: "第二页库" }], next_cursor: null };
      }),
    };
    const kbRoot = mountAdminAt("#/knowledge", kbClient as unknown as Client);
    const kbMore = await vi.waitFor(() => {
      const btn = findButton(kbRoot, "加载更多");
      expect(btn.hidden).toBe(false);
      return btn;
    });
    kbMore.click();
    kbMore.click();
    expect(kbMore.disabled).toBe(true);
    await vi.waitFor(() => expect(releaseKbPage2).toBeDefined());
    releaseKbPage2();
    await vi.waitFor(() => expect(kbRoot.textContent).toContain("第二页库"));
    expect(kbCalls).toBe(2);
  });

  test("openDocument slow first response cannot overwrite faster second document editor", async () => {
    const fake = createFakeApi();
    const kb = fake.seedKB("竞态文档库");
    const docA = fake.seedDocument(kb.kb_id, "慢文档 A", "内容 A");
    const docB = fake.seedDocument(kb.kb_id, "快文档 B", "内容 B");
    let releaseA!: () => void;
    const origGetDoc = fake.client.getDocument.bind(fake.client);
    const client = {
      ...fake.client,
      getDocument: vi.fn(async (id: string, rev?: string, opts?: unknown) => {
        if (id === docA.document_id) {
          await new Promise<void>((r) => {
            releaseA = r;
          });
        }
        return origGetDoc(id, rev, opts as never);
      }),
    };
    const root = mountAdminAt(`#/content?kb=${kb.kb_id}`, client as unknown as Client);
    await vi.waitFor(() => {
      expect(root.querySelector(`tr[data-document-id="${docA.document_id}"]`)).not.toBeNull();
      expect(root.querySelector(`tr[data-document-id="${docB.document_id}"]`)).not.toBeNull();
    });
    root.querySelector<HTMLButtonElement>(`tr[data-document-id="${docA.document_id}"] button`)!.click();
    await vi.waitFor(() => expect(releaseA).toBeDefined());
    root.querySelector<HTMLButtonElement>(`tr[data-document-id="${docB.document_id}"] button`)!.click();
    await vi.waitFor(() => expect(root.querySelector(".detail h3")?.textContent).toContain("快文档 B"));
    releaseA();
    await new Promise((r) => setTimeout(r, 30));
    expect(root.querySelector(".detail h3")?.textContent).toContain("快文档 B");
  });
});

/* ---- B-P2-34: imports.ts stale resolve guard & fieldset > legend --------- */

describe("B-P2-34: imports conflict legend inside fieldset and abort before POST when strategy changes during getKB", () => {
  test("legend is first child of fieldset and switching strategy during getKB prevents resolveImportConflicts POST", async () => {
    const fake = createFakeApi();
    const kb = fake.seedKB("冲突库");
    fake.state.sources.set("src_1", {
      source_id: "src_1",
      kb_id: kb.kb_id,
      kind: "upload",
      display_name: "上传源",
      revision: "r1",
    });
    let releaseGetKB!: () => void;
    let getKbCalls = 0;
    const resolveSpy = vi.fn();
    const origGetKB = fake.client.getKB.bind(fake.client);
    const client = {
      ...fake.client,
      getKB: vi.fn(async (id: string, opts?: unknown) => {
        getKbCalls += 1;
        // 1st call is kbContext; 2nd call is inside runResolve
        if (getKbCalls === 2) {
          await new Promise<void>((r) => {
            releaseGetKB = r;
          });
        }
        return origGetKB(id, opts as never);
      }),
      previewImport: async () => ({
        preview_id: "prev_1",
        kb_id: kb.kb_id,
        preview_hash: "ph_1",
        added: [],
        modified: ["doc.md"],
        removed: [],
        conflicts: ["doc.md"],
        conflict_details: [
          {
            source_id: "src_1",
            relative_path: "doc.md",
            document_id: "d1",
            source_baseline_revision_id: "r1",
            manual_revision_id: "r2",
            source_baseline_digest: `sha256:${"a".repeat(64)}`,
            incoming_source_digest: `sha256:${"b".repeat(64)}`,
          },
        ],
      }),
      resolveImportConflicts: resolveSpy,
    };
    const root = mountAdminAt(`#/imports?kb=${kb.kb_id}`, client as unknown as Client);
    await vi.waitFor(() => expect(root.textContent).toContain("上传源"));
    findButton(root, "生成导入预览").click();
    const fieldset = await vi.waitFor(() => {
      const fs = root.querySelector<HTMLFieldSetElement>("fieldset.conflict-choice");
      expect(fs).not.toBeNull();
      return fs!;
    });
    expect(fieldset.firstElementChild?.tagName).toBe("LEGEND");
    expect(fieldset.firstElementChild?.textContent).toBe("doc.md");

    // Pick keep_manual and click resolve -> blocks on getKB
    fieldset.querySelector<HTMLInputElement>('input[value="keep_manual"]')!.click();
    findButton(root, "生成冲突解决记录").click();
    await vi.waitFor(() => expect(releaseGetKB).toBeDefined());

    // Switch strategy BEFORE getKB resolves!
    fieldset.querySelector<HTMLInputElement>('input[value="use_source"]')!.click();
    releaseGetKB();
    await new Promise((r) => setTimeout(r, 30));

    expect(resolveSpy).not.toHaveBeenCalled();
  });
});

/* ---- B-P2-35: models.ts capability abort & dedicated profileEditor status */

describe("B-P2-35: models page aborts modelCapabilities on leave and gives profileEditor its own StatusArea", () => {
  test("navigating away while modelCapabilities is pending passes signal and skips follow-up refreshes", async () => {
    const fake = createFakeApi();
    let capSignal: AbortSignal | undefined;
    let releaseCaps!: () => void;
    const listRuntimes = vi.fn(async () => []);
    const listModels = vi.fn(async () => ({ items: [], next_cursor: null }));
    const listProfiles = vi.fn(async () => ({ items: [], next_cursor: null }));
    const client = {
      ...fake.client,
      modelCapabilities: vi.fn(async (opts?: { signal?: AbortSignal }) => {
        capSignal = opts?.signal;
        await new Promise<void>((r) => {
          releaseCaps = r;
        });
        return { mode: "operational", runtimes: [] };
      }),
      listRuntimes,
      listModels,
      listProfiles,
    };
    mountAdminAt("#/models", client as unknown as Client);
    await vi.waitFor(() => expect(releaseCaps).toBeDefined());
    expect(capSignal).toBeDefined();
    expect(capSignal?.aborted).toBe(false);

    navigate("knowledge");
    expect(capSignal?.aborted).toBe(true);
    releaseCaps();
    await new Promise((r) => setTimeout(r, 30));

    expect(listRuntimes).not.toHaveBeenCalled();
    expect(listModels).not.toHaveBeenCalled();
    expect(listProfiles).not.toHaveBeenCalled();
  });

  test("profileEditor keeps its own StatusArea inside the fieldset without detaching profileStatus", async () => {
    const fake = createFakeApi();
    const root = mountAdminAt("#/models", fake.client);
    const editor = await vi.waitFor(() => {
      const fs = [...root.querySelectorAll<HTMLFieldSetElement>("fieldset")].find(
        (el) => el.querySelector("legend")?.textContent === "编辑推理配置",
      );
      expect(fs).not.toBeNull();
      return fs!;
    });
    const statusesInEditor = editor.querySelectorAll(".status");
    // profileEditorStatus + profileActionStatus both live inside profileEditor
    expect(statusesInEditor.length).toBe(2);
    // And modelsSection still has its own profileStatus before profileTable
    const modelsSection = editor.closest("section")!;
    const directStatuses = [...modelsSection.children].filter((el) => el.classList.contains("status"));
    expect(directStatuses.length).toBe(2); // modelStatus + profileStatus
  });
});

/* ---- B-P3-03: WebWidget responsive styles.css rules ---------------------- */

describe("B-P3-03: WebWidget CSS prevents short-landscape clipping and narrow-screen composer overflow", () => {
  test("styles.css uses min(280px, calc(100dvh - 108px)) on .qa-panel and min-width: 0 + flex-wrap on composer", () => {
    const repoRoot = process.env.QA_REPO_ROOT ?? process.cwd();
    const css = readFileSync(resolve(repoRoot, "WebWidget/src/styles.css"), "utf8");
    const panelBlock = css.match(/\.qa-panel\s*\{[^}]+\}/)?.[0] ?? "";
    const composerBlock = css.match(/\.qa-composer\s*\{[^}]+\}/)?.[0] ?? "";
    const inputBlock = css.match(/\.qa-input\s*\{[^}]+\}/)?.[0] ?? "";

    expect(panelBlock).toContain("min-height: min(280px, calc(100dvh - 108px))");
    expect(composerBlock).toContain("flex-wrap: wrap");
    expect(inputBlock).toContain("min-width: 0");
  });
});
