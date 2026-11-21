/**
 * Isolated browser E2E for the two ordinary independent-origin hosts.
 *
 * The harness (p4-widget-serve.mjs) starts a throwaway qa-api + qa-worker on a
 * fresh data directory, serves each site over its own HTTPS origin, and runs a
 * deterministic local Ollama protocol stand-in by default. QA_P4_LIVE=1 runs
 * the course script and code-mount demos against installed Ollama models.
 *
 * Ports are separate from the admin suite so both may run at once:
 *   API 28765, API TLS 28766, site A 28767, site B 28768, stand-in 28769.
 */

import { defineConfig } from "@playwright/test";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";

const repo = fileURLToPath(new URL("../../../", import.meta.url));
const channel = process.env.QA_P4_BROWSER_CHANNEL ?? "msedge";
const item7Live = process.env.QA_ITEM7_LIVE === "1";
const adminPort = process.env.QA_ITEM7_ADMIN_PORT ?? "24180";
const apiPort = process.env.QA_P4_API_PORT ?? "28765";

/**
 * OpenSSL is not on the Windows system PATH by default (Git for Windows ships it
 * under mingw64\bin), so hand the harness an absolute path when one is found.
 */
function findOpenssl(): string | undefined {
  const candidates = [
    process.env.QA_OPENSSL,
    "D:\\Program Files\\Git\\mingw64\\bin\\openssl.exe",
    "D:\\Program Files\\Git\\usr\\bin\\openssl.exe",
    "C:\\Program Files\\Git\\mingw64\\bin\\openssl.exe",
    "C:\\Program Files\\Git\\usr\\bin\\openssl.exe",
  ].filter((item): item is string => Boolean(item));
  return candidates.find((candidate) => existsSync(candidate));
}

const openssl = findOpenssl();

export default defineConfig({
  testDir: ".",
  testMatch: item7Live ? "item7-live.e2e.ts"
    : process.env.QA_P4_LIVE === "1" ? "item4-live.e2e.ts" : "p4-widget-hosts.e2e.ts",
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
      env: openssl ? { QA_OPENSSL: openssl } : {},
      reuseExistingServer: false,
      timeout: 180_000,
      stdout: "pipe",
      stderr: "pipe",
    },
    ...(item7Live ? [{
      command: `node scripts/run-bin.mjs vite vite --port ${adminPort} --strictPort`,
      cwd: `${repo}WebUI`,
      url: `http://127.0.0.1:${adminPort}/`,
      env: { QA_API_TARGET: `http://127.0.0.1:${apiPort}` },
      reuseExistingServer: false,
      timeout: 120_000,
    }] : []),
  ],
});
