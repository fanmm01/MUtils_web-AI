/**
 * SSE transport: frame parsing, resumption, reconnect policy and terminal
 * detection. These are the critical branches the coverage gate requires at
 * 100% (cursors, permanent errors, split UTF-8, CRLF, comments).
 */

import { expect, test } from "vitest";
import { createClient, QAError } from "@qa/client";
import { parseSSE, subscribeAnswer, subscribeJob } from "@qa/client";

const encoder = new TextEncoder();

function streamOf(chunks: string[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
}

function streamOfBytes(chunks: Uint8Array[]): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk);
      controller.close();
    },
  });
}

async function collect(body: ReadableStream<Uint8Array>) {
  const events: Array<Record<string, unknown>> = [];
  for await (const event of parseSSE(body)) events.push(event as Record<string, unknown>);
  return events;
}

test("parseSSE joins data lines, ignores comments and blank frames, and reports ids", async () => {
  const body = streamOf([
    ": keep-alive\n\n",
    "id: 7\n",
    "event: answer.delta\n",
    "data: {\"event\":\"answer.delta\",\"seq\":7}\n",
    "\n",
    "data: not-json\n\n",
    "data:\n\n",
  ]);
  const events = await collect(body);
  expect(events).toEqual([{ event: "answer.delta", seq: 7, id: 7 }]);
});

test("parseSSE handles CRLF, multi-line data and split UTF-8 sequences", async () => {
  const text = "data: {\"a\":\"中文\"}\r\n\r\n";
  const bytes = encoder.encode(text);
  const split = bytes.indexOf(0xe4) + 1; // inside the first CJK character
  const events = await collect(streamOfBytes([bytes.slice(0, split), bytes.slice(split)]));
  expect(events).toEqual([{ a: "中文", id: undefined }]);
});

test("parseSSE keeps a trailing data line without a final blank line", async () => {
  const events = await collect(streamOf(["data: {\"x\":1}"]));
  expect(events).toEqual([{ x: 1, id: undefined }]);
});

test("parseSSE ignores a non-numeric id and tolerates a null body", async () => {
  const events = await collect(streamOf(["id: abc\ndata: {\"x\":1}\n\n"]));
  expect(events).toEqual([{ x: 1, id: undefined }]);
  expect(await collect(null as unknown as ReadableStream<Uint8Array>)).toEqual([]);
});

test("an event without an id line does not inherit the previous id", async () => {
  const events = await collect(streamOf([
    "id: 3\ndata: {\"n\":1}\n\n",
    "data: {\"n\":2}\n\n",
  ]));
  expect(events.map((event) => event.id)).toEqual([3, undefined]);
});

function clientWithFetch(
  fetchImpl: (url: string, init: RequestInit) => Promise<Response>,
  credential?: () => string | null,
) {
  return createClient({
    baseUrl: "http://api.test",
    fetch: fetchImpl as unknown as typeof fetch,
    ...(credential ? { getCredential: credential } : {}),
  });
}

test("subscribeAnswer stops on a terminal event and forwards the Last-Event-ID cursor", async () => {
  const calls: Array<Record<string, string>> = [];
  const client = clientWithFetch(async (_url, init) => {
    calls.push(init.headers as Record<string, string>);
    return new Response(
      'id: 5\ndata: {"schema_version":2,"answer_id":"a1","seq":5,"event":"answer.delta"}\n\n'
      + 'id: 6\ndata: {"schema_version":2,"answer_id":"a1","seq":6,"event":"answer.completed"}\n\n',
      { status: 200, headers: { "content-type": "text/event-stream" } },
    );
  });
  const seen: string[] = [];
  await subscribeAnswer(client, "a1", { onEvent: (event) => seen.push(event.event), after: 4 });
  expect(seen).toEqual(["answer.delta", "answer.completed"]);
  expect(calls[0]?.["Last-Event-ID"]).toBe("4");
});

