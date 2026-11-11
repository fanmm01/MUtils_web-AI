/**
 * Widget state and stream regressions: the reducer-level cases are deterministic
 * (no timers), so they can pin behaviours that a full widget render would only
 * exercise flakily.
 */

import { afterEach, expect, test } from "vitest";
import { createClient } from "@qa/client";
import { subscribeAnswer } from "@qa/client";
import { canSubmit, createState, describeError, reduce, type WidgetState } from "../../WebWidget/src/state.js";
import { QAError } from "@qa/client";

/** A citation as the contract returns it; `locator` decides the meta line. */
function citationFixture(overrides: Record<string, unknown> = {}) {
  return {
    citation_id: "cit1",
    chunk_id: "chunk1",
    kb_id: "kb1",
    version_id: "ver1",
    revision_id: "rev1",
    revision_digest: "sha256:" + "d".repeat(64),
    quote: "引用片段",
    content_hash: "sha256:" + "c".repeat(64),
    locator: { kind: "markdown_lines", start_line: 1, end_line: 2 },
    ...overrides,
  } as never;
}
import { dispose } from "../../WebUI/src/main.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
});

function withAnswer(state: WidgetState, patch: Partial<WidgetState> = {}): WidgetState {
  return {
    ...state,
    sessionId: "session_1",
    scopeRevision: 1,
    answer: {
      answerId: "answer_1",
      sessionId: "session_1",
      question: "第一问",
      sentences: ["完成"],
      citations: [],
      status: "pending",
      refusalReason: null,
      errorCode: null,
      incomplete: false,
      scope: [],
      inference: null,
      feedback: null,
      feedbackPending: false,
      feedbackKey: null,
      feedbackRating: null,
    },
    ...patch,
  };
}

test("a finished turn is not erased by a later, empty history response", () => {
  const pending = withAnswer(createState({}));
  const completed = reduce(pending, {
    type: "stream/event",
    event: {
      schema_version: 2,
      answer_id: "answer_1",
      session_id: "session_1",
      seq: 9,
      event: "answer.completed",
      data: { answer: { answer_id: "answer_1", session_id: "session_1", question: "第一问", status: "completed", text: "完成", citations: [] } },
    } as never,
  });
  expect(completed.answer).toBeNull();
  expect(completed.history.map((answer) => answer.answerId)).toEqual(["answer_1"]);

  // The history request that was in flight at submit time now answers with [].
  const merged = reduce(completed, { type: "history/loaded", turns: [] });
  expect(merged.history.map((answer) => answer.answerId)).toEqual(["answer_1"]);
  expect(merged.history[0]?.sentences.join("")).toBe("完成");
});

test("history merges server turns without duplicating local ones", () => {
  const completed = reduce(withAnswer(createState({})), {
    type: "stream/event",
    event: {
      schema_version: 2,
      answer_id: "answer_1",
      session_id: "session_1",
      seq: 2,
      event: "answer.refused",
      data: { reason: "EVIDENCE_INSUFFICIENT" },
    } as never,
  });
  const merged = reduce(completed, {
    type: "history/loaded",
    turns: [
      { answer_id: "answer_1", question: "第一问", answer_text: "同一回合", terminal: "refused" },
      { answer_id: "answer_0", question: "更早", answer_text: "更早的回答", terminal: "completed" },
    ],
  });
  expect(merged.history.map((answer) => answer.answerId)).toEqual(["answer_1", "answer_0"]);
  // The local copy (with its real terminal) wins over the server snapshot.
  expect(merged.history[0]?.status).toBe("refused");
  expect(merged.history[1]?.sentences.join("")).toBe("更早的回答");
});

test("stream/ended turns a hanging pending answer into an honest failure", () => {
  const pending = withAnswer(createState({}));
  const ended = reduce(pending, { type: "stream/ended", answerId: "answer_1" });
  expect(ended.answer).toBeNull();
  expect(ended.submitting).toBe(false);
  expect(ended.history.at(-1)?.status).toBe("failed");
  expect(ended.history.at(-1)?.errorCode).toBe("STREAM_DISCONNECTED");
  // A terminal answer is never rewritten by a late end signal.
  const alreadyDone = reduce(ended, { type: "stream/ended", answerId: "answer_1" });
  expect(alreadyDone).toBe(ended);
});

test("a browser never retries a permanently denied answer stream", async () => {
  let requests = 0;
  const client = createClient({
    baseUrl: "http://api.test",
    fetch: async () => {
      requests += 1;
      return new Response(
        JSON.stringify({ error: { code: "PERMISSION_DENIED", message: "revoked", details: [] } }),
        { status: 403, headers: { "content-type": "application/json" } },
      );
    },
  });
  const errors: Error[] = [];
  await subscribeAnswer(client, "answer_1", {
    reconnect: true,
    onEvent: () => undefined,
    onError: (error) => errors.push(error),
  });
  expect(requests).toBe(1);
  expect(errors).toHaveLength(1);
});
