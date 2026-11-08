/** Feedback inbox and the public-API supplement, publish, retest, resolve flow. */

import { subscribeAnswer } from "@qa/client";
import type { AnswerEventV2, Issue, IssueStatus, RetrievalSelection } from "@qa/client";
import { dataTable, facts, formatTime, idText, row } from "../components/data.js";
import {
  attempt,
  button,
  createStatusArea,
  describeError,
  field,
  h,
  isConflict,
  note,
  pageIntro,
  section,
  toolbar,
  type StatusArea,
} from "../components/ui.js";
import type { PageContext } from "../state.js";

const PAGE_SIZE = 50;
const STATUS_OPTIONS: ReadonlyArray<readonly [IssueStatus | "", string]> = [
  ["", "全部"],
  ["open", "待处理"],
  ["linked", "已关联补库"],
  ["resolved", "已解决"],
];
const STATUS_LABEL: Record<IssueStatus, string> = { open: "待处理", linked: "已关联补库", resolved: "已解决" };

export function renderIssuesPage(ctx: PageContext): HTMLElement {
  const status = createStatusArea();
  const filter = h("select", { name: "status" });
  for (const [value, label] of STATUS_OPTIONS) filter.append(h("option", { value }, label));
  const table = dataTable("问题列表", ["问题", "来源", "状态", "回答 ID", "创建时间", "操作"]);
  const detail = h("div", { class: "issue-workspace" });
  let cursor: string | null = null;
  let generation = 0;
  const more = button("加载更多", () => void load(false));
  more.hidden = true;

  const issueRow = (issue: Issue): HTMLTableRowElement => row([
    issue.question,
    issue.source ?? "user_dislike",
    STATUS_LABEL[issue.status ?? "open"],
    idText(issue.answer_id),
    formatTime(issue.created_at),
    button("处理", () => void openSelected(issue.issue_id)),
  ], { "data-issue-id": issue.issue_id });

  async function load(reset: boolean, clearDetail = reset): Promise<void> {
    const current = ++generation;
    if (reset) {
      cursor = null;
      if (clearDetail) detail.replaceChildren();
      table.setMessage("正在加载…");
    }
    const query = {
      status: filter.value ? filter.value as IssueStatus : undefined,
      limit: PAGE_SIZE,
      cursor: reset ? undefined : cursor ?? undefined,
    };
    const outcome = await attempt(status, "查询问题", () =>
      ctx.client.listIssues(query, { signal: ctx.signal }),
    );
    if (ctx.signal.aborted || current !== generation) return;
    if (!outcome.ok) {
      table.setMessage(`加载失败：${describeError(outcome.error).title}`, "error");
      more.hidden = true;
      return;
    }
    const items = outcome.value ?? [];
    if (reset) table.setRows(items.map(issueRow), "没有符合条件的问题。");
    else table.appendRows(items.map(issueRow));
    cursor = items.length === PAGE_SIZE ? items.at(-1)?.issue_id ?? null : null;
    more.hidden = cursor === null;
  }

  async function openSelected(issueId: string): Promise<void> {
    detail.replaceChildren(note("正在读取问题和原回答…"));
    const outcome = await attempt(status, "读取问题", () => ctx.client.getIssue(issueId, { signal: ctx.signal }));
    if (!outcome.ok || ctx.signal.aborted) return;
    detail.replaceChildren(await issueWorkspace(ctx, outcome.value, status, () => void load(true, false)));
  }

  const filterRow = toolbar(field("状态", filter), button("查询", () => void load(true)));
  filter.addEventListener("change", () => void load(true));
  void load(true);
  return h("div", { class: "page" },
    pageIntro("问题反馈", "审核真实反馈，补充原问题知识库，发布修订并复测后记录处理结论。"),
    section("问题列表", filterRow, status.element, table.element, more),
    section("问题处理", detail),
  );
}

export async function filterIssues(ctx: PageContext, issueStatus: IssueStatus | "", status: StatusArea): Promise<Issue[] | null> {
  const outcome = await attempt(status, "查询问题", () =>
    ctx.client.listIssues(issueStatus ? { status: issueStatus, limit: PAGE_SIZE } : { limit: PAGE_SIZE }, { signal: ctx.signal }),
  );
  return outcome.ok ? outcome.value : null;
}

