/** Feedback inbox and the public-API supplement, publish, retest, resolve flow. */

import { subscribeAnswer } from "@qa/client";
import type { Answer, AnswerEventV2, Issue, IssueStatus, RetrievalSelection } from "@qa/client";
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
  safeHttpUrl,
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
const DIAGNOSIS_LABEL: Record<string, string> = {
  no_evidence: "资料不足",
  conflicting_evidence: "来源冲突",
  needs_clarification: "需要澄清问题",
  unsupported_calculation: "计算超出支持范围",
  insufficient_calculation_evidence: "缺少计算所需资料",
  source_only: "仅返回候选原文",
  unanswered_facets: "关键子问题未覆盖",
};

export function renderIssuesPage(ctx: PageContext): HTMLElement {
  const status = createStatusArea();
  const filter = h("select", { name: "status" });
  for (const [value, label] of STATUS_OPTIONS) filter.append(h("option", { value }, label));
  const sourceFilter = h("select", { name: "source" },
    h("option", { value: "" }, "全部来源"),
    h("option", { value: "user_dislike" }, "用户点踩"),
    h("option", { value: "refused_answer" }, "拒答"),
    h("option", { value: "unanswered_answer" }, "未覆盖"),
    h("option", { value: "manual_report" }, "人工记录"),
  );
  const reasonFilter = h("input", { name: "refusal_reason", list: "refusal-reasons" });
  const reasons = h("datalist", { id: "refusal-reasons" });
  const summary = h("p", { "aria-live": "polite" });
  const table = dataTable("问题列表", ["问题", "来源", "状态", "回答 ID", "创建时间", "操作"]);
  const detail = h("div", { class: "issue-workspace" });
  let cursor: string | null = null;
  let generation = 0;
  let detailGeneration = 0;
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
      if (clearDetail) {
        detailGeneration += 1;
        detail.replaceChildren();
      }
      table.setMessage("正在加载…");
    }
    const query = {
      status: filter.value ? filter.value as IssueStatus : undefined,
      source: sourceFilter.value ? sourceFilter.value as Issue["source"] : undefined,
      refusal_reason: reasonFilter.value.trim() || undefined,
      include_stats: reset || undefined,
      limit: PAGE_SIZE,
      cursor: reset ? undefined : cursor ?? undefined,
    };
    const outcome = await attempt(status, "查询问题", () =>
      ctx.client.listIssuesPage(query, { signal: ctx.signal }),
    );
    if (ctx.signal.aborted || current !== generation) return;
    if (!outcome.ok) {
      // A failed page append keeps what is already on screen and the retry
      // button; only a failed first load replaces the table.
      if (reset) table.setMessage(`加载失败：${describeError(outcome.error).title}`, "error");
      else status.fail("加载更多问题", describeError(outcome.error));
      return;
    }
    const items = outcome.value.items ?? [];
    const stats = outcome.value.stats;
    if (reset && stats) {
      const counts = Object.entries(stats.sources).map(([key, count]) => key + " " + count);
      const causes = Object.entries(stats.refusal_reasons);
      summary.textContent = ["共 " + stats.total + " 条", ...counts,
        ...causes.map(([key, count]) => (DIAGNOSIS_LABEL[key] ?? key) + " " + count)].join(" · ");
      if (!reasonFilter.value) reasons.replaceChildren(
        ...causes.map(([value]) => h("option", { value }, DIAGNOSIS_LABEL[value] ?? value)),
      );
    }
    if (reset) table.setRows(items.map(issueRow), "没有符合条件的问题。");
    else table.appendRows(items.map(issueRow));
    // The server owns the cursor; a full page is not proof of another page.
    cursor = outcome.value.next_cursor;
    more.hidden = cursor === null;
  }

  async function openSelected(issueId: string): Promise<void> {
    const current = ++detailGeneration;
    detail.replaceChildren(note("正在读取问题和原回答…"));
    const outcome = await attempt(status, "读取问题", () => ctx.client.getIssue(issueId, { signal: ctx.signal }));
    // A slower earlier request must not replace the workspace the operator
    // selected last.
    if (ctx.signal.aborted || current !== detailGeneration) return;
    if (!outcome.ok) {
      // The list status keeps its own message; show the detail failure here.
      detail.replaceChildren(note(`读取问题失败：${describeError(outcome.error).title}`));
      return;
    }
    const workspace = await issueWorkspace(ctx, outcome.value, () => void load(true, false));
    if (ctx.signal.aborted || current !== detailGeneration) return;
    detail.replaceChildren(workspace);
    workspace.querySelector<HTMLElement>("h3")?.focus();
  }

  const filterRow = toolbar(
    field("状态", filter), field("反馈类型", sourceFilter),
    field("拒答原因", reasonFilter), reasons, button("查询", () => void load(true)),
  );
  for (const input of [filter, sourceFilter, reasonFilter]) {
    input.addEventListener("change", () => void load(true));
  }
  void load(true);
  return h("div", { class: "page" },
    pageIntro("问题反馈", "审核真实反馈，补充原问题知识库，发布修订并复测后记录处理结论。"),
    section("问题列表", filterRow, summary, status.element, table.element, more),
    section("问题处理", detail),
  );
}

