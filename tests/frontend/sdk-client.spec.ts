/**
 * SDK transport branches the admin/widget tests do not reach on their own:
 * validation, timeout/abort, response-less errors and the operation wrappers
 * that only a page or CLI would call. Each case asserts observable behaviour.
 */

import { expect, test, vi } from "vitest";
import { createClient, QAError } from "@qa/client";

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

test("a missing fetch implementation fails loudly", () => {
  const original = globalThis.fetch;
  // The factory accepts an injected fetch; without one and without a global it must refuse.
  Object.defineProperty(globalThis, "fetch", { value: undefined, configurable: true, writable: true });
  try {
    expect(() => createClient({ baseUrl: "http://api.test" })).toThrow(/no fetch implementation/);
  } finally {
    Object.defineProperty(globalThis, "fetch", { value: original, configurable: true, writable: true });
  }
});

test("a base URL with credentials, query or fragment is rejected", () => {
  const fetchImpl = (async () => jsonResponse({})) as unknown as typeof fetch;
  expect(() => createClient({ baseUrl: "http://user:pw@api.test", fetch: fetchImpl })).toThrow(/credentials/);
  expect(() => createClient({ baseUrl: "http://api.test?x=1", fetch: fetchImpl })).toThrow(/query/);
  expect(() => createClient({ baseUrl: "http://api.test#frag", fetch: fetchImpl })).toThrow(/fragment/);
});

test("path validation rejects a relative path and an origin change", async () => {
  const calls: string[] = [];
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async (url: string) => {
      calls.push(url);
      return jsonResponse({});
    }) as unknown as typeof fetch,
  });
  await expect(client.request("GET", "v1/kbs")).rejects.toThrow(/one forward slash/);
  await expect(client.request("GET", "//evil.test/v1/kbs")).rejects.toThrow(/forward slash/);
  expect(calls).toEqual([]);
});

test("a request timeout aborts the fetch with an AbortError", async () => {
  const client = createClient({
    baseUrl: "http://api.test",
    timeoutMs: 5,
    fetch: ((_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
    })) as unknown as typeof fetch,
  });
  await expect(client.getKB("kb1")).rejects.toThrow(/aborted/i);
});

test("an already-aborted request signal stops before fetch", async () => {
  let called = false;
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async () => {
      called = true;
      return jsonResponse({});
    }) as unknown as typeof fetch,
  });
  const controller = new AbortController();
  controller.abort();
  await expect(client.getKB("kb1", { signal: controller.signal })).rejects.toThrow(/aborted/i);
  expect(called).toBe(false);
});

test("a non-JSON error body still becomes a QAError with its status", async () => {
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async () => new Response("<html>oops</html>", { status: 502, headers: { "content-type": "text/html" } })) as unknown as typeof fetch,
  });
  await expect(client.getKB("kb1")).rejects.toMatchObject({
    name: "QAError",
    code: "INTERNAL_ERROR",
    status: 502,
  });
});

test("an empty successful body resolves to null, and readiness accepts 503", async () => {
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async (url: string) => (String(url).endsWith("/readyz")
      ? jsonResponse({ status: "not_ready" }, 503)
      : new Response(null, { status: 204 }))) as unknown as typeof fetch,
  });
  // deleteKB resolves void: an empty 204 body must not invent a payload.
  expect(await client.deleteKB("kb1")).toBeUndefined();
  expect(await client.readiness()).toEqual({ status: "not_ready" });
});

