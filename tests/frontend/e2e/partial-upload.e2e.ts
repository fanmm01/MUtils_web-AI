import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test, type Page } from "@playwright/test";
import { ensurePublished } from "./publish-helpers.js";

async function importAndPublish(page: Page): Promise<string> {
  await page.getByRole("button", { name: "生成导入预览" }).click();
  await expect(page.locator("[aria-label=导入预览结果]")).toBeVisible();
  const jobs = page.locator("article.job");
  const before = await jobs.count();
  await page.getByRole("button", { name: "确认导入" }).click();
  await expect(jobs).toHaveCount(before + 1);
  const card = jobs.first();
  await expect(card).toHaveAttribute("data-state", "succeeded", { timeout: 30_000 });
  const versionId = (
    await card.locator("dt", { hasText: "结果版本" }).locator("xpath=following-sibling::dd[1]").innerText()
  ).trim();
  expect(versionId).toMatch(/^ver_/);
  await ensurePublished(page, versionId);
  return versionId;
}

test("browser uploads five formats and preserves unselected files on a partial import", async ({ page }, testInfo) => {
  const corpus = join(testInfo.outputDir, "partial-corpus");
  const repo = fileURLToPath(new URL("../../../", import.meta.url));
  const python = join(repo, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  execFileSync(python, [join(repo, "tests/course_format_fixtures.py"), corpus]);

  const created = await page.request.post("/v1/kbs", { data: { name: "partial-upload-e2e" } });
  expect(created.status()).toBe(201);
  const kbId = (await created.json()).kb_id as string;
  const sourceId = `src_${randomUUID().replaceAll("-", "")}`;
  const source = await page.request.post(`/v1/kbs/${kbId}/sources`, {
    data: { source_id: sourceId, kb_id: kbId, kind: "upload", display_name: "folder", revision: "r1" },
  });
  expect(source.status()).toBe(201);

  const importRequests: Array<{ path: string; selection: unknown }> = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (request.method() !== "POST" || !/\/imports(?:\/preview)?$/.test(path)) return;
    importRequests.push({ path, selection: request.postDataJSON()?.selection });
  });
  await page.goto(`/#/imports?kb=${encodeURIComponent(kbId)}`);
  await expect(page.locator("main")).toContainText("上传本机目录 · folder");
  await page.locator("input[name=directory]").setInputFiles(corpus);
  await expect(page.locator(".file-list input[type=checkbox]")).toHaveCount(5);
  await page.getByRole("button", { name: "上传所选文件" }).click();
  await expect(page.locator("main")).toContainText("服务端已核验 5 个文件");
  const first = await importAndPublish(page);
  const firstVersion = await (await page.request.get(`/v1/versions/${first}`)).json();
  expect(Object.keys(firstVersion.document_revisions)).toHaveLength(5);
  for (const [marker, locator] of [
    ["orchidmarkdown", { kind: "markdown_lines", start_line: 1 }],
    ["cobalttxt", { kind: "text_lines", start_line: 1, end_line: 2 }],
    ["mapleword", { kind: "word_paragraph", paragraph: 0 }],
    ["silversheet", { kind: "excel_range", sheet: "Fixture", cell_range: "A1:B1" }],
    ["vermilionpdf", { kind: "pdf_page", page: 2 }],
  ] as const) {
    const response = await page.request.post("/v1/search", {
      data: { question: marker, selection: { mode: "explicit", targets: [{ kb_id: kbId, version_id: first }] }, top_k: 1 },
    });
    expect(response.ok()).toBe(true);
    expect((await response.json()).hits[0]).toMatchObject({
      text: expect.stringContaining(marker),
      locator,
    });
  }

  writeFileSync(join(corpus, "fixture.md"), "**updatedorchidmarkdown**\n");
  await page.locator("input[name=directory]").setInputFiles(corpus);
  const unselected = page.locator(".file-list label").filter({ hasNotText: "fixture.md（" });
  await expect(unselected).toHaveCount(4);
  for (const label of await unselected.all()) await label.locator("input[type=checkbox]").uncheck();
  await expect(page.locator("main")).toContainText("勾选 1 个");
  await page.getByRole("button", { name: "上传所选文件" }).click();
  await expect(page.locator("main")).toContainText("这是部分上传");
  const second = await importAndPublish(page);
  expect(second).not.toBe(first);

  expect(importRequests.slice(-2)).toEqual([
    { path: `/v1/kbs/${kbId}/imports/preview`, selection: { include_globs: [], exclude_globs: [], relative_paths: ["fixture.md"] } },
    { path: `/v1/kbs/${kbId}/imports`, selection: { include_globs: [], exclude_globs: [], relative_paths: ["fixture.md"] } },
  ]);
  const secondVersion = await (await page.request.get(`/v1/versions/${second}`)).json();
  expect(Object.keys(secondVersion.document_revisions).sort()).toEqual(
    Object.keys(firstVersion.document_revisions).sort(),
  );
  const changed = Object.keys(secondVersion.document_revisions).filter(
    (id) => secondVersion.document_revisions[id] !== firstVersion.document_revisions[id],
  );
  expect(changed).toHaveLength(1);
  const updated = await (await page.request.get(`/v1/documents/${changed[0]}`)).json();
  expect(updated.revision.relative_path).toBe("fixture.md");
  expect(updated.revision.normalized_text).toContain("updatedorchidmarkdown");
});
