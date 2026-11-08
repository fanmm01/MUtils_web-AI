/**
 * Isolated browser E2E for the two ordinary independent-origin hosts.
 *
 * The harness (p4-widget-serve.mjs) starts a throwaway qa-api + qa-worker on a
 * fresh data directory, serves each site over its own HTTPS origin, and runs a
 * deterministic local Ollama protocol stand-in. The stand-in exercises the real
 * HTTP/SSE protocol end to end; it is NOT live model quality evidence.
 *
 * Ports are separate from the admin suite so both may run at once:
 *   API 28765, API TLS 28766, site A 28767, site B 28768, stand-in 28769.
 */

import { defineConfig } from "@playwright/test";
import { fileURLToPath } from "node:url";

const repo = fileURLToPath(new URL("../../../", import.meta.url));
const channel = process.env.QA_P4_BROWSER_CHANNEL ?? "msedge";

export default defineConfig({
  testDir: ".",
  testMatch: "p4-widget-hosts.e2e.ts",
  outputDir: "./test-results-p4",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 240_000,
  expect: { timeout: 20_000 },
  reporter: [["list"]],
  use: {
    ...(channel ? { channel } : {}),
    headless: true,
    ignoreHTTPSErrors: true,
    trace: "retain-on-failure",
  },
  webServer: [
    {
      command: "node tests/frontend/e2e/p4-widget-serve.mjs",
      cwd: repo,
      url: "http://127.0.0.1:28770/",
      env: {},
      reuseExistingServer: false,
      timeout: 180_000,
      stdout: "pipe",
      stderr: "pipe",
    },
  ],
});