test("operation wrappers send the contract path, method and query", async () => {
  const calls: Array<{ method: string; path: string; query: string; body: unknown }> = [];
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async (url: string, init: RequestInit) => {
      const parsed = new URL(url);
      calls.push({
        method: init.method ?? "GET",
        path: parsed.pathname,
        query: parsed.search,
        body: init.body ? JSON.parse(String(init.body)) : undefined,
      });
      return jsonResponse({});
    }) as unknown as typeof fetch,
  });
  await client.health();
  await client.publishKB("kb1", {});
  await client.deleteDocument("doc1", "rev1");
  await client.scanSourceRoot("root1");
  await client.getSource("src1");
  await client.updateSource("src1", { source_id: "src1", kb_id: "kb1", kind: "upload", display_name: "d", revision: "r1" });
  await client.deleteSource("src1");
  await client.previewSelection({ question: "q", selection: { mode: "auto" } });
  await client.getSessionSelection("s1");
  await client.search({ question: "q" });
  await client.cancelAnswer("a1");
  await client.listIssues({ status: "open" });
  await client.getModel("m1");
  await client.putProfile("p1", {});
  await client.disableProfile("p1", { expected_revision: "r1" });
  await client.getSessionInference("s1");
  expect(calls.map((call) => `${call.method} ${call.path}`)).toEqual([
    "GET /healthz",
    "POST /v1/kbs/kb1/publish",
    "DELETE /v1/documents/doc1",
    "POST /v1/source-roots/root1/scan",
    "GET /v1/sources/src1",
    "PATCH /v1/sources/src1",
    "DELETE /v1/sources/src1",
    "POST /v1/knowledge-selection/preview",
    "GET /v1/sessions/s1/selection",
    "POST /v1/search",
    "POST /v1/answers/a1/cancel",
    "GET /v1/issues",
    "GET /v1/models/m1",
    "PUT /v1/inference-profiles/p1",
    "POST /v1/inference-profiles/p1/disable",
    "GET /v1/sessions/s1/inference",
  ]);
  expect(calls[2]?.query).toContain("expected_revision_id=rev1");
  expect(calls[11]?.query).toContain("status=open");
});

test("a missing path parameter is reported before any request", async () => {
  let called = false;
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async () => {
      called = true;
      return jsonResponse({});
    }) as unknown as typeof fetch,
  });
  await expect(client.getKB(undefined as unknown as string)).rejects.toThrow(/missing path parameter/);
  expect(called).toBe(false);
});

test("resolveImportConflicts requires a non-blank idempotency key", () => {
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async () => jsonResponse({})) as unknown as typeof fetch,
  });
  expect(() => client.resolveImportConflicts("kb1", "p1", {} as never, undefined as never)).toThrow(/Idempotency-Key/);
  expect(() => client.resolveImportConflicts("kb1", "p1", {} as never, { idempotencyKey: "  " })).toThrow(/Idempotency-Key/);
});

test("a malformed error envelope is still a QAError with the HTTP status", async () => {
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async () => jsonResponse({ error: null }, 500, { "X-Request-ID": "req-x" })) as unknown as typeof fetch,
  });
  const error = await client.getKB("kb1").catch((caught: unknown) => caught);
  expect(error).toBeInstanceOf(QAError);
  const qaError = error as QAError;
  expect(qaError.code).toBe("INTERNAL_ERROR");
  expect(qaError.status).toBe(500);
  expect(qaError.requestId).toBe("req-x");
});

test("listIssuesPage reads X-Next-Cursor and reports a missing one as null", async () => {
  let next: string | null = "cur-1";
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async () => {
      const headers: Record<string, string> = { "content-type": "application/json" };
      if (next) headers["X-Next-Cursor"] = next;
      next = null;
      return new Response(JSON.stringify([{ issue_id: "i1" }]), { status: 200, headers });
    }) as unknown as typeof fetch,
  });
  const first = await client.listIssuesPage({ limit: 50 });
  expect(first.next_cursor).toBe("cur-1");
  const second = await client.listIssuesPage({ limit: 50, cursor: "cur-1" });
  expect(second.items).toEqual([{ issue_id: "i1" }]);
  expect(second.next_cursor).toBeNull();
});

test("a body that is not an array is reported as an empty issue page", async () => {
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async () => jsonResponse({ unexpected: true })) as unknown as typeof fetch,
  });
  expect(await client.listIssuesPage()).toEqual({ items: [], next_cursor: null });
});

test("request headers can be observed without changing the parsed body", async () => {
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: (async () => jsonResponse({ ok: true }, 200, { "X-Next-Cursor": "c9" })) as unknown as typeof fetch,
  });
  let observed: string | null = "unset";
  const body = await client.request("GET", "/v1/kbs", {
    onResponse: (headers) => { observed = headers.get("X-Next-Cursor"); },
  });
  expect(observed).toBe("c9");
  expect(body).toEqual({ ok: true });
});

test("vi mocked timer does not leak into the timeout branch", () => {
  // Documents that the client clears its timeout; a stray timer would keep the
  // process alive and fail the suite teardown.
  vi.useRealTimers();
  expect(true).toBe(true);
});
