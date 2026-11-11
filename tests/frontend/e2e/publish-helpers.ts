/**
 * One publish step for the admin E2E flows.
 *
 * The server may publish a built snapshot itself (plan §3.2.1: an ordinary
 * import or edit becomes searchable without a second manual step) or leave it
 * READY for the explicit publish panel. Both are legitimate; the helper waits
 * for whichever the server chose and only then asserts the version is active —
 * it never assumes a button exists and never fabricates "published".
 */
import { expect, type Locator, type Page } from "@playwright/test";

export async function ensurePublished(
  page: Page,
  versionId: string,
  editor?: Locator,
): Promise<void> {
  const scope: Page | Locator = editor ?? page;
  const publish = scope.getByRole("button", { name: "发布此版本" }).first();
  // Either the panel appears (staged) or the version is already active.
  await expect
    .poll(async () => (await publish.count()) > 0 || (await isActive(page, versionId)), { timeout: 15_000 })
    .toBe(true);
  if ((await publish.count()) > 0) {
    await publish.click();
    await page.getByRole("button", { name: "确认发布" }).click();
    // The success line appears in the page or in the editor that published it.
    await expect(editor ?? page.locator("body")).toContainText(`已发布：版本 ${versionId} 现在是活动版本`);
  }
  await expect.poll(async () => isActive(page, versionId), { timeout: 15_000 }).toBe(true);
}

/** Ask the server; the UI's own text is not evidence of the active pointer. */
async function isActive(page: Page, versionId: string): Promise<boolean> {
  const response = await page.request.get("/v1/kbs");
  if (!response.ok()) return false;
  const page_ = (await response.json()) as { items?: Array<{ active_version_id?: string | null }> };
  return (page_.items ?? []).some((kb) => kb.active_version_id === versionId);
}