export function openIssue(issue: Issue, slot: HTMLElement): void {
  slot.replaceChildren(
    h("h3", {}, issue.question),
    facts([
      ["问题 ID", idText(issue.issue_id)],
      ["来源", issue.source ?? "user_dislike"],
      ["状态", STATUS_LABEL[issue.status ?? "open"]],
      ["回答 ID", idText(issue.answer_id)],
      ["原反馈 ID", idText(issue.feedback_id ?? null)],
      ["分配给", idText(issue.assigned_principal_id ?? null)],
      ["关联修订", idText(issue.linked_revision_id ?? null)],
      ["关联版本", idText(issue.linked_version_id ?? null)],
      ["复测回答", idText(issue.retest_answer_id ?? null)],
      ["处理结论", issue.resolution_note || "—"],
      ["处理人 / 时间", issue.resolved_by ? `${issue.resolved_by} · ${formatTime(issue.resolved_at)}` : "—"],
      ["并发修订", String(issue.revision)],
    ]),
  );
}

async function issueWorkspace(
  ctx: PageContext,
  initial: Issue,
  status: StatusArea,
  refreshList: () => void,
): Promise<HTMLElement> {
  let issue = initial;
  let linkedVersionId: string | null = issue.linked_version_id ?? null;
  let linkedRevisionId: string | null = issue.linked_revision_id ?? null;
  let retestAnswerId: string | null = issue.retest_answer_id ?? null;
  let createdVersionId: string | null = null;
  let createdRevisionId: string | null = null;
  const answerSlot = h("div", {});
  const historyStatus = createStatusArea();
  const workflowStatus = createStatusArea();
  workflowStatus.element.dataset.role = "workflow-status";
  const sourceSlot = h("div", {});
  const sourceLoad = await attempt(status, "读取原回答", () => ctx.client.getAnswer(issue.answer_id, { signal: ctx.signal }));
  if (!sourceLoad.ok) return h("article", { class: "editor", "data-issue-workspace": issue.issue_id }, h("h3", {}, issue.question), status.element);
  const original = sourceLoad.value;
  // Refused answers keep their scope when selection resolved; evidential
  // refusals do too. Only the unresolved-selection branch has no scope, and it
  // still carries requested_selection. Fall back to that; the server's link
  // validation remains the final authority on which KB may be linked.
  const requested = original.requested_selection;
  const allowedTargets = original.resolved_scope?.targets
    ?? (requested && requested.mode === "explicit" ? requested.targets.map((target) => ({ kb_id: target.kb_id, version_id: target.version_id ?? "" })) : []);
  const catalogFallback = allowedTargets.length === 0;
  const targetSelect = h("select", { name: "supplement_kb" });
  const targetOptions: Array<{ kb_id: string; version_id: string }> = [];
  if (catalogFallback) {
    const catalog = await attempt(status, "读取知识库目录", () => ctx.client.getKnowledgeCatalog({ signal: ctx.signal }));
    if (catalog.ok) {
      for (const item of catalog.value.items ?? []) {
        targetOptions.push({ kb_id: item.kb_id, version_id: "" });
        targetSelect.append(h("option", { value: item.kb_id }, item.name));
      }
    }
  } else {
    for (const target of allowedTargets) {
      const kb = await attempt(status, "读取原知识库", () => ctx.client.getKB(target.kb_id, { signal: ctx.signal }));
      targetOptions.push(target);
      targetSelect.append(h("option", { value: target.kb_id }, kb.ok ? kb.value.name : target.kb_id));
    }
  }
  const overview = h("div", {});
  openIssue(issue, overview);
  const profileSelect = h("select", { name: "retest_profile" }, h("option", { value: "" }, "（选择本地推理配置）"));
  const profileResult = await attempt(status, "读取复测配置", () => ctx.client.listProfiles({ signal: ctx.signal }));
  if (profileResult.ok) {
    for (const profile of profileResult.value.items ?? []) {
      profileSelect.append(h("option", { value: profile.profile_id }, `${profile.profile_id} @ ${profile.revision}`));
    }
  }

  const kind = h("select", { name: "content_kind" },
    h("option", { value: "qa" }, "问答对"),
    h("option", { value: "document" }, "文档"),
  );
  const qaAnswer = h("textarea", { name: "supplement_answer", rows: "4" });
  const documentTitle = h("input", { name: "supplement_title", maxlength: "400" });
  const documentText = h("textarea", { name: "supplement_text", rows: "6" });
  const qaFields = h("div", { class: "form", "data-kind-fields": "qa" }, field("补充答案", qaAnswer));
  const documentFields = h("div", { class: "form", "data-kind-fields": "document", hidden: true },
    field("文档标题", documentTitle), field("文档正文", documentText));
  kind.addEventListener("change", () => {
    qaFields.hidden = kind.value !== "qa";
    documentFields.hidden = kind.value !== "document";
  });
  const supplementStatus = createStatusArea();
  const publishButton = button("发布补充版本", () => void publishSupplement());
  const createButton = button("创建补充内容", () => void createSupplement());
  publishButton.disabled = true;
  createButton.disabled = targetOptions.length === 0 || issue.status === "resolved";
  let supplementPending = false;
  const sourceContent: HTMLElement[] = [];
  if (original.text) sourceContent.push(h("details", {}, h("summary", {}, "原回答"), h("div", {}, original.text)));
  if (original.citations?.length) sourceContent.push(h("details", {}, h("summary", {}, `原回答引用（${original.citations.length}）`),
    h("ul", {}, ...original.citations.map((citation) => h("li", {},
      h("blockquote", {}, citation.quote),
      h("span", {}, `${citation.kb_id} · ${citation.version_id} · ${citation.revision_id}`),
    )))));
  sourceSlot.replaceChildren(...sourceContent);

  const retestButton = button("复测原问题", () => void runRetest());
  retestButton.disabled = !linkedVersionId || !profileSelect.value || issue.status === "resolved";
  profileSelect.addEventListener("change", () => {
    retestButton.disabled = !linkedVersionId || !profileSelect.value || issue.status === "resolved";
  });
  const resolutionNote = h("textarea", { name: "resolution_note", rows: "3" });
  resolutionNote.value = issue.resolution_note ?? "";
  const resolveButton = button("记录解决结论", () => void resolve());
  resolveButton.disabled = !retestAnswerId || !linkedVersionId || issue.status === "resolved";

  async function createSupplement(): Promise<void> {
    if (supplementPending) return;
    const kbId = targetSelect.value;
    if (!kbId || !targetOptions.some((target) => target.kb_id === kbId)) {
      supplementStatus.done("原回答没有可授权补充的已解析知识库范围。");
      return;
    }
    supplementPending = true;
    createButton.disabled = true;
    try {
      const created = await attempt(supplementStatus, "创建补充内容", async () => {
        if (kind.value === "qa") {
          if (!qaAnswer.value.trim()) throw new Error("请填写补充答案。");
          return ctx.client.createQA(kbId, { kb_id: kbId, question: issue.question, answer: qaAnswer.value.trim() }, { signal: ctx.signal });
        }
        if (!documentTitle.value.trim() || !documentText.value.trim()) throw new Error("请填写文档标题和正文。");
        return ctx.client.createDocument(kbId, { kb_id: kbId, title: documentTitle.value.trim(), text: documentText.value.trim() }, { signal: ctx.signal });
      });
      if (!created.ok) return;
      const receipt = created.value;
      if (!receipt.version_id || !receipt.document_id) {
        supplementStatus.done("服务端未返回可发布的结果版本；不会伪报已发布。");
        return;
      }
      const revision = kind.value === "qa"
        ? await attempt(supplementStatus, "读取问答修订", () => ctx.client.getQA(receipt.document_id as string, { signal: ctx.signal }))
        : await attempt(supplementStatus, "读取文档修订", () => ctx.client.getDocument(receipt.document_id as string, undefined, { signal: ctx.signal }));
      if (!revision.ok) return;
      createdRevisionId = kind.value === "qa"
        ? (revision.value as { revision_id: string }).revision_id
        : (revision.value as { revision: { revision_id: string } }).revision.revision_id;
      createdVersionId = receipt.version_id;
      publishButton.disabled = false;
      createButton.disabled = true;
      supplementStatus.done(`补充内容已保存为修订 ${createdRevisionId}；版本 ${createdVersionId} 尚未发布。`);
    } finally {
      supplementPending = false;
    }
  }

  async function publishSupplement(): Promise<void> {
    if (supplementPending || !createdVersionId || !createdRevisionId) return;
    const kbId = targetSelect.value;
    supplementPending = true;
    publishButton.disabled = true;
    try {
      const kb = await attempt(supplementStatus, "读取当前版本", () => ctx.client.getKB(kbId, { signal: ctx.signal }));
      if (!kb.ok) return;
      const published = await attempt(supplementStatus, "发布补充版本", () => ctx.client.publishVersion(
        createdVersionId as string,
        { expected_active_version_id: kb.value.active_version_id ?? null },
        { signal: ctx.signal },
      ));
      if (!published.ok) return;
      const listed = await attempt(supplementStatus, "核对已发布版本", () =>
        ctx.client.getVersion(published.value.version_id, { signal: ctx.signal }));
      if (!listed.ok) return;
      if (listed.value.state !== "published") {
        supplementStatus.done("服务端尚未确认版本已发布；不会开放复测。");
        return;
      }
      linkedVersionId = listed.value.version_id;
      linkedRevisionId = createdRevisionId;
      supplementStatus.ok(`补充修订已发布；等待原问题复测。版本 ${linkedVersionId}，修订 ${linkedRevisionId}。`);
      retestButton.disabled = !profileSelect.value;
      resolveButton.disabled = !retestAnswerId;
    } finally {
      supplementPending = false;
      // A failed publish stays retryable: every attempt re-reads the active
      // version, so a 409 (someone else published) is resolved by retrying.
      if (createdVersionId && !linkedVersionId) publishButton.disabled = false;
    }
  }

  async function runRetest(): Promise<void> {
    if (!linkedVersionId || !linkedRevisionId || !profileSelect.value) return;
    retestButton.disabled = true;
    answerSlot.replaceChildren(note("已受理复测，等待回答事件…"));
    const selection: RetrievalSelection = { mode: "explicit", targets: [{ kb_id: targetSelect.value, version_id: linkedVersionId }] };
    const outcome = await attempt(workflowStatus, "提交复测", () => ctx.client.retestIssue(
      issue.issue_id,
      {
        expected_issue_revision: issue.revision,
        selection,
        inference: { policy: "local_only", profile_id: profileSelect.value },
      },
      { idempotencyKey: newKey("retest"), signal: ctx.signal },
    ));
    if (!outcome.ok) { retestButton.disabled = false; return; }
    retestAnswerId = outcome.value.handle?.answer_id ?? outcome.value.answer?.answer_id ?? null;
    if (!retestAnswerId) {
      status.done("服务端没有返回复测回答 ID。", answerSlot);
      retestButton.disabled = false;
      return;
    }
    const fresh = await attempt(workflowStatus, "刷新问题修订", () => ctx.client.getIssue(issue.issue_id, { signal: ctx.signal }));
    if (fresh.ok) {
      issue = fresh.value;
      overview.replaceChildren();
      openIssue(issue, overview);
    }
    const retested = outcome.value.answer && outcome.value.answer.status !== "pending"
      ? outcome.value.answer
      : await streamRetest(ctx, retestAnswerId, answerSlot, workflowStatus);
    if (retested) {
      answerSlot.replaceChildren(
        h("h4", {}, `复测结果：${retested.status ?? "未知"}`),
        retested.text ? h("p", {}, retested.text) : note("复测未返回文本，请检查终态和引用。"),
        facts([["复测回答", idText(retested.answer_id)], ["引用数", String(retested.citations?.length ?? 0)]]),
      );
    }
    resolveButton.disabled = !linkedVersionId || !retestAnswerId;
    retestButton.disabled = false;
  }

  async function resolve(): Promise<void> {
    if (!linkedVersionId || !linkedRevisionId || !retestAnswerId) return;
    resolveButton.disabled = true;
    const outcome = await attempt(workflowStatus, "记录解决结论", () => ctx.client.resolveIssue(issue.issue_id, {
      expected_revision: issue.revision,
      status: "resolved",
      note: resolutionNote.value.trim(),
      linked_version_id: linkedVersionId,
      linked_revision_id: linkedRevisionId,
      retest_answer_id: retestAnswerId,
    }, { signal: ctx.signal }));
    if (!outcome.ok) {
      resolveButton.disabled = false;
      if (isConflict(outcome.error)) {
        const latest = await ctx.client.getIssue(issue.issue_id, { signal: ctx.signal }).catch(() => null);
        if (latest) { issue = latest; overview.replaceChildren(); openIssue(issue, overview); }
      }
      return;
    }
    issue = outcome.value;
    overview.replaceChildren();
    openIssue(issue, overview);
    workflowStatus.ok("解决结论已由服务端记录。");
    refreshList();
    // Re-open the workspace from the server's returned issue so the overview
    // shows 已解决/处理结论 instead of the pre-resolve snapshot.
    for (const control of [createButton, publishButton, retestButton, resolveButton]) control.disabled = true;
    overview.replaceChildren();
    openIssue(issue, overview);
  }

  const actionRows = h("div", { class: "issue-workflow" },
    field("原回答知识库", targetSelect), field("补充类型", kind), qaFields, documentFields,
    toolbar(createButton, publishButton), supplementStatus.element,
    field("复测推理配置", profileSelect), toolbar(retestButton), answerSlot,
    field("解决说明", resolutionNote), toolbar(resolveButton), workflowStatus.element,
  );
  if (catalogFallback) actionRows.prepend(note("原回答没有固定的检索范围（例如选库未解析而拒答）。可选择知识库补充，但服务端会按原提问的显式范围做最终鉴权；不在原请求范围内的库会被拒绝。"));
  else if (allowedTargets.length === 0) actionRows.prepend(note("原回答没有可授权补充的已解析知识库范围。"));
  if (!profileResult.ok || (profileResult.ok && (profileResult.value.items ?? []).length === 0)) {
    actionRows.prepend(note("复测需要服务端可用的本地推理配置；无配置时服务端会返回 PROVIDER_UNAVAILABLE。"));
  }
  // Actions are disabled once the server reports the issue resolved; the
  // status line and refreshed overview are the audit of what happened.
  if (issue.status === "resolved") {
    createButton.disabled = true;
    publishButton.disabled = true;
    retestButton.disabled = true;
    resolveButton.disabled = true;
  }
  return h("article", { class: "editor", "data-issue-workspace": issue.issue_id },
    overview, sourceSlot, historyStatus.element, actionRows, status.element);
}