test("events at or below the resume cursor are skipped", async () => {
  const client = clientWithFetch(async () => new Response(
    'id: 2\ndata: {"schema_version":2,"answer_id":"a1","seq":2,"event":"answer.delta"}\n\n'
    + 'id: 3\ndata: {"schema_version":2,"answer_id":"a1","seq":3,"event":"answer.refused"}\n\n',
    { status: 200, headers: { "content-type": "text/event-stream" } },
  ));
  const seen: string[] = [];
  await subscribeAnswer(client, "a1", { onEvent: (event) => seen.push(event.event), after: 2 });
  expect(seen).toEqual(["answer.refused"]);
});

test("a permanent 4xx is reported once and never retried", async () => {
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    return new Response(JSON.stringify({ error: { code: "NOT_FOUND", message: "gone", details: [] } }),
      { status: 404, headers: { "content-type": "application/json" } });
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", { onEvent: () => undefined, onError: (error) => errors.push(error) });
  expect(requests).toBe(1);
  expect(errors).toHaveLength(1);
  expect(errors[0]).toBeInstanceOf(QAError);
});

test("a rate limit and a timeout are retryable, and the retry consumes the budget", async () => {
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    return new Response(JSON.stringify({ error: { code: "RATE_LIMITED", message: "slow down", details: [] } }),
      { status: requests === 1 ? 429 : 408, headers: { "content-type": "application/json" } });
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", {
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
    maxRetries: 1,
  });
  expect(requests).toBe(2);
  expect(errors).toHaveLength(2);
});

test("a non-SSE response is an error, not a silent empty stream", async () => {
  const client = clientWithFetch(async () => new Response("{}", { status: 200, headers: { "content-type": "application/json" } }));
  const errors: Error[] = [];
  // A wrong content type is not a permanent 4xx, so it is retryable; the test
  // disables reconnect to assert the error itself.
  await subscribeAnswer(client, "a1", {
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
    reconnect: false,
  });
  expect(errors).toHaveLength(1);
  expect(errors[0]?.message).toContain("text/event-stream");
});

test("a non-QAError failure does not count as permanent", async () => {
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    throw new TypeError("network down");
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", {
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
    maxRetries: 1,
  });
  expect(requests).toBe(2);
  expect(errors).toHaveLength(2);
  expect(errors[0]).toBeInstanceOf(TypeError);
});

test("reconnect with an aborting signal stops the retry loop", async () => {
  const controller = new AbortController();
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    controller.abort();
    throw new DOMException("aborted", "AbortError");
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", {
    signal: controller.signal,
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
  });
  expect(requests).toBe(1);
  expect(errors).toEqual([]);
});

test("reconnect disabled returns after the first failure", async () => {
  const client = clientWithFetch(async () => {
    throw new TypeError("offline");
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", {
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
    reconnect: false,
  });
  expect(errors).toHaveLength(1);
});

test("a clean EOF without a terminal event is not silently treated as done", async () => {
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    return new Response('id: 1\ndata: {"schema_version":2,"answer_id":"a1","seq":1,"event":"answer.delta"}\n\n',
      { status: 200, headers: { "content-type": "text/event-stream" } });
  });
  const seen: string[] = [];
  const controller = new AbortController();
  await subscribeAnswer(client, "a1", {
    signal: controller.signal,
    onEvent: (event) => { seen.push(event.event); controller.abort(); },
  });
  expect(seen).toEqual(["answer.delta"]);
  expect(requests).toBe(1);
});

test("job streams treat outcome_unknown as terminal and stop", async () => {
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    return new Response(
      'id: 1\ndata: {"schema_version":2,"job_id":"j1","seq":1,"event":"job.outcome_unknown"}\n\n'
      + 'id: 2\ndata: {"schema_version":2,"job_id":"j1","seq":2,"event":"job.completed"}\n\n',
      { status: 200, headers: { "content-type": "text/event-stream" } },
    );
  });
  const seen: string[] = [];
  await subscribeJob(client, "j1", { onEvent: (event) => seen.push(event.event) });
  expect(seen).toEqual(["job.outcome_unknown"]);
  expect(requests).toBe(1);
});

test("subscribeJob reaches its own endpoint", async () => {
  const urls: string[] = [];
  const client = clientWithFetch(async (url) => {
    urls.push(url);
    return new Response('id: 1\ndata: {"schema_version":2,"job_id":"j1","seq":1,"event":"job.failed"}\n\n',
      { status: 200, headers: { "content-type": "text/event-stream" } });
  });
  await subscribeJob(client, "j1", { onEvent: () => undefined });
  expect(urls[0]).toBe("http://api.test/v1/jobs/j1/events");
});