export function openIssue(issue: Issue, slot: HTMLElement): void {
  slot.replaceChildren(
    h("h3", { tabindex: "-1" }, issue.question),
    facts([
      ["问题 ID", idText(issue.issue_id)],
      ["来源", issue.source ?? "user_dislike"],
      ["状态", STATUS_LABEL[issue.status ?? "open"]],
      ["回答 ID", idText(issue.answer_id)],
      ["原反馈 ID", idText(issue.feedback_id ?? null)],
      ["补库验证", issue.supplement_verified ? "补库已验证" : "—"],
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

/** The audit facts alone; used when the original answer cannot be read. */
function overviewFor(issue: Issue): HTMLElement {
  const box = h("div", {});
  openIssue(issue, box);
  return box;
}

/** Walk every page of the KB catalog so a later page's base stays selectable. */
async function allCatalogItems(
  ctx: PageContext,
  status: StatusArea,
  label: string,
): Promise<Array<{ kb_id: string; name: string }>> {
  const items: Array<{ kb_id: string; name: string }> = [];
  const seen = new Set<string>();
  let cursor: string | undefined;
  for (;;) {
    if (ctx.signal.aborted) break;
    const outcome = await attempt(status, label, () =>
      ctx.client.getKnowledgeCatalog({
        signal: ctx.signal,
        ...(cursor ? { query: { cursor } } : {}),
      }));
    if (!outcome.ok || ctx.signal.aborted) break;
    for (const item of outcome.value.items ?? []) items.push({ kb_id: item.kb_id, name: item.name });
    const next = outcome.value.next_cursor ?? undefined;
    if (!next || seen.has(next)) break;
    seen.add(next);
    cursor = next;
  }
  return items;
}

async function issueWorkspace(
  ctx: PageContext,
  initial: Issue,
  refreshList: () => void,
): Promise<HTMLElement> {
  let issue = initial;
  let linkedVersionId: string | null = issue.linked_version_id ?? null;
  let linkedRevisionId: string | null = issue.linked_revision_id ?? null;
  let retestAnswerId: string | null = issue.retest_answer_id ?? null;
  let retested: Answer | null = null;
  let retestPending = false;
  let resolvePending = false;
  let createdVersionId: string | null = null;
  let createdRevisionId: string | null = null;
  /** KB and content kind the current draft was created under; publishing must use them, not a changed selector. */
  let createdKbId: string | null = null;
  let createdKind: "qa" | "document" | null = null;
  const answerSlot = h("div", {});
  // One status for this workspaces's own loads. The page-level status belongs to
  // the issue list; sharing it would move the list's live region into this pane.
  const workspaceStatus = createStatusArea();
  const workflowStatus = createStatusArea();
  workflowStatus.element.dataset.role = "workflow-status";
  const sourceSlot = h("div", {});
  const sourceLoad = await attempt(workspaceStatus, "读取原回答", () => ctx.client.getAnswer(issue.answer_id, { signal: ctx.signal }));
  if (!sourceLoad.ok) {
    return h("article", { class: "editor", "data-issue-workspace": issue.issue_id },
      h("h3", { tabindex: "-1" }, issue.question),
      note("原回答无法读取；问题本身的审计信息仍根据服务端返回显示。"),
      overviewFor(issue),
      workspaceStatus.element);
  }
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
    const catalog = await allCatalogItems(ctx, workspaceStatus, "读取知识库目录");
    for (const item of catalog) {
      targetOptions.push({ kb_id: item.kb_id, version_id: "" });
      targetSelect.append(h("option", { value: item.kb_id }, item.name));
    }
  } else {
    for (const target of allowedTargets) {
      const kb = await attempt(workspaceStatus, "读取原知识库", () => ctx.client.getKB(target.kb_id, { signal: ctx.signal }));
      targetOptions.push(target);
      targetSelect.append(h("option", { value: target.kb_id }, kb.ok ? kb.value.name : target.kb_id));
    }
  }
  const overview = h("div", {});
  openIssue(issue, overview);
  const profileSelect = h("select", { name: "retest_profile" }, h("option", { value: "" }, "（选择本地推理配置）"));
  const profileResult = await attempt(workspaceStatus, "读取复测配置", () => ctx.client.listProfiles({ signal: ctx.signal }));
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
  const reason = issue.reason || original.refusal_reason;
  const originalTargets = original.resolved_scope?.targets ?? [];
  const generator = original.binding?.roles?.find((role) => role.role === "generator");
  sourceContent.push(facts([
    ["诊断原因", reason ? (DIAGNOSIS_LABEL[reason] ?? reason) : (issue.feedback_id ? "用户不认可" : "—")],
    ["原知识库快照", originalTargets.map((target) => `${target.kb_id} · ${target.version_id}`).join("；") || "—"],
    ["原生成模型", generator ? `${generator.identity.exact_tag} · ${generator.identity.runtime_target_id} · ${generator.identity.digest ?? "—"}` : "—"],
  ]));
  if (original.coverage_note) sourceContent.push(note(original.coverage_note));
  if (original.unanswered_facets?.length) {
    sourceContent.push(h("ul", { "aria-label": "未覆盖的子问题" },
      ...original.unanswered_facets.map((facet) => h("li", {}, facet))));
  }
  if (original.text) sourceContent.push(h("details", {}, h("summary", {}, "原回答"), h("div", {}, original.text)));
  if (original.citations?.length) sourceContent.push(h("details", {}, h("summary", {}, `原回答引用（${original.citations.length}）`),
    h("ul", {}, ...original.citations.map((citation) => h("li", {},
      h("blockquote", {}, citation.quote),
      h("span", {}, `${citation.kb_id} · ${citation.version_id} · ${citation.revision_id}`),
    )))));
  sourceSlot.replaceChildren(...sourceContent);

  const retestButton = button("复测原问题", () => void runRetest());
  const resolutionNote = h("textarea", { name: "resolution_note", rows: "3" });
  resolutionNote.value = issue.resolution_note ?? "";
  const resolveButton = button("记录解决结论", () => void resolve(false));
  const verifyButton = button("确认补库已验证", () => void resolve(true));
  profileSelect.addEventListener("change", updateWorkflowButtons);
  if (retestAnswerId) {
    retested = await ctx.client.getAnswer(retestAnswerId, { signal: ctx.signal }).catch(() => null);
    if (retested) showRetest(retested);
  }
  updateWorkflowButtons();

  function hasSupplementEvidence(): boolean {
    return Boolean(retested?.status === "completed"
      && retested.answer_mode !== "source_only" && retested.answer_mode !== "refused"
      && retested.question === issue.question && retested.text?.trim()
      && !retested.incomplete && !retested.unanswered_facets?.length
      && retested.citations?.some((citation) => citation.version_id === linkedVersionId
        && citation.revision_id === linkedRevisionId && citation.quote.trim()));
  }

  function updateWorkflowButtons(): void {
    const locked = retestPending || resolvePending || issue.status === "resolved";
    retestButton.disabled = locked || !linkedVersionId || !profileSelect.value;
    resolveButton.disabled = locked || !linkedVersionId || !retestAnswerId;
    verifyButton.disabled = resolveButton.disabled || !hasSupplementEvidence();
  }

  function showRetest(answer: Answer): void {
    answerSlot.replaceChildren(
      h("h4", {}, `复测结果：${answer.status ?? "未知"}`),
      answer.text ? h("p", {}, answer.text) : note("复测未返回文本，请检查终态和引用。"),
      facts([
        ["复测回答", idText(answer.answer_id)],
        ["引用数", String(answer.citations?.length ?? 0)],
      ]),
    );
    if (answer.citations?.length) {
      answerSlot.append(h("ul", { "aria-label": "复测引用" }, ...answer.citations.map((citation) => {
        const href = safeHttpUrl(ctx.client.getCitationDocumentUrl(answer.answer_id, citation.citation_id));
        return h("li", {},
          h("blockquote", {}, citation.quote),
          href
            ? h("a", {
                href,
                target: "_blank",
                rel: "noopener noreferrer",
              }, "打开复测引用原文")
            : note("引用原文链接不可用"),
          h("p", {}, `${citation.kb_id} · ${citation.version_id} · ${citation.revision_id}`),
        );
      })));
    }
    if (hasSupplementEvidence()) {
      if (issue.status !== "resolved") {
        answerSlot.append(note("复测已引用本次补充修订。核对回答和原文后确认补库已验证。"));
      }
    } else {
      const detail = answer.coverage_note || answer.refusal_reason || answer.error_code;
      if (detail) answerSlot.append(note(DIAGNOSIS_LABEL[detail] ?? detail));
      answerSlot.append(note("验证补库需要完整回答，并引用本次补充修订。"));
    }
  }

  async function createSupplement(): Promise<void> {
    if (supplementPending) return;
    const kbId = targetSelect.value;
    if (!kbId || !targetOptions.some((target) => target.kb_id === kbId)) {
      supplementStatus.done("原回答没有可授权补充的已解析知识库范围。");
      return;
    }
    const contentKind = kind.value === "qa" ? "qa" : "document";
    supplementPending = true;
    createButton.disabled = true;
    try {
      const created = await attempt(supplementStatus, "创建补充内容", async () => {
        if (contentKind === "qa") {
          if (!qaAnswer.value.trim()) throw new Error("请填写补充答案。");
          return ctx.client.createQA(kbId, {
            kb_id: kbId, question: issue.question, answer: qaAnswer.value.trim(), stage: true,
          }, { signal: ctx.signal });
        }
        if (!documentTitle.value.trim() || !documentText.value.trim()) throw new Error("请填写文档标题和正文。");
        return ctx.client.createDocument(kbId, {
          kb_id: kbId, title: documentTitle.value.trim(), text: documentText.value.trim(), stage: true,
        }, { signal: ctx.signal });
      });
      if (!created.ok) {
        // A failed attempt must stay retryable.
        createButton.disabled = false;
        return;
      }
      const receipt = created.value;
      if (!receipt.version_id || !receipt.document_id) {
        supplementStatus.done("服务端未返回可发布的结果版本；不会伪报已发布。");
        createButton.disabled = false;
        return;
      }
      // The revision is read with the kind and id the content was created with;
      // a later change of the form must not redirect this read.
      const revision = contentKind === "qa"
        ? await attempt(supplementStatus, "读取问答修订", () => ctx.client.getQA(receipt.document_id as string, { signal: ctx.signal }))
        : await attempt(supplementStatus, "读取文档修订", () => ctx.client.getDocument(receipt.document_id as string, undefined, { signal: ctx.signal }));
      if (!revision.ok) {
        createButton.disabled = false;
        return;
      }
      createdRevisionId = contentKind === "qa"
        ? (revision.value as { revision_id: string }).revision_id
        : (revision.value as { revision: { revision_id: string } }).revision.revision_id;
      createdVersionId = receipt.version_id;
      createdKbId = kbId;
      createdKind = contentKind;
      publishButton.disabled = false;
      createButton.disabled = true;
      supplementStatus.done(`补充内容已保存为修订 ${createdRevisionId}；版本 ${createdVersionId} 尚未发布。`);
    } finally {
      supplementPending = false;
    }
  }

  async function publishSupplement(): Promise<void> {
    if (supplementPending || !createdVersionId || !createdRevisionId) return;
    // Publish the KB the draft was created under, not whatever the selector
    // shows now: comparing another base's active version would be a false 409.
    const kbId = createdKbId ?? targetSelect.value;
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
      if (listed.value.kb_id !== createdKbId) {
        supplementStatus.done("服务端返回的版本不属于创建补充内容的知识库；不会把复测指向它。");
        return;
      }
      linkedVersionId = listed.value.version_id;
      linkedRevisionId = createdRevisionId;
      supplementStatus.ok(`补充修订已发布；等待原问题复测。版本 ${linkedVersionId}，修订 ${linkedRevisionId}。`);
      updateWorkflowButtons();
    } finally {
      supplementPending = false;
      // A failed publish stays retryable: every attempt re-reads the active
      // version, so a 409 (someone else published) is resolved by retrying.
      if (createdVersionId && !linkedVersionId) publishButton.disabled = false;
    }
  }

  async function runRetest(): Promise<void> {
    if (retestPending || resolvePending || !linkedVersionId || !linkedRevisionId || !profileSelect.value) return;
    retestPending = true;
    retested = null;
    updateWorkflowButtons();
    delete answerSlot.dataset.text;
    answerSlot.replaceChildren(note("已受理复测，等待回答事件…"));
    // Retest the knowledge base the supplement was published to, not whatever
    // the selector shows now.
    const selection: RetrievalSelection = {
      mode: "explicit",
      targets: [{ kb_id: createdKbId ?? targetSelect.value, version_id: linkedVersionId }],
    };
    const outcome = await attempt(workflowStatus, "提交复测", () => ctx.client.retestIssue(
      issue.issue_id,
      {
        expected_issue_revision: issue.revision,
        selection,
        inference: { policy: "local_only", profile_id: profileSelect.value },
      },
      { idempotencyKey: newKey("retest"), signal: ctx.signal },
    ));
    if (!outcome.ok) {
      retestPending = false;
      updateWorkflowButtons();
      return;
    }
    retestAnswerId = outcome.value.handle?.answer_id ?? outcome.value.answer?.answer_id ?? null;
    if (!retestAnswerId) {
      workflowStatus.done("服务端没有返回复测回答 ID。");
      answerSlot.replaceChildren(note("服务端没有返回复测回答 ID。"));
      retestPending = false;
      updateWorkflowButtons();
      return;
    }
    const fresh = await attempt(workflowStatus, "刷新问题修订", () => ctx.client.getIssue(issue.issue_id, { signal: ctx.signal }));
    if (fresh.ok) {
      issue = fresh.value;
      overview.replaceChildren();
      openIssue(issue, overview);
    }
    retested = outcome.value.answer && outcome.value.answer.status !== "pending"
      ? outcome.value.answer
      : await streamRetest(ctx, retestAnswerId, answerSlot, workflowStatus);
    if (retested) showRetest(retested);
    retestPending = false;
    updateWorkflowButtons();
  }

  async function resolve(verifySupplement: boolean): Promise<void> {
    if (retestPending || resolvePending || !linkedVersionId || !linkedRevisionId || !retestAnswerId) return;
    if (verifySupplement && !hasSupplementEvidence()) return;
    resolvePending = true;
    updateWorkflowButtons();
    const outcome = await attempt(workflowStatus, "记录解决结论", () => ctx.client.resolveIssue(issue.issue_id, {
      expected_revision: issue.revision,
      status: "resolved",
      note: resolutionNote.value.trim(),
      linked_version_id: linkedVersionId,
      linked_revision_id: linkedRevisionId,
      retest_answer_id: retestAnswerId,
      ...(verifySupplement ? { verify_supplement: true } : {}),
    }, { signal: ctx.signal }));
    resolvePending = false;
    if (!outcome.ok) {
      if (isConflict(outcome.error)) {
        const latest = await ctx.client.getIssue(issue.issue_id, { signal: ctx.signal }).catch(() => null);
        if (latest) { issue = latest; overview.replaceChildren(); openIssue(issue, overview); }
      }
      updateWorkflowButtons();
      return;
    }
    issue = outcome.value;
    if (retested) showRetest(retested);
    workflowStatus.ok(issue.supplement_verified ? "补库已验证，结论已记录。" : "解决结论已由服务端记录。");
    refreshList();
    // Re-open the workspace from the server's returned issue so the overview
    // shows 已解决/处理结论 instead of the pre-resolve snapshot.
    for (const control of [createButton, publishButton, retestButton, resolveButton, verifyButton]) control.disabled = true;
    overview.replaceChildren();
    openIssue(issue, overview);
  }

  const actionRows = h("div", { class: "issue-workflow" },
    field("原回答知识库", targetSelect), field("补充类型", kind), qaFields, documentFields,
    toolbar(createButton, publishButton), supplementStatus.element,
    field("复测推理配置", profileSelect), toolbar(retestButton), answerSlot,
    field("解决说明", resolutionNote), toolbar(resolveButton, verifyButton), workflowStatus.element,
  );
  // Two different empty-scope cases: the answer pinned no scope and the catalog
  // offered no base (nothing can be linked), versus no scope but a usable
  // catalog (the operator may pick one and the server still enforces the
  // original request scope). The old `else if` could never run because
  // catalogFallback is exactly `allowedTargets.length === 0`.
  if (allowedTargets.length === 0 && targetOptions.length === 0) {
    actionRows.prepend(note("原回答没有可授权补充的已解析知识库范围，知识库目录也没有可选的目标。"));
  } else if (catalogFallback) {
    actionRows.prepend(note("原回答没有固定的检索范围（例如选库未解析而拒答）。可选择知识库补充，但服务端会按原提问的显式范围做最终鉴权；不在原请求范围内的库会被拒绝。"));
  }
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
    overview, sourceSlot, workspaceStatus.element, actionRows);
}

async function streamRetest(
  ctx: PageContext,
  answerId: string,
  slot: HTMLElement,
  status: StatusArea,
): Promise<Awaited<ReturnType<typeof ctx.client.getAnswer>> | null> {
  let final: Awaited<ReturnType<typeof ctx.client.getAnswer>> | null = null;
  let sawError = false;
  status.pending("接收复测事件：请求中…");
  try {
    await subscribeAnswer(ctx.client, answerId, {
      signal: ctx.signal,
      reconnect: true,
      // A stream that keeps ending without a terminal event must give up and let
      // the getAnswer fallback below run; otherwise the retest button stays
      // disabled forever (the operator sees a spinner that never resolves).
      maxRetries: 3,
      onEvent: (event) => {
        if (!("answer_id" in event) || event.answer_id !== answerId) return;
        const answerEvent = event as AnswerEventV2;
        if (answerEvent.event === "answer.delta") {
          sawError = false;
          const prior = slot.dataset.text ?? "";
          slot.dataset.text = prior + answerEvent.data.text;
          slot.replaceChildren(h("p", {}, slot.dataset.text));
        } else if (answerEvent.event === "answer.refused") {
          sawError = false;
          slot.replaceChildren(note(`复测拒答：${answerEvent.data.reason}`));
        } else if (answerEvent.event === "answer.failed") {
          sawError = false;
          slot.replaceChildren(note(`复测失败：${answerEvent.data.reason}`));
        } else if (answerEvent.event === "answer.cancelled") {
          sawError = false;
          slot.replaceChildren(note("复测已取消。"));
        } else if (answerEvent.event === "answer.completed") {
          sawError = false;
          final = answerEvent.data.answer;
        }
      },
      onError: (error) => {
        sawError = true;
        status.fail("复测事件流", describeError(error));
      },
    });
  } catch (error) {
    status.fail("接收复测事件", describeError(error));
    return null;
  }
  if (!sawError) status.clear();
  if (final) return final;
  return ctx.client.getAnswer(answerId, { signal: ctx.signal }).catch(() => null);
}

function newKey(prefix: string): string {
  const id = typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, "0")).join("");
  return `${prefix}_${id}`;
}