async function streamRetest(
  ctx: PageContext,
  answerId: string,
  slot: HTMLElement,
  status: StatusArea,
): Promise<Awaited<ReturnType<typeof ctx.client.getAnswer>> | null> {
  let final: Awaited<ReturnType<typeof ctx.client.getAnswer>> | null = null;
  const outcome = await attempt(status, "接收复测事件", () => subscribeAnswer(ctx.client, answerId, {
    signal: ctx.signal,
    reconnect: true,
    onEvent: (event) => {
      if (!("answer_id" in event) || event.answer_id !== answerId) return;
      const answerEvent = event as AnswerEventV2;
      if (answerEvent.event === "answer.delta") {
        const prior = slot.dataset.text ?? "";
        slot.dataset.text = prior + answerEvent.data.text;
        slot.replaceChildren(h("p", {}, slot.dataset.text));
      } else if (answerEvent.event === "answer.refused") {
        slot.replaceChildren(note(`复测拒答：${answerEvent.data.reason}`));
      } else if (answerEvent.event === "answer.failed") {
        slot.replaceChildren(note(`复测失败：${answerEvent.data.reason}`));
      } else if (answerEvent.event === "answer.cancelled") {
        slot.replaceChildren(note("复测已取消。"));
      } else if (answerEvent.event === "answer.completed") {
        final = answerEvent.data.answer;
      }
    },
    onError: (error) => status.fail("复测事件流", describeError(error)),
  }));
  if (!outcome.ok) return null;
  if (final) return final;
  return ctx.client.getAnswer(answerId, { signal: ctx.signal }).catch(() => null);
}

function newKey(prefix: string): string {
  const id = typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, "0")).join("");
  return `${prefix}_${id}`;
}