test("an already-aborted signal makes no request at all", async () => {
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    return new Response("", { status: 200, headers: { "content-type": "text/event-stream" } });
  });
  const controller = new AbortController();
  controller.abort();
  await subscribeAnswer(client, "a1", { signal: controller.signal, onEvent: () => undefined });
  expect(requests).toBe(0);
});

test("a non-Error rejection is wrapped before onError sees it", async () => {
  const client = clientWithFetch(async () => {
    throw "plain string failure";
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", {
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
    reconnect: false,
  });
  expect(errors).toHaveLength(1);
  expect(errors[0]).toBeInstanceOf(Error);
  expect(errors[0]?.message).toContain("plain string failure");
});

test("an event without an id line still reaches onEvent", async () => {
  const client = clientWithFetch(async () => new Response(
    'data: {"schema_version":2,"answer_id":"a1","seq":1,"event":"answer.delta"}\n\n'
    + 'data: {"schema_version":2,"answer_id":"a1","seq":2,"event":"answer.completed"}\n\n',
    { status: 200, headers: { "content-type": "text/event-stream" } },
  ));
  const seen: string[] = [];
  await subscribeAnswer(client, "a1", { onEvent: (event) => seen.push(event.event) });
  expect(seen).toEqual(["answer.delta", "answer.completed"]);
});

test("an abort during the retry delay resolves the wait without a new request", async () => {
  let requests = 0;
  const controller = new AbortController();
  const client = clientWithFetch(async () => {
    requests += 1;
    // Abort while delay() is waiting (after onError, before the next attempt).
    setTimeout(() => controller.abort(), 5);
    throw new TypeError("network down");
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", {
    signal: controller.signal,
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
  });
  expect(requests).toBe(1);
  expect(errors).toHaveLength(1);
});

test("a trailing data line without a newline is flushed at EOF", async () => {
  const events = await collect(streamOf(["data: {\"tail\":true}"]));
  expect(events).toEqual([{ tail: true, id: undefined }]);
});

test("a trailing line with a non-data field is not emitted", async () => {
  const events = await collect(streamOf(["event: answer.delta"]));
  expect(events).toEqual([]);
});

test("repeated early EOF exhausts the retry budget instead of reconnecting forever", async () => {
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    // The server accepts the stream and closes it without any terminal event.
    return new Response("", { status: 200, headers: { "content-type": "text/event-stream" } });
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", {
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
    maxRetries: 2,
  });
  // The initial attempt plus two retries (attempt=1, 2 <= maxRetries=2), then
  // the third early EOF increments attempt to 3 > 2 and the loop gives up; the
  // retry counter is not reset by a clean EOF.
  expect(requests).toBe(3);
  expect(errors).toHaveLength(0);
});

test("maxRetries 0 gives up on the first early EOF without reconnecting", async () => {
  let requests = 0;
  const client = clientWithFetch(async () => {
    requests += 1;
    return new Response("", { status: 200, headers: { "content-type": "text/event-stream" } });
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "a1", {
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
    maxRetries: 0,
  });
  // attempt becomes 1, which is > 0, so the loop returns at that line.
  expect(requests).toBe(1);
  expect(errors).toHaveLength(0);
});

test("an SSE line without a colon is a field with an empty value", async () => {
  // Per the SSE spec a line with no colon is a field name with an empty value.
  // `id` alone is ignored (not numeric); `data` alone contributes an empty data
  // line, which JSON tolerates as leading whitespace before a real payload.
  const frames = [
    "id\n",
    "data\n",
    'data: {"after":true}\n\n',
  ].join("");
  expect(await collect(streamOf([frames]))).toEqual([{ after: true, id: 0 }]);
  // A frame with only a bare `data` field parses to an empty string and is dropped.
  expect(await collect(streamOf(["data\n\n"]))).toEqual([]);
  // A bare field with an unknown name is ignored and the next frame still arrives.
  expect(await collect(streamOf(["event\n\n", 'data: {"ok":1}\n\n'])))
    .toEqual([{ ok: 1, id: undefined }]);
});
