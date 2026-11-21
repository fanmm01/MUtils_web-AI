import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { expect, test, type Page } from "@playwright/test";
import type { AnswerEventV2 } from "@qa/client";

const API = "https://127.0.0.1:28766";
const questions = [
  { question: "中央 C 的 MIDI 编号是什么？", value: /\b60\b/ },
  { question: "比它高一个八度，编号要增加多少？", value: /\b12\b/ },
  { question: "那比最开始问的音高一个八度，具体编号是多少？", value: /\b72\b/ },
];

async function openAssistant(page: Page) {
  const widget = page.locator("qa-widget");
  await expect(widget.locator(".qa-launcher")).toBeVisible();
  const close = widget.locator(".qa-close");
  if (await close.isVisible()) await close.click();
  await widget.locator(".qa-launcher").click();
  await expect(widget.locator("textarea")).toBeVisible();
}

async function ask(page: Page, question: string) {
  const started = Date.now();
  const stream = page.waitForResponse(
    (response) => response.url().startsWith(`${API}/v1/answers/`)
      && new URL(response.url()).pathname.endsWith("/events")
      && (response.headers()["content-type"] ?? "").includes("text/event-stream"),
    { timeout: 65_000 },
  );
  const input = page.locator("qa-widget textarea");
  await expect(input).toBeEnabled();
  await input.fill(question);
  await input.press("Enter");
  const response = await stream;
  expect(response.ok()).toBe(true);
  const events = (await response.text()).split(/\r?\n/)
    .filter((line) => line.startsWith("data: "))
    .map((line) => JSON.parse(line.slice(6)) as AnswerEventV2);
  expect(events).not.toHaveLength(0);
  return { events, seconds: (Date.now() - started) / 1000 };
}

for (const [id, origin, path, mount] of [
  ["site-a", "https://127.0.0.1:28767", "/auto.html", "script"],
  ["site-b", "https://127.0.0.1:28768", "/", "code"],
] as const) {
  test(`${id} live model follows the three-turn course conversation`, async ({ page }, info) => {
    await page.goto(origin + path);
    await expect(page.locator("main h1")).toBeVisible();
    await openAssistant(page);
    const sessions = new Set();
    const versions = new Set();
    const turns = [];
    for (const { question, value } of questions) {
      const { events, seconds } = await ask(page, question);
      const terminal = events.at(-1);
      assert(terminal?.event === "answer.completed", JSON.stringify(terminal));
      const answer = terminal.data.answer;
      const bound = events.find((event) => event.event === "inference.bound");
      const generator = bound?.data.binding.roles?.find((role) => role.role === "generator");
      assert(generator);
      expect(generator.identity.exact_tag).toBe("qwen3:8b");
      expect(generator.identity.runtime_target_id).toBe("ollama");
      expect(answer.question).toBe(question);
      expect(answer.text).toMatch(value);
      const citations = answer.citations ?? [];
      expect(citations.some((citation) => citation.quote.includes("C4 = 60"))).toBe(true);
      sessions.add(answer.session_id);
      for (const citation of citations) versions.add(citation.version_id);
      const ready = events.findIndex((event) => event.event === "citation.ready");
      expect(ready).toBeGreaterThanOrEqual(0);
      expect(events.findIndex((event) => event.event === "answer.delta")).toBeGreaterThan(ready);
      expect(events.filter((event) => event.event === "answer.delta")
        .map((event) => event.data.text).join("")).toBe(answer.text);
      const turn = page.locator(`qa-widget .qa-turn[data-answer-id="${answer.answer_id}"]`);
      await expect(turn.locator(".qa-answer-body")).toHaveText(value);
      const citation = turn.locator(".qa-point-source .qa-citation-location").first();
      const [reader] = await Promise.all([page.waitForEvent("popup"), citation.click()]);
      await expect(reader.locator("#citation")).toBeInViewport();
      await expect(reader.locator(".reader-body")).toContainText("C4 = 60");
      await expect(reader.locator(".reader-meta")).toContainText("引用正文范围");
      const readerUrl = reader.url();
      await reader.close();
      turns.push({ question, seconds, readerUrl, events });
    }
    expect(sessions.size).toBe(1);
    expect(versions.size).toBe(1);
    await page.screenshot({ path: info.outputPath("three-turn-widget.png") });

    await page.reload();
    await openAssistant(page);
    const { events: isolated } = await ask(page, "它的编号是什么？");
    const terminal = isolated.at(-1);
    assert(terminal?.event === "answer.refused", JSON.stringify(terminal));
    expect(sessions.has(terminal.session_id)).toBe(false);
    expect(terminal.data.reason).toBe("needs_clarification");
    await expect(page.locator("qa-widget")).toContainText("请补充你要查询的对象");
    const receipt = { origin, mount, turns, newSession: isolated };
    await info.attach("live-session", { body: JSON.stringify(receipt, null, 2), contentType: "application/json" });
    const directory = process.env.QA_P4_EVIDENCE_DIR;
    if (directory) {
      await mkdir(directory, { recursive: true });
      await writeFile(join(directory, `item4-browser-${id}.json`), JSON.stringify(receipt, null, 2) + "\n");
    }
  });
}
