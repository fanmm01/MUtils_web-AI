import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { chromium } from "@playwright/test";

const host = (process.env.INSIGHT_URL ?? "http://127.0.0.1:28582").replace(/\/$/, "");
const api = (process.env.QA_API_URL ?? "http://127.0.0.1:28581").replace(/\/$/, "");
const admin = (process.env.ADMIN_URL ?? "http://127.0.0.1:28583").replace(/\/$/, "");
const out = resolve(process.env.QA_EVIDENCE_DIR ?? "docs/course/ppt_assets_v3/screenshots");
const receiptPath = resolve(
  process.env.QA_RECEIPT_PATH ?? "docs/course/evidence/agent-insight/result-install-followup.json",
);

await mkdir(out, { recursive: true });

const browser = await chromium.launch({
  channel: process.env.QA_BROWSER_CHANNEL ?? "msedge",
  headless: true,
});
const context = await browser.newContext({
  viewport: { width: 1440, height: 900 },
  deviceScaleFactor: 2,
  locale: "zh-CN",
});
const page = await context.newPage();
page.setDefaultTimeout(90_000);
page.setDefaultNavigationTimeout(150_000);

const report = {
  host,
  api,
  admin,
  browser: browser.version(),
  captured_at: new Date().toISOString(),
  turns: [],
  passed: false,
};

