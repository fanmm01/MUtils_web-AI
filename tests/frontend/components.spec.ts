/**
 * Shared admin building blocks: table modes, confirm strip, formatting, error
 * mapping and the "not implemented" banner. These are used by every page, so a
 * regression here shows up everywhere.
 */

import { afterEach, expect, test, vi } from "vitest";
import { QAError } from "@qa/client";
import {
  confirmStrip,
  dataTable,
  facts,
  formatBytes,
  formatTime,
  idText,
  listOf,
  newId,
  row,
  shortDigest,
} from "../../WebUI/src/components/data.js";
import {
  attempt,
  button,
  createStatusArea,
  describeError,
  field,
  h,
  isAbort,
  isConflict,
  isNotFound,
  note,
  pageHeader,
  pageIntro,
  section,
  splitList,
  toolbar,
  runAction,
} from "../../WebUI/src/components/ui.js";
import { dispose } from "../../WebUI/src/main.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
});

test("dataTable covers rows, append, empty and message modes", () => {
  const table = dataTable("标题", ["A", "B"]);
  table.setRows([], "空表");
  expect(table.element.querySelector(".empty")?.textContent).toBe("空表");
  table.setRows([row(["x", "y"], { "data-id": "1" })], "空表");
  expect(table.element.querySelectorAll("tbody tr")).toHaveLength(1);
  table.appendRows([row(["z", "w"])]);
  expect(table.element.querySelectorAll("tbody tr")).toHaveLength(2);
  table.setMessage("加载失败", "error");
  expect(table.element.querySelector(".empty.error")?.textContent).toBe("加载失败");
});

test("facts, listOf and id formatting keep text safe and explicit", () => {
  const list = facts([["键", "值"], ["空", null]]);
  expect(list.querySelectorAll("dt")).toHaveLength(2);
  expect(list.querySelectorAll("dd")[1]?.textContent).toBe("—");
  expect(listOf([], "无内容").textContent).toBe("无内容");
  expect(listOf(["<b>x</b>"], "").querySelector("b")).toBeNull();
  expect(idText("abc").toString()).toBe("[object HTMLElement]");
  expect(idText(null)).toBe("—");
});

test("formatTime is stable for missing and invalid input", () => {
  expect(formatTime(undefined)).toBe("—");
  expect(formatTime("not-a-date")).toBe("not-a-date");
  expect(formatTime("2026-11-09T00:00:00Z")).toMatch(/2026/);
});

test("formatBytes names every unit and refuses nonsense input", () => {
  expect(formatBytes(512)).toBe("512 字节");
  expect(formatBytes(2048)).toBe("2.0 KB");
  expect(formatBytes(5 * 1024 * 1024)).toBe("5.0 MB");
  expect(formatBytes(3 * 1024 * 1024 * 1024)).toBe("3.00 GB");
  expect(formatBytes(Number.NaN)).toBe("未知");
  expect(formatBytes(-1)).toBe("未知");
});

test("shortDigest truncates only when it would help", () => {
  expect(shortDigest("short")).toBe("short");
  expect(shortDigest("sha256:" + "a".repeat(64))).toContain("…");
});

test("newId always returns a prefixed key, with or without randomUUID", () => {
  vi.stubGlobal("crypto", {
    randomUUID: () => "uuid-value",
    getRandomValues: (bytes: Uint8Array) => bytes,
  });
  expect(newId("k")).toBe("k_uuid-value");
  vi.stubGlobal("crypto", {
    getRandomValues: (bytes: Uint8Array) => {
      bytes.fill(0xab);
      return bytes;
    },
  });
  expect(newId("k")).toBe("k_" + "ab".repeat(16));
  vi.unstubAllGlobals();
});

test("confirmStrip resolves true on confirm and false on cancel", async () => {
  const slot = document.createElement("div");
  const pending = confirmStrip(slot, "确认删除？", "确认");
  expect(slot.querySelector(".confirm")?.textContent).toContain("确认删除？");
  slot.querySelector<HTMLButtonElement>(".danger")?.click();
  expect(await pending).toBe(true);
  expect(slot.querySelector(".confirm")).toBeNull();

  const cancelPending = confirmStrip(slot, "确认？", "确认");
  slot.querySelector<HTMLButtonElement>(".secondary")?.click();
  expect(await cancelPending).toBe(false);
});

