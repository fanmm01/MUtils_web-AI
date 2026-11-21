import { createHash } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { expect, test, type APIResponse, type Page } from "@playwright/test";
import type { Answer, AnswerEventV2, Feedback, Issue } from "@qa/client";

const api = `https://127.0.0.1:${process.env.QA_P4_API_TLS_PORT ?? "28766"}`;
const host = `https://127.0.0.1:${process.env.QA_P4_SITE_A_PORT ?? "28767"}/auto.html`;
const admin = `http://127.0.0.1:${process.env.QA_ITEM7_ADMIN_PORT ?? "24180"}`;
const supplementTitle = "远苔步道测绘记录";
const supplementText = "远苔步道的观景台海拔为 628 米。";
const altitude = /628\s*米/;

async function body<T>(response: APIResponse): Promise<T> {
  await expect(response).toBeOK();
  return response.json() as Promise<T>;
}

async function ask(page: Page, question: string) {
  await page.goto(host);
  const widget = page.locator("qa-widget");
  await widget.locator(".qa-launcher").click();
  const eventsResponse = page.waitForResponse((response) => response.url().startsWith(`${api}/v1/answers/`)
    && new URL(response.url()).pathname.endsWith("/events")
    && (response.headers()["content-type"] ?? "").includes("text/event-stream"),
  { timeout: 65_000 });
  const input = widget.locator("textarea");
  await input.fill(question);
  await input.press("Enter");
  const response = await eventsResponse;
  expect(response.ok()).toBe(true);
  const events = (await response.text()).split(/\r?\n/)
    .filter((line) => line.startsWith("data: "))
    .map((line) => JSON.parse(line.slice(6)) as AnswerEventV2);
  const terminal = events.at(-1);
  expect(terminal?.answer_id).toBeTruthy();
  const answer = await body<Answer>(await page.request.get(`${api}/v1/answers/${terminal!.answer_id}`));
  expect(answer.question).toBe(question);
  const turn = widget.locator(`.qa-turn[data-answer-id="${answer.answer_id}"]`);
  return { answer, turn, terminal: terminal!.event };
}

async function react(asked: Awaited<ReturnType<typeof ask>>, page: Page, rating: "like" | "dislike") {
  const endpoint = `${api}/v1/answers/${asked.answer.answer_id}/feedback`;
  const responsePromise = page.waitForResponse((response) =>
    response.url() === endpoint && response.request().method() === "POST");
  await asked.turn.getByRole("button", { name: rating === "like" ? "有帮助" : "需改进" }).click();
  const response = await responsePromise;
  expect(response.status()).toBe(201);
  const feedback = await response.json() as Feedback;
  expect(feedback.rating).toBe(rating);
  await expect(asked.turn).toContainText(rating === "like" ? "已记录认可反馈" : "已记录不认可反馈");
  const replay = await body<Feedback>(await page.request.post(endpoint, { data: response.request().postDataJSON() }));
  expect(replay.feedback_id).toBe(feedback.feedback_id);
  return feedback;
}

