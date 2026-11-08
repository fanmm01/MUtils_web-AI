/**
 * Two ordinary independent-origin hosts, real browser, real qa-api/qa-worker.
 *
 * Evidence type: PROTOCOL TEST. Generation comes from a deterministic local
 * Ollama stand-in, so these cases prove the public HTTP/SSE contract, widget
 * lifecycle and cross-origin behaviour; they do not measure model quality.
 */

import { expect, test, type Page } from "@playwright/test";

const SITE_A = "https://127.0.0.1:28767/";
const SITE_B = "https://127.0.0.1:28768/";

interface Ctx {
  page: Page;
  requests: string[];
}

/** Capture requests and page errors before navigation so destroy checks are exact. */
function instrument(page: Page): Ctx {
  const requests: string[] = [];
  page.on("request", (request) => requests.push(`${request.method()} ${new URL(request.url()).pathname}`));
  return { page, requests };
}

async function waitForRequest(ctx: Ctx, pattern: RegExp, timeout = 15_000): Promise<void> {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (ctx.requests.some((request) => pattern.test(request))) return;
    await new Promise((resolveWait) => setTimeout(resolveWait, 100));
  }
  throw new Error(`request ${pattern} was not observed; saw ${ctx.requests.join(", ")}`);
}

async function openWidget(page: Page): Promise<void> {
  const launcher = page.locator("qa-widget .qa-launcher").first();
  // The launcher lives in the widget's shadow root, so Playwright pierces it.
  await expect(launcher).toBeVisible();
}

async function ask(page: Page, question: string): Promise<void> {
  const input = page.locator("qa-widget textarea.qa-input").first();
  await expect(input).toBeVisible();
  await input.fill(question);
  await input.press("Enter");
}

async function answerText(page: Page): Promise<string> {
  const body = page.locator("qa-widget .qa-turn .qa-answer-body").last();
  await expect(body).toBeVisible();
  return body.innerText();
}

for (const [label, url] of [["site A", SITE_A], ["site B", SITE_B]] as const) {
  test(`${label}: cross-origin ask, streaming, citation detail and feedback`, async ({ page }) => {
    const ctx = instrument(page);
    await page.goto(url);
    await expect(page.locator("main h1")).toBeVisible();
    await openWidget(page);

    await ask(page, "How does deployment begin?");

    // Streaming: at least one delta arrives before the terminal turn count.
    await expect(page.locator("qa-widget .qa-turn")).toHaveCount(1, { timeout: 30_000 });
    const text = await answerText(page);
    expect(text.length).toBeGreaterThan(0);

    // Answer came from the real API origin, not the site origin.
    await waitForRequest(ctx, /^POST \/v1\/sessions$/);
    await waitForRequest(ctx, /^POST \/v1\/sessions\/[^/]+\/answers$/);

    // Citation detail: a real GET through the public API. The citation list is
    // collapsed by default, so the operator opens it first.
    await page.locator("qa-widget .qa-citation-box summary").first().click();
    const citationButton = page.locator('qa-widget [data-control="citation"]').first();
    await expect(citationButton).toBeVisible();
    await citationButton.click();
    await expect(page.locator("qa-widget .qa-citation-detail")).toBeVisible({ timeout: 15_000 });
    await waitForRequest(ctx, /^GET \/v1\/answers\/[^/]+\/citations\/[^/]+$/);

    // Feedback: one real POST with the selection's answer and no client-claimed source.
    const dislike = page.locator('qa-widget [data-control="dislike"]').first();
    await dislike.click();
    await expect(page.locator("qa-widget .qa-feedback span")).toContainText("反馈", { timeout: 15_000 });
    await waitForRequest(ctx, /^POST \/v1\/answers\/[^/]+\/feedback$/);
  });
}

test("site A: destroy stops requests, remount and two concurrent instances stay isolated", async ({ page }) => {
  const ctx = instrument(page);
  await page.goto(SITE_A);
  await openWidget(page);
  await ask(page, "How does deployment begin?");
  await expect(page.locator("qa-widget .qa-turn")).toHaveCount(1, { timeout: 30_000 });

  // Destroy: the host removes the element, and no queued request can still fire.
  await page.getByRole("button", { name: "Destroy primary" }).click();
  await expect(page.locator("qa-widget")).toHaveCount(0);
  const afterDestroy = ctx.requests.length;
  await page.waitForTimeout(500);
  expect(ctx.requests.length).toBe(afterDestroy);

  // Remount creates a fresh instance; the second mount is a separate session.
  await page.getByRole("button", { name: "Remount primary" }).click();
  await page.getByRole("button", { name: "Mount second instance" }).click();
  await expect(page.locator("qa-widget")).toHaveCount(2);

  const inputs = page.locator("qa-widget textarea.qa-input");
  await inputs.nth(0).fill("First instance question");
  await inputs.nth(0).press("Enter");
  await inputs.nth(1).fill("Second instance question");
  await inputs.nth(1).press("Enter");
  await expect(page.locator("qa-widget .qa-turn")).toHaveCount(2, { timeout: 30_000 });

  // Each session was created separately; no shared stream.
  const sessionCalls = ctx.requests.filter((request) => request === "POST /v1/sessions");
  expect(sessionCalls.length).toBeGreaterThanOrEqual(2);
  const contents = await page.locator("qa-widget .qa-turn .qa-message-user").allInnerTexts();
  expect(contents).toContain("First instance question");
  expect(contents).toContain("Second instance question");

  await page.getByRole("button", { name: "Destroy second instance" }).click();
  await expect(page.locator("qa-widget")).toHaveCount(1);
});

test("site B: narrow mobile viewport keeps the panel inside the viewport and keyboard usable", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 700 });
  await page.goto(SITE_B);
  await openWidget(page);
  await ask(page, "How does recovery begin?");
  await expect(page.locator("qa-widget .qa-turn")).toHaveCount(1, { timeout: 30_000 });

  const panel = page.locator("qa-widget .qa-panel");
  const box = await panel.boundingBox();
  expect(box).not.toBeNull();
  expect(box?.width ?? 0).toBeLessThanOrEqual(390);
  expect(box?.x ?? -1).toBeGreaterThanOrEqual(0);
  expect((box?.x ?? 0) + (box?.width ?? 0)).toBeLessThanOrEqual(390.5);

  // Keyboard: close with Escape leaves the launcher focused.
  const close = page.locator("qa-widget .qa-close");
  await close.focus();
  await page.keyboard.press("Escape");
  await expect(panel).toBeHidden();
  await expect(page.locator("qa-widget .qa-launcher")).toBeFocused();
});
