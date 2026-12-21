import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { chromium } from "@playwright/test";

const host = (process.env.INSIGHT_URL ?? "http://127.0.0.1:28582").replace(/\/$/, "");
const api = (process.env.QA_API_URL ?? "http://127.0.0.1:28581").replace(/\/$/, "");
const out = resolve(process.env.QA_EVIDENCE_DIR ?? "artifacts/agent-insight");
await mkdir(out, { recursive: true });
const browser = await chromium.launch({
  channel: process.env.QA_BROWSER_CHANNEL ?? "msedge", headless: true,
});
const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, locale: "zh-CN" });
page.setDefaultTimeout(90_000);
page.setDefaultNavigationTimeout(150_000);
const report = { host, api, browser: browser.version(), turns: [] };

try {
  await page.goto(`${host}/login`, { waitUntil: "domcontentloaded" });
  await page.locator("input#username").fill("course-demo@example.test");
  const [login] = await Promise.all([
    page.waitForResponse(res => res.url().endsWith("/api/auth/apikey") && res.request().method() === "POST"),
    page.locator(".login-btn").click(),
  ]);
  assert.ok(login.ok());
  await page.waitForFunction(() => localStorage.getItem("user_id") === "course-demo@example.test");
  await page.goto(`${host}/trace`, { waitUntil: "domcontentloaded" });
  await page.locator("aside").first().waitFor();
  const widget = page.locator("qa-widget");
  await widget.locator(".qa-launcher").click();
  assert.equal(await widget.count(), 1);

  async function ask(question, expected) {
    const stream = page.waitForResponse(res =>
      res.url().startsWith(api + "/v1/answers/") && res.url().endsWith("/events")
      && res.headers()["content-type"]?.includes("text/event-stream"), { timeout: 150_000 });
    const input = widget.locator("textarea.qa-input");
    await input.fill(question);
    await input.press("Enter");
    const response = await stream;
    const events = [...(await response.text()).matchAll(/^event:\s*([^\r\n]+)/gm)]
      .map(match => match[1]);
    const answerUrl = response.url().slice(0, -"/events".length);
    const answerResponse = await page.request.get(answerUrl);
    assert.ok(answerResponse.ok());
    const answer = await answerResponse.json();
    const turn = widget.locator(`.qa-turn[data-answer-id="${answer.answer_id}"]`);
    const record = {
      question, session: answer.session_id, answer: answer.answer_id, status: answer.status,
      text: answer.text, refusal: answer.refusal_reason, events,
      citations: answer.citations.map(c => ({ revision: c.revision_id, locator: c.locator, quote: c.quote })),
    };
    report.turns.push(record);
    if (expected) {
      assert.equal(answer.status, "completed");
      assert.match(answer.text, expected);
      assert.ok(answer.citations.length > 0);
      assert.ok(events.indexOf("answer.delta") > events.indexOf("citation.ready"));
      assert.ok(events.indexOf("answer.completed") > events.indexOf("answer.delta"));
      await turn.locator(".qa-answer-point-text").filter({ hasText: expected }).first().waitFor();
    } else {
      assert.equal(answer.status, "refused");
      assert.equal(answer.refusal_reason, "no_evidence");
      assert.equal(answer.citations.length, 0);
      await turn.getByText(/当前知识库没有足够资料/).waitFor();
    }
    console.log(question, answer.status, answer.text || answer.refusal_reason);
    return turn;
  }

  const first = await ask("安装 Agent Insight 服务端的环境要求是什么？", /20\.0\.0/);
  await page.screenshot({ path: resolve(out, "workspace-qa.png") });
  const [reader] = await Promise.all([
    page.waitForEvent("popup"), first.locator(".qa-citation-location").first().click(),
  ]);
  await reader.locator("#citation").filter({ hasText: /20\.0\.0/ }).waitFor();
  report.reader = reader.url();
  await reader.screenshot({ path: resolve(out, "citation.png") });
  await reader.close();

  await ask("它的默认端口是多少？", /3000/);
  assert.equal(report.turns[0].session, report.turns[1].session);
  await page.screenshot({ path: resolve(out, "followup.png") });
  const feedback = page.waitForResponse(res =>
    res.request().method() === "POST" && res.url().endsWith("/feedback"));
  await first.locator('[data-control="dislike"]').click();
  assert.ok((await feedback).ok());
  await ask("月球基地明天的午餐配额是多少？", null);
  const wanted = new Set([report.turns[0].answer, report.turns[2].answer]);
  report.issues = [];
  let cursor;
  do {
    const issuesResponse = await page.request.get(api + "/v1/issues", {
      params: cursor ? { cursor } : {},
    });
    assert.ok(issuesResponse.ok());
    const issues = await issuesResponse.json();
    report.issues.push(...issues.filter(issue => wanted.has(issue.answer_id)));
    cursor = issuesResponse.headers()["x-next-cursor"];
  } while (cursor && report.issues.length < wanted.size);
  assert.equal(new Set(report.issues.map(issue => issue.answer_id)).size, 2);

  await widget.locator(".qa-close").click();
  await page.locator('aside a[href$="/dataset"]').first().click();
  await page.waitForURL(url => url.pathname.endsWith("/dataset"), { waitUntil: "domcontentloaded" });
  await widget.locator(".qa-launcher").click();
  await widget.locator(".qa-turn").last().waitFor();
  assert.equal(await widget.locator(".qa-turn").count(), 3);
  assert.equal(await widget.count(), 1);
  report.navigation = page.url();
  report.passed = true;
} finally {
  if (!report.passed) await page.screenshot({ path: resolve(out, "failure.png") }).catch(() => {});
  await writeFile(resolve(out, "result.json"), JSON.stringify(report, null, 2) + "\n");
  await browser.close();
}
