/**
 * SSE transport for answer and job streams.
 *
 * Uses ``fetch`` + ``ReadableStream`` so the Authorization header can be sent
 * (EventSource cannot set headers). TCP chunks are not event boundaries; UTF-8
 * sequences and ``data:`` lines may split, so decode incrementally.
 */

import type { Client } from "./client.js";
import type { AnswerEvent, AnswerEventV2, JobEvent, JobEventV2 } from "./generated/events.js";

export type SSEEvent = AnswerEvent | AnswerEventV2 | JobEvent | JobEventV2;

export interface SSECallbacks {
  onEvent: (event: SSEEvent) => void;
  signal?: AbortSignal;
  /** Resume cursor; maps to ``Last-Event-ID``. */
  after?: number;
  onError?: (error: Error) => void;
  /** Reconnect with exponential backoff; the caller can disable this. */
  reconnect?: boolean;
  /**
   * Give up after this many consecutive failures. A permanent 4xx (other than
   * 408/429) always stops: retrying cannot fix an unknown answer or a denied
   * stream.
   */
  maxRetries?: number;
}

const DEFAULT_RETRY_MS = 1_000;
const MAX_RETRY_MS = 30_000;

function encodePathSegment(name: string, value: string): string {
  if (typeof value !== "string" || value.length === 0 || value === "." || value === "..") {
    throw new Error(`invalid path parameter ${name}`);
  }
  return encodeURIComponent(value);
}

export async function subscribeAnswer(
  client: Client,
  answerId: string,
  callbacks: SSECallbacks,
): Promise<void> {
  return subscribe(client, `/v1/answers/${encodePathSegment("answer_id", answerId)}/events`, callbacks);
}

export async function subscribeJob(
  client: Client,
  jobId: string,
  callbacks: SSECallbacks,
): Promise<void> {
  return subscribe(client, `/v1/jobs/${encodePathSegment("job_id", jobId)}/events`, callbacks);
}

async function subscribe(client: Client, path: string, callbacks: SSECallbacks): Promise<void> {
  let after = callbacks.after;
  let attempt = 0;
  const reconnect = callbacks.reconnect ?? true;
  const maxRetries = callbacks.maxRetries ?? Number.POSITIVE_INFINITY;
  for (;;) {
    if (callbacks.signal?.aborted) return;
    try {
      const headers = after !== undefined ? { "Last-Event-ID": String(after) } : undefined;
      const response = await client.stream(path, { signal: callbacks.signal, headers });
      let terminal = false;
      for await (const event of parseSSE(response.body)) {
        if (typeof event.id === "number") {
          if (after !== undefined && event.id <= after) continue;
          after = event.id;
        }
        callbacks.onEvent(event);
        if (isTerminal(event)) {
          terminal = true;
          break;
        }
      }
      if (terminal) return;
      // A clean EOF without a terminal event is a failed stream, not a success:
      // fall through to the single post-try/catch retry counter below so
      // maxRetries retries are attempted without resetting the counter.
    } catch (error) {
      if (callbacks.signal?.aborted) return;
      callbacks.onError?.(error instanceof Error ? error : new Error(String(error)));
      // 4xx means the request itself is wrong (unknown answer, denied access,
      // unsupported media type); reconnecting would loop forever.
      if (isPermanent(error) || !reconnect) return;
    }
    if (!reconnect || callbacks.signal?.aborted) return;
    attempt += 1;
    if (attempt > maxRetries) return;
    await delay(Math.min(DEFAULT_RETRY_MS * 2 ** (attempt - 1), MAX_RETRY_MS), callbacks.signal);
  }
}

/** Errors a retry cannot fix: a 4xx other than a timeout or a rate limit. */
function isPermanent(error: unknown): boolean {
  // Structural check: this module is also loaded by runtimes without the class
  // identity of a separate SDK instance (tests, multiple bundles).
  if (typeof error !== "object" || error === null) return false;
  const status = (error as { status?: unknown }).status;
  return typeof status === "number" && status >= 400 && status < 500 && status !== 408 && status !== 429;
}

export async function* parseSSE(
  body: ReadableStream<Uint8Array> | null,
): AsyncGenerator<SSEEvent & { id?: number }> {
  if (!body) return;
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let dataLines: string[] = [];
  let eventId: number | undefined;

  const flush = (): (SSEEvent & { id?: number }) | undefined => {
    if (dataLines.length === 0) return undefined;
    const raw = dataLines.join("\n");
    dataLines = [];
    // The id belongs to one event; a later event without an `id:` line must not
    // inherit it, or a reconnect could skip a genuinely new event.
    const id = eventId;
    eventId = undefined;
    if (raw === "") return undefined;
    let payload: unknown;
    try {
      payload = JSON.parse(raw);
    } catch {
      return undefined;
    }
    return { ...(payload as SSEEvent), id } as SSEEvent & { id?: number };
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newline = buffer.indexOf("\n");
      while (newline >= 0) {
        let rawLine = buffer.slice(0, newline);
        buffer = buffer.slice(newline + 1);
        if (rawLine.endsWith("\r")) rawLine = rawLine.slice(0, -1);
        if (rawLine === "") {
          const event = flush();
          if (event) yield event;
        } else if (!rawLine.startsWith(":")) {
          const colon = rawLine.indexOf(":");
          const field = colon === -1 ? rawLine : rawLine.slice(0, colon);
          let valueText = colon === -1 ? "" : rawLine.slice(colon + 1);
          if (valueText.startsWith(" ")) valueText = valueText.slice(1);
          if (field === "data") dataLines.push(valueText);
          else if (field === "id") {
            const parsed = Number(valueText);
            eventId = Number.isFinite(parsed) ? parsed : undefined;
          }
        }
        newline = buffer.indexOf("\n");
      }
    }
    buffer += decoder.decode();
    if (buffer.trim() !== "") {
      const colon = buffer.indexOf(":");
      if (colon !== -1 && buffer.slice(0, colon) === "data") {
        const valueText = buffer.slice(colon + 1).replace(/^ /, "");
        dataLines.push(valueText);
      }
    }
    const event = flush();
    if (event) yield event;
  } finally {
    reader.releaseLock();
  }
}

function isTerminal(event: SSEEvent): boolean {
  if ("answer_id" in event) {
    return (
      event.event === "answer.completed" ||
      event.event === "answer.refused" ||
      event.event === "answer.failed" ||
      event.event === "answer.cancelled"
    );
  }
  return (
    event.event === "job.completed" ||
    event.event === "job.failed" ||
    event.event === "job.cancelled" ||
    event.event === "job.outcome_unknown"
  );
}

function delay(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) return Promise.resolve();
  return new Promise((resolve) => {
    const onAbort = (): void => {
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}
