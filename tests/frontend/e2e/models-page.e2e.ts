/**
 * Real-browser model page: the page must render exactly what the backend host
 * reports. This environment has no live Ollama, so the honest result is zero
 * runtimes/models and an explicit "unknown"/absent state — never an invented
 * model. The page also must not send discovery or install requests on its own.
 */

import { expect, test } from "@playwright/test";

test("models page shows backend-host facts only and never auto-probes", async ({ page }) => {
  const discovery: string[] = [];
  const installs: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (request.method() === "POST" && url.pathname === "/v1/models/discovery") discovery.push(url.pathname);
    if (url.pathname.startsWith("/v1/model-installs")) installs.push(url.pathname);
  });

  await page.goto("/#/models");
  await expect(page.locator("main h1")).toHaveText("模型");
  // Capabilities come from the server; the page reports them, not a static claim.
  await expect(page.locator("main")).toContainText("服务端当前公开的能力");
  await expect(page.locator("main")).toContainText("已配置运行时类型0");
  // With no runtime configured, the list endpoints' provider error is shown
  // verbatim and the tables stay explicitly empty (never invented).
  await expect(page.locator("main")).toContainText("PROVIDER_UNAVAILABLE");
  await expect(page.locator("table", { has: page.locator("caption", { hasText: "运行时" }) })).toContainText(
    "服务端没有提供运行时列表",
  );

  // Loading the page is read-only: no discovery or install is triggered.
  expect(discovery).toEqual([]);
  expect(installs).toEqual([]);

  // The install form cannot submit without a server-advertised runtime target.
  const install = page.locator("form[aria-label=按需安装模型]");
  await expect(install).toBeVisible();
  await expect(install.getByRole("button", { name: "生成安装预览" })).toBeDisabled();
  // No provider URL/path/credential input exists on this page.
  const inputs = await page.locator("main input").evaluateAll((elements) =>
    elements.map((element) => element.outerHTML).join(" "),
  );
  expect(inputs).not.toMatch(/\b(url|endpoint|base_url|api_key|credential)\b/i);
});