try {
  // 1. Login to Agent Insight and navigate to /trace
  await page.goto(`${host}/login`, { waitUntil: "domcontentloaded" });
  await page.locator("input#username").fill("course-demo@example.test");
  const [login] = await Promise.all([
    page.waitForResponse(
      (res) => res.url().endsWith("/api/auth/apikey") && res.request().method() === "POST",
    ),
    page.locator(".login-btn").click(),
  ]);
  assert.ok(login.ok(), "Agent Insight login failed");
  await page.waitForFunction(() => localStorage.getItem("user_id") === "course-demo@example.test");

  await page.goto(`${host}/trace`, { waitUntil: "networkidle" });
  await page.locator("aside").first().waitFor();
  // Wait for trace table rows to finish compiling & rendering so the workspace looks crisp and populated
  await page.getByText(/已完成/).first().waitFor({ timeout: 30_000 }).catch(() => {});
  await page.waitForTimeout(800);

  const widget = page.locator("qa-widget");
  await widget.locator(".qa-launcher").click();
  assert.equal(await widget.count(), 1);
  await page.waitForTimeout(400);

  async function ask(question, expected) {
    const stream = page.waitForResponse(
      (res) =>
        res.url().startsWith(api + "/v1/answers/") &&
        res.url().endsWith("/events") &&
        res.headers()["content-type"]?.includes("text/event-stream"),
      { timeout: 150_000 },
    );
    const input = widget.locator("textarea.qa-input");
    await input.fill(question);
    await input.press("Enter");
    const response = await stream;
    const events = [...(await response.text()).matchAll(/^event:\s*([^\r\n]+)/gm)].map(
      (match) => match[1],
    );
    const answerUrl = response.url().slice(0, -"/events".length);
    const answerResponse = await page.request.get(answerUrl);
    assert.ok(answerResponse.ok());
    const answer = await answerResponse.json();
    const turn = widget.locator(`.qa-turn[data-answer-id="${answer.answer_id}"]`);
    const record = {
      question,
      session: answer.session_id,
      answer: answer.answer_id,
      status: answer.status,
      text: answer.text,
      refusal: answer.refusal_reason,
      events,
      citations: answer.citations.map((c) => ({
        revision: c.revision_id,
        locator: c.locator,
        quote: c.quote,
      })),
    };
    report.turns.push(record);
    if (expected) {
      assert.equal(answer.status, "completed", `Expected completed for: ${question}`);
      assert.match(answer.text, expected, `Answer text mismatch for: ${question} -> ${answer.text}`);
      assert.ok(answer.citations.length > 0, `Expected citations for: ${question}`);
      await turn.locator(".qa-answer-point-text").filter({ hasText: expected }).first().waitFor();
    } else {
      assert.equal(answer.status, "refused", `Expected refused for: ${question}`);
      assert.equal(answer.refusal_reason, "no_evidence");
      assert.equal(answer.citations.length, 0);
      await turn.getByText(/当前知识库没有足够资料/).waitFor();
    }
    await page.waitForTimeout(500);
    console.log("[TURN]", question, "->", answer.status, (answer.text || answer.refusal_reason).trim().slice(0, 80));
    return { turn, answer };
  }

  // Turn 1: Environment requirements -> qa.md line 46
  const { turn: firstTurn } = await ask(
    "安装 Agent Insight 服务端的环境要求是什么？",
    /20\.0\.0/,
  );
  await firstTurn.scrollIntoViewIfNeeded();
  await page.waitForTimeout(400);
  await page.screenshot({ path: resolve(out, "s03_1_workspace_qa.png") });

  // Capture inline "预览上下文" expanded inside the widget popup
  const previewBtn = firstTurn.getByRole("button", { name: /预览上下文/ }).first();
  if (await previewBtn.isVisible().catch(() => false)) {
    await previewBtn.click();
    await page.waitForTimeout(1000);
    await page.screenshot({ path: resolve(out, "s03_2_context_preview.png") });
    // Collapse back so Turn 2 stays clean
    await previewBtn.click().catch(() => {});
    await page.waitForTimeout(300);
  }

  // Capture full citation reader popup highlighting exact line
  const [reader] = await Promise.all([
    page.waitForEvent("popup"),
    firstTurn.locator(".qa-citation-location").first().click(),
  ]);
  await reader.setViewportSize({ width: 1280, height: 800 });
  await reader.locator("#citation").filter({ hasText: /20\.0\.0/ }).waitFor();
  report.reader = reader.url();
  await reader.waitForTimeout(400);
  await reader.screenshot({ path: resolve(out, "s03_2_citation_reader.png") });
  await reader.close();

  // Turn 2 (Scheme B!): Follow-up asking "那安装命令呢？" -> npx agent-insight install @ qa.md line 50
  const { turn: secondTurn } = await ask(
    "那安装命令呢？",
    /npx agent-insight install/,
  );
  assert.equal(report.turns[0].session, report.turns[1].session);
  await secondTurn.scrollIntoViewIfNeeded();
  await page.waitForTimeout(500);
  await page.screenshot({ path: resolve(out, "s09_followup_install.png") });

  // Submit dislike on Turn 1 to populate issues table cleanly
  const fbResp = page.waitForResponse(
    (res) => res.request().method() === "POST" && res.url().endsWith("/feedback"),
  );
  await firstTurn.locator('[data-control="dislike"]').click();
  assert.ok((await fbResp).ok());

  // Turn 3: Out-of-scope question -> clean refusal with zero unrelated quotes
  const { turn: thirdTurn } = await ask("月球基地明天的午餐配额是多少？", null);
  await thirdTurn.scrollIntoViewIfNeeded();
  await page.waitForTimeout(500);
  await page.screenshot({ path: resolve(out, "s03_3_refusal_clean.png") });

  // Verify switching sidebar menu to /dataset retains all 3 turns and single widget instance
  await widget.locator(".qa-close").click();
  await page.locator('aside a[href$="/dataset"]').first().click();
  await page.waitForURL((url) => url.pathname.endsWith("/dataset"), { waitUntil: "domcontentloaded" });
  await page.waitForTimeout(1000);
  await widget.locator(".qa-launcher").click();
  await widget.locator(".qa-turn").last().waitFor();
  assert.equal(await widget.locator(".qa-turn").count(), 3);
  assert.equal(await widget.count(), 1);
  report.navigation = page.url();
  await page.waitForTimeout(400);
  await page.screenshot({ path: resolve(out, "s09_dataset_retained.png") });

  // 4. Capture WebUI Admin screenshots (Knowledge / Versions & Issues closed-loop)
  const adminPage = await context.newPage();
  adminPage.setDefaultTimeout(30_000);
  await adminPage.goto(`${admin}/#/knowledge`, { waitUntil: "networkidle" });
  await adminPage.waitForTimeout(1000);
  await adminPage.screenshot({ path: resolve(out, "s03_4_webui_kb.png") });

  await adminPage.goto(`${admin}/#/issues`, { waitUntil: "networkidle" });
  await adminPage.waitForTimeout(1000);
  await adminPage.screenshot({ path: resolve(out, "s03_4_webui_issues.png") });

  await adminPage.goto(`${admin}/#/versions`, { waitUntil: "networkidle" });
  await adminPage.waitForTimeout(1000);
  await adminPage.screenshot({ path: resolve(out, "s03_4_webui_versions.png") });
  await adminPage.close();

  report.passed = true;
} finally {
  if (!report.passed) {
    await page.screenshot({ path: resolve(out, "capture_failure.png") }).catch(() => {});
  }
  await writeFile(receiptPath, JSON.stringify(report, null, 2) + "\n", "utf-8");
  await browser.close();
}
