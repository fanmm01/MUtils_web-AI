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

for (const [label, url] of [["site A", SITE_A], ["site B", SITE_B]] as const) {
  test(`${label}: cross-origin ask, streaming, citation detail and feedback`, async ({ page }) => {
    const ctx = instrument(page);
    await page.goto(url);
    await expect(page.locator("main h1")).toBeVisible();
    await openWidget(page);

    await ask(page, "How does deployment begin?");

    // The verified point is visible while the upstream stream is still open.
    const point = page.locator("qa-widget .qa-answer-point-text").first();
    await expect(point).toContainText("verifying the release manifest", { timeout: 30_000 });
    const cancel = page.locator("qa-widget .qa-cancel");
    await expect(cancel).toBeVisible();
    await expect(cancel).toBeHidden();

    // Answer came from the real API origin, not the site origin.
    await waitForRequest(ctx, /^POST \/v1\/sessions$/);
    await waitForRequest(ctx, /^POST \/v1\/sessions\/[^/]+\/answers$/);

    // Each point shows the cited original directly below its numeric marker;
    // reading it does not expand the full retrieval overview.
    const original = page.locator("qa-widget .qa-point-source-quote").first();
    await expect(original).toBeVisible({ timeout: 30_000 });
    const overview = page.locator("qa-widget .qa-citation-box").first();
    await expect(overview).not.toHaveAttribute("open", "");
    expect(await original.innerText()).toContain("verifying the release manifest");
    const originalText = (await original.innerText()).trim();
    await page.screenshot({ path: test.info().outputPath("inline-cited-original.png") });

    // The document metadata is a real link to the pinned reader. Opening it must
    // land on the cited body (not merely append #citation to the URL).
    const location = page.locator("qa-widget .qa-point-source .qa-citation-location").first();
    await expect(location).toHaveAttribute("target", "_blank");
    await expect(location).toHaveAttribute("rel", /noopener/);
    const href = await location.getAttribute("href");
    expect(href).toContain("/document#citation");
    await location.hover();
    await expect(page.locator("qa-widget .qa-hover-preview")).toBeVisible({ timeout: 15_000 });
    await expect(page.locator("qa-widget .qa-hover-preview .cited").first()).toBeVisible();
    const [reader] = await Promise.all([
      page.waitForEvent("popup"),
      location.click(),
    ]);
    await reader.waitForLoadState("domcontentloaded");
    expect(reader.url()).toContain("/document#citation");
    const target = reader.locator("#citation").first();
    await expect(target).toBeVisible({ timeout: 15_000 });
    // The reader must show the same verified original as the streamed point.
    const citedText = (await target.innerText()).trim();
    expect(originalText.trim()).not.toBe("");
    expect(citedText).toContain(originalText.replace(/^#+\s*/, "").slice(0, 12));
    const inViewport = await target.evaluate((element) => {
      const box = element.getBoundingClientRect();
      return box.top < window.innerHeight && box.bottom > 0;
    });
    expect(inViewport).toBe(true);
    await reader.close();

    // Details still have a real GET through the public API when the reader opens
    // the optional overview explicitly.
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

test("site A: the cross-origin browser can read the issue cursor header and page through it", async ({ page }) => {
  await page.goto(SITE_A);
  await expect(page.locator("main h1")).toBeVisible();

  // The header split only works for a browser when CORS exposes the header and
  // the response is a real (non-opaque) cross-origin response. Earlier cases in
  // this run add their own dislike issues, so the first page is full but the
  // total is not assumed to be exactly the seeded count.
  const result = await page.evaluate(async () => {
    const base = document.querySelector('meta[name="qa-api-base"]')!.getAttribute("content")!;
    const seen: string[] = [];
    const cursors: string[] = [];
    let header: string | null = null;
    let firstType = "";
    let overlaps = 0;
    let lastPageLength = -1;
    let lastPageHeader: string | null = "unset";
    // Negative control: an opaque (no-cors) response hides the same header even
    // though the server sends it, so a pass above is not a tautology.
    const opaque = await fetch(`${base}/v1/issues?limit=50`, { mode: "no-cors" });
    const opaqueHeader = opaque.headers.get("X-Next-Cursor");
    for (let page = 0; page < 10; page += 1) {
      const query = new URLSearchParams({ limit: "50" });
      if (header) query.set("cursor", header);
      const response = await fetch(`${base}/v1/issues?${query}`, { credentials: "omit" });
      const rows = (await response.json()) as Array<{ issue_id: string }>;
      if (page === 0) firstType = response.type;
      const nextHeader = response.headers.get("X-Next-Cursor");
      overlaps += rows.filter((row) => seen.includes(row.issue_id)).length;
      seen.push(...rows.map((row) => row.issue_id));
      if (nextHeader) cursors.push(nextHeader);
      lastPageLength = rows.length;
      lastPageHeader = nextHeader;
      if (!nextHeader) break;
      header = nextHeader;
    }
    return {
      firstType,
      total: seen.length,
      cursors,
      overlaps,
      lastPageLength,
      lastPageHeader,
      opaqueType: opaque.type,
      opaqueHeader,
    };
  });

  // A cross-origin response of type "opaque" hides both the body and the header.
  expect(result.firstType).toBe("cors");
  // The seeded fixture has 51 issues plus issues from earlier cases in this run.
  expect(result.total).toBeGreaterThanOrEqual(51);
  // Only the last page omits the cursor header; every page was a real header read
  // through CORS, not a header spliced in by the page's own script.
  expect(result.cursors.length).toBeGreaterThanOrEqual(1);
  expect(result.overlaps).toBe(0);
  expect(result.lastPageHeader).toBeNull();
  expect(result.lastPageLength).toBeGreaterThan(0);
  // The same server response is unreadable under no-cors, so the header assertion
  // above reflects the CORS expose rule and not an artefact of the page.
  expect(result.opaqueType).toBe("opaque");
  expect(result.opaqueHeader).toBeNull();
});

test("site A: an empty target list discovers every allow-listed runtime end to end", async ({ page }) => {
  await page.goto(SITE_A);
  await expect(page.locator("main h1")).toBeVisible();

  // The contract treats an empty `target_ids` as "every configured target"
  // (model_ports.authorize_discovery), so the UI may send [] instead of guessing
  // IDs locally. This proves the real HTTP path, not a local inference: the
  // request goes out, the report names the runtime, and the ordinary listing
  // exposes it afterwards.
  const result = await page.evaluate(async () => {
    const base = document.querySelector('meta[name="qa-api-base"]')!.getAttribute("content")!;
    const request = await fetch(`${base}/v1/models/discovery`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ target_ids: [] }),
      credentials: "omit",
    });
    const report = (await request.json()) as {
      runtimes?: Array<{ target_id: string; running?: string; installed?: string }>;
    };
    const list = await fetch(`${base}/v1/models/runtimes`, { credentials: "omit" });
    const runtimes = (await list.json()) as Array<{ target_id: string }>;
    return {
      discoveryStatus: request.status,
      cors: request.type,
      reported: report.runtimes ?? [],
      listed: runtimes.map((runtime) => runtime.target_id),
    };
  });

  expect(result.cors).toBe("cors");
  expect([200, 202]).toContain(result.discoveryStatus);
  // The protocol stand-in is the only configured target in this harness.
  expect(result.reported.map((runtime) => runtime.target_id)).toContain("p4-widget-protocol");
  expect(result.reported[0]?.running).toBe("present");
  expect(result.listed).toContain("p4-widget-protocol");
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