test("describeError maps every error family and keeps details", () => {
  const qa = describeError(new QAError("VALIDATION_FAILED", "bad", 422, [{ field: "name", reason: "required" }], "req-1"));
  expect(qa.status).toBe(422);
  expect(qa.details).toEqual(["name：required"]);
  expect(qa.requestId).toBe("req-1");
  expect(describeError(new QAError("FEATURE_NOT_IMPLEMENTED", "missing", 501)).notImplemented).toBe(true);
  expect(describeError(new QAError("WEIRD", "huh", 599)).title).toBe("请求失败");
  expect(describeError(new DOMException("x", "AbortError")).title).toBe("请求已中止");
  expect(describeError(new TypeError("offline")).title).toBe("无法连接问答服务");
  expect(describeError("plain").title).toBe("请求失败");
});

test("isAbort/isConflict/isNotFound recognise the SDK error shapes", () => {
  expect(isAbort(new DOMException("x", "AbortError"))).toBe(true);
  expect(isAbort({ name: "AbortError" })).toBe(true);
  expect(isAbort(new Error("x"))).toBe(false);
  expect(isConflict(new QAError("CONFLICT", "c", 409))).toBe(true);
  expect(isConflict(new QAError("X", "c", 500))).toBe(false);
  expect(isNotFound(new QAError("NOT_FOUND", "n", 404))).toBe(true);
  expect(isNotFound(new Error("n"))).toBe(false);
});

test("attempt reports progress, success and failure in one place", async () => {
  const status = createStatusArea();
  const ok = await attempt(status, "读取", async () => 42);
  expect(ok).toEqual({ ok: true, value: 42 });
  expect(status.element.textContent).toBe("");
  const failed = await attempt(status, "读取", async () => {
    throw new QAError("CONFLICT", "boom", 409);
  });
  expect(failed.ok).toBe(false);
  expect(status.element.textContent).toContain("状态冲突");
});

test("status areas render pending, done, ok, fail and clear", () => {
  const status = createStatusArea();
  status.pending("等待");
  expect(status.element.dataset.kind).toBe("pending");
  status.done("完成", h("span", {}, "附加"));
  expect(status.element.textContent).toContain("附加");
  status.ok("已保存");
  expect(status.element.dataset.kind).toBe("ok");
  status.fail("保存", describeError(new QAError("CONFLICT", "冲突", 409, [], "req-2")));
  expect(status.element.textContent).toContain("request_id: req-2");
  status.clear();
  expect(status.element.textContent).toBe("");
});

test("runAction reports the scaffold's 501 honestly", async () => {
  const status = createStatusArea();
  await runAction(status, "执行", async () => {
    throw new QAError("FEATURE_NOT_IMPLEMENTED", "missing", 501);
  });
  expect(status.element.textContent).toContain("尚未实现");
});

test("pageHeader shows the banner and pageIntro does not", () => {
  expect(pageHeader("标题", "说明").querySelector(".banner")).not.toBeNull();
  expect(pageIntro("标题", "说明").querySelector(".banner")).toBeNull();
  expect(section("节", note("内容")).textContent).toContain("内容");
  expect(toolbar(button("b", () => undefined)).querySelectorAll("button")).toHaveLength(1);
  expect(field("标签", h("input", {})).querySelector("input")).not.toBeNull();
});

test("h skips undefined and false attributes but keeps true as an empty attribute", () => {
  const element = h("div", { "data-a": undefined, "data-b": false, "data-c": true, "data-d": "v" });
  expect(element.hasAttribute("data-a")).toBe(false);
  expect(element.hasAttribute("data-b")).toBe(false);
  expect(element.getAttribute("data-c")).toBe("");
  expect(element.getAttribute("data-d")).toBe("v");
});

test("splitList trims, drops blanks and accepts a separator regex", () => {
  expect(splitList(" a, b ,, c ", ",")).toEqual(["a", "b", "c"]);
  expect(splitList("a\nb\n\n", /\n/)).toEqual(["a", "b"]);
});
