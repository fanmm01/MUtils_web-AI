/**
 * Real-browser conflict flow: import a directory, edit a document by hand, then
 * sync changed source bytes. The preview must report a server-derived conflict,
 * default to blocking the import, require one explicit strategy, create an
 * immutable resolution, and apply it. Nothing is faked: playwright.config.ts
 * starts the real qa-api + qa-worker on a throwaway data dir.
 */

import { randomUUID } from "node:crypto";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { expect, test, type Page } from "@playwright/test";

async function setupKb(page: Page, name: string): Promise<{ kbId: string; corpus: string }> {
  const created = await page.request.post("/v1/kbs", { data: { name } });
  expect(created.status()).toBe(201);
  const kbId = (await created.json()).kb_id as string;
  const sourceId = `src_${randomUUID().replaceAll("-", "")}`;
  const source = await page.request.post(`/v1/kbs/${kbId}/sources`, {
    data: { source_id: sourceId, kb_id: kbId, kind: "upload", display_name: "冲突目录", revision: "r1" },
  });
  expect(source.status()).toBe(201);
  return { kbId, corpus: "" };
}

async function uploadAndConfirm(page: Page, corpus: string, mode: "merge" | "mirror" = "merge"): Promise<string> {
  await page.locator("input[name=directory]").setInputFiles(corpus);
  await expect(page.locator("main")).toContainText("已在浏览器中选择");
  // The panel enables preview only after `POST /uploads/{id}/complete` returned;
  // wait for that verdict, otherwise preview can race ahead of the commit.
  const completed = page.waitForResponse((response) =>
    response.request().method() === "POST" && /\/uploads\/[^/]+\/complete$/.test(new URL(response.url()).pathname),
  );
  await page.getByRole("button", { name: "上传所选文件" }).click();
  expect((await completed).status()).toBe(202);
  await expect(page.locator("main")).toContainText("服务端已核验");
  await expect(page.locator("main")).toContainText("下一步：生成导入预览");
  if (mode !== "merge") {
    await page.locator("select[name=mode]").selectOption(mode);
  }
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
  await page.getByRole("button", { name: "发布此版本" }).first().click();
  await page.getByRole("button", { name: "确认发布" }).click();
  await expect(page.locator("main")).toContainText(`已发布：版本 ${versionId} 现在是活动版本`);
  return versionId;
}

test("import conflict requires an explicit strategy and applies the resolution", async ({ page }, testInfo) => {
  const { kbId } = await setupKb(page, "冲突流程");
  const corpus = join(testInfo.outputDir, "conflict-corpus");
  mkdirSync(corpus, { recursive: true });
  writeFileSync(join(corpus, "a.md"), "# A\n\n来源第一版\n");

  await page.goto(`/#/imports?kb=${encodeURIComponent(kbId)}`);
  await expect(page.locator("main")).toContainText("上传本机目录 · 冲突目录");
  await uploadAndConfirm(page, corpus);

  // Edit the imported document by hand: this creates a manual revision.
  const docs = await (await page.request.get(`/v1/kbs/${kbId}/documents`)).json();
  const document = (docs.items as Array<{ document_id: string }>)[0];
  if (!document) throw new Error("imported document missing");
  const detail = await (await page.request.get(`/v1/documents/${document.document_id}`)).json();
  const edited = await page.request.patch(`/v1/documents/${document.document_id}`, {
    data: {
      kb_id: kbId, title: "a.md", text: "手工修订版",
      expected_revision_id: detail.document.latest_revision_id,
    },
  });
  expect(edited.status()).toBe(200);
  const editedVersion = (await edited.json()).version_id as string;
  await page.request.post(`/v1/versions/${editedVersion}/publish`, { data: { expected_active_version_id: (await (await page.request.get(`/v1/kbs/${kbId}`)).json()).active_version_id } });

  // Change the source bytes and upload again: preview must now report a conflict.
  writeFileSync(join(corpus, "a.md"), "# A\n\n来源第二版\n");
  await page.locator("input[name=directory]").setInputFiles(corpus);
  await expect(page.locator("main")).toContainText("已在浏览器中选择");
  const secondComplete = page.waitForResponse((response) =>
    response.request().method() === "POST" && /\/uploads\/[^/]+\/complete$/.test(new URL(response.url()).pathname),
  );
  await page.getByRole("button", { name: "上传所选文件" }).click();
  expect((await secondComplete).status()).toBe(202);
  await expect(page.locator("main")).toContainText("下一步：生成导入预览");
  await page.getByRole("button", { name: "生成导入预览" }).click();
  const preview = page.locator("[aria-label=导入预览结果]");
  await expect(preview).toContainText("服务端报告的冲突");
  await expect(preview).toContainText("a.md");

  const confirm = preview.getByRole("button", { name: "确认导入" });
  await expect(confirm).toBeDisabled();
  const resolve = preview.getByRole("button", { name: "生成冲突解决记录" });
  await expect(resolve).toBeDisabled();
  const radios = preview.locator(".conflict-choice input[type=radio]");
  await expect(radios).toHaveCount(3);
  expect(await radios.evaluateAll((inputs) => inputs.some((input) => (input as HTMLInputElement).checked))).toBe(false);

  await preview.locator("input[value=keep_manual]").check();
  await expect(resolve).toBeEnabled();
  const resolution = page.waitForResponse((response) =>
    response.request().method() === "POST" && /\/imports\/[^/]+\/resolve$/.test(new URL(response.url()).pathname),
  );
  await resolve.click();
  const resolved = await resolution;
  expect(resolved.status()).toBe(200);
  const resolutionId = (await resolved.json()).resolution_id as string;
  expect(resolutionId).toMatch(/^res_/);
  await expect(preview).toContainText("已生成冲突解决记录");
  await expect(confirm).toBeEnabled();

  const importCall = page.waitForRequest((request) =>
    request.method() === "POST" && /\/imports$/.test(new URL(request.url()).pathname),
  );
  await confirm.click();
  const body = (await (await importCall).postDataJSON()) as { resolution_id?: string };
  expect(body.resolution_id).toBe(resolutionId);

  const jobs = page.locator("article.job");
  await expect(jobs.first()).toHaveAttribute("data-state", "succeeded", { timeout: 30_000 });
  // keep_manual kept the manual text; the source bytes did not overwrite it.
  const after = await (await page.request.get(`/v1/documents/${document.document_id}`)).json();
  expect(after.revision.normalized_text).toBe("手工修订版");
});