test("real feedback, automatic capture and verified knowledge supplement", async ({ page }, info) => {
  const fixture = JSON.parse(await readFile(new URL("../../../docs/course/evidence/item5_holdout.json", import.meta.url), "utf8"));
  const questions = new Map<string, string>(fixture.cases.map(
    (item: { id: string; question: string }) => [item.id, item.question]));
  const issues = () => page.request.get(`${admin}/v1/issues`).then(body<Issue[]>);
  expect(await issues()).toEqual([]);

  const liked = await ask(page, questions.get("D04")!);
  expect(liked.answer.text).toContain("08:30");
  const positive = await react(liked, page, "like");
  expect(await issues()).toEqual([]);

  const disliked = await ask(page, questions.get("D06")!);
  expect(disliked.answer.text).toContain("17:20");
  const negative = await react(disliked, page, "dislike");
  const manualIssues = await issues();
  expect(manualIssues).toHaveLength(1);
  const manual = manualIssues[0]!;
  expect(manual).toMatchObject({
    source: "user_dislike", answer_id: disliked.answer.answer_id, feedback_id: negative.feedback_id,
  });

  const refused = await ask(page, questions.get("U07")!);
  expect(refused.terminal).toBe("answer.refused");
  expect(refused.answer).toMatchObject({ status: "refused", refusal_reason: "no_evidence", text: "", citations: [] });
  const oldTarget = refused.answer.resolved_scope?.targets[0];
  expect(oldTarget?.version_id).toBeTruthy();
  const generator = refused.answer.binding?.roles?.find((role) => role.role === "generator")?.identity;
  expect(generator).toMatchObject({ exact_tag: "qwen3:8b", runtime_target_id: "ollama" });
  const automatic = (await issues()).find((issue) => issue.answer_id === refused.answer.answer_id);
  expect(automatic).toMatchObject({
    question: refused.answer.question, source: "refused_answer", reason: "no_evidence", status: "open",
  });
  expect(automatic?.feedback_id ?? null).toBeNull();

  const followup = await react(refused, page, "dislike");
  const afterDislike = await issues();
  expect(afterDislike).toHaveLength(2);
  expect(afterDislike.filter((issue) => issue.answer_id === refused.answer.answer_id)).toEqual([
    expect.objectContaining({ issue_id: automatic!.issue_id, source: "refused_answer", feedback_id: followup.feedback_id }),
  ]);

  await page.goto(`${admin}/#/issues`);
  const issueRow = page.locator(`[data-issue-id="${automatic!.issue_id}"]`);
  await issueRow.getByRole("button", { name: "处理" }).click();
  const workspace = page.locator(`[data-issue-workspace="${automatic!.issue_id}"]`);
  await expect(workspace).toContainText(refused.answer.question);
  await expect(workspace).toContainText("资料不足");
  await expect(workspace).toContainText(oldTarget!.version_id);
  await expect(workspace).toContainText("qwen3:8b");

  await workspace.getByLabel("补充类型").selectOption("document");
  await workspace.getByLabel("文档标题").fill(supplementTitle);
  await workspace.getByLabel("文档正文").fill(supplementText);
  const draftResponse = page.waitForResponse((response) => /\/kbs\/[^/]+\/documents$/.test(response.url())
    && response.request().method() === "POST");
  await workspace.getByRole("button", { name: "创建补充内容" }).click();
  const drafted = await draftResponse;
  expect(drafted.ok()).toBe(true);
  const draft = await drafted.json() as { version_id: string; requires_publish: boolean };
  expect(draft.requires_publish).toBe(true);
  const staged = await body<{ state: string }>(await page.request.get(`${admin}/v1/versions/${draft.version_id}`));
  expect(staged.state).toBe("ready");
  const oldKB = await body<{ active_version_id: string }>(
    await page.request.get(`${admin}/v1/kbs/${oldTarget!.kb_id}`));
  expect(oldKB.active_version_id).toBe(oldTarget!.version_id);
  const publishResponse = page.waitForResponse((response) => /\/versions\/[^/]+\/publish$/.test(response.url()));
  await workspace.getByRole("button", { name: "发布补充版本" }).click();
  const publishedResponse = await publishResponse;
  expect(publishedResponse.ok()).toBe(true);
  const published = await publishedResponse.json() as {
    version_id: string; document_revisions: Record<string, string>;
  };
  expect(published.version_id).toBe(draft.version_id);
  expect(published.version_id).not.toBe(oldTarget!.version_id);
  const originalSnapshot = await body<typeof published>(
    await page.request.get(`${admin}/v1/versions/${oldTarget!.version_id}`));
  const added = Object.values(published.document_revisions)
    .filter((revision) => !Object.values(originalSnapshot.document_revisions).includes(revision));
  expect(added).toHaveLength(1);
  const linked = { linked_version_id: published.version_id, linked_revision_id: added[0] };
  const issueUrl = `${admin}/v1/issues/${automatic!.issue_id}`;
  const verifyButton = workspace.getByRole("button", { name: "确认补库已验证" });
  await expect(verifyButton).toBeDisabled();
  const early = await page.request.patch(issueUrl, { data: { ...linked, verify_supplement: true } });
  expect(early.status()).toBe(422);

  const profiles = await body<{ items: { profile_id: string }[] }>(
    await page.request.get(`${admin}/v1/inference-profiles`));
  await workspace.getByLabel("复测推理配置").selectOption(profiles.items[0]!.profile_id);
  await workspace.getByRole("button", { name: "复测原问题" }).click();
  await expect(verifyButton).toBeEnabled({ timeout: 65_000 });
  const current = await body<Issue>(await page.request.get(issueUrl));
  const retest = await body<Answer>(await page.request.get(`${admin}/v1/answers/${current.retest_answer_id}`));
  expect(retest).toMatchObject({ question: refused.answer.question, status: "completed" });
  expect(retest.text).toMatch(altitude);
  const citation = retest.citations?.find((entry) =>
    entry.revision_id === linked.linked_revision_id && entry.version_id === linked.linked_version_id);
  expect(citation?.quote).toContain(supplementText);

  const unrelated = await page.request.patch(issueUrl, { data: {
    ...linked,
    linked_revision_id: Object.values(originalSnapshot.document_revisions)[0],
    retest_answer_id: retest.answer_id,
    verify_supplement: true,
  } });
  expect(unrelated.status()).toBe(422);
  const openCited = workspace.getByRole("list", { name: "复测引用" })
    .locator("li", { hasText: supplementText }).getByRole("link", { name: "打开复测引用原文" }).first();
  const [reader] = await Promise.all([page.waitForEvent("popup"), openCited.click()]);
  await expect(reader.locator("#citation")).toBeInViewport();
  await expect(reader.locator(".reader-body")).toContainText(supplementText);
  await expect(reader.locator(".reader-meta")).toContainText("引用正文范围");
  const readerUrl = reader.url();
  await reader.close();

  await workspace.getByLabel("解决说明").fill("已核对原题、测绘记录及复测引用。");
  await verifyButton.click();
  await expect(workspace).toContainText("补库已验证");
  const resolved = await body<Issue>(await page.request.get(issueUrl));
  expect(resolved).toMatchObject({
    ...linked, status: "resolved", supplement_verified: true, retest_answer_id: retest.answer_id,
  });
  expect(await issues()).toHaveLength(2);
  await page.reload();
  await issueRow.getByRole("button", { name: "处理" }).click();
  await expect(workspace.getByRole("link", { name: "打开复测引用原文" }).first()).toBeVisible();
  await expect(workspace).toContainText("补库已验证");
  await expect(verifyButton).toBeDisabled();
  await page.screenshot({ path: info.outputPath("verified-feedback-loop.png") });

  const receipt = {
    browser: info.project.use.channel, generator, corpus_sha256: createHash("sha256").update(fixture.corpus["trail.md"]).digest("hex"),
    positive, negative, manual, original: refused.answer, automatic, followup, afterDislike,
    draft, staged, published, retest, citation, readerUrl, resolved,
    rejected: { beforeRetest: early.status(), unrelatedRevision: unrelated.status() },
  };
  const evidence = JSON.stringify(receipt, null, 2) + "\n";
  await info.attach("feedback-loop", { body: evidence, contentType: "application/json" });
  const directory = process.env.QA_P4_EVIDENCE_DIR;
  if (directory) {
    await mkdir(directory, { recursive: true });
    await writeFile(join(directory, "item7-browser.json"), evidence);
  }
});
