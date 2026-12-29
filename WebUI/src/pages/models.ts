/**
 * Models page. Detection runs on the backend host, only against runtimes the
 * server allow-lists. This page never probes the browser's machine, never
 * accepts an endpoint, path or key, and never shows a runtime it was not given.
 * Four independent facts (installed/running/downloaded/loaded) plus
 * `verified_roles` and `unknown` are rendered exactly as the server reports
 * them; nothing here infers a missing fact.
 */

import {
  type Client,
  type InstallPreview,
  type InferenceProfile,
  type InferenceSelection,
  type ModelRef,
  type ModelRole,
  type ModelIdentity,
  type ProfileSummary,
  type Presence,
  type RuntimeCapability,
  type RuntimeStatus,
} from "@qa/client";
import { dataTable, facts, formatBytes, formatTime, idText, newId, row, shortDigest } from "../components/data.js";
import { watchJob } from "../components/jobs.js";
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

const STATE_FIELDS: ReadonlyArray<readonly [string, string]> = [
  ["installed", "部署器程序或安装证据存在"],
  ["running", "部署器的协议服务可以访问"],
  ["downloaded", "部署器登记了完整的模型"],
  ["loaded", "模型当前驻留在内存或显存"],
  ["verified_roles", "通过了哪些角色（生成、嵌入、支持校验等）的最小调用验证"],
  ["unknown", "无法确认；未知不等于不存在"],
];

const PRESENCE_LABEL: Record<Presence, string> = {
  present: "是",
  absent: "否",
  unknown: "未知",
};

const ROLE_LABEL: Record<ModelRole, string> = {
  generator: "生成",
  rewriter: "改写",
  support_checker: "支持校验",
  reranker: "重排",
  embedder: "嵌入",
  token_counter: "计数",
};

const POLICY_LABEL: Record<InferenceSelection["policy"] & string, string> = {
  local_only: "local_only（仅本地）",
  configured: "configured（按配置）",
};

const EXTERNAL_RUNTIME_ID = "openai-compatible";

export function renderModelsPage(ctx: PageContext): HTMLElement {
  const capabilityStatus = createStatusArea();
  const capabilityFacts = h("dl", { class: "facts" });

  const stateTable = h(
    "table",
    { class: "table" },
    h("thead", {}, h("tr", {}, h("th", {}, "状态字段"), h("th", {}, "含义"))),
    h(
      "tbody",
      {},
      ...STATE_FIELDS.map(([name, meaning]) => h("tr", {}, h("td", {}, h("code", {}, name)), h("td", {}, meaning))),
    ),
  );
  const runtimeTable = dataTable("运行时", ["目标", "类型", "已安装", "运行中", "版本", "观测时间", "证据"]);
  const modelTable = dataTable("模型", [
    "模型", "运行时", "完整摘要", "已安装", "已下载", "已加载", "身份", "已验证角色",
  ]);
  const profileTable = dataTable("推理配置", ["配置", "修订", "默认策略", "角色"]);
  const runtimeStatus = createStatusArea();
  const modelStatus = createStatusArea();
  const profileStatus = createStatusArea();
  const profileEditorStatus = createStatusArea();
  /** Save/creation confirmations live outside the reload status area. */
  const profileActionStatus = createStatusArea();
  const jobsSlot = h("div", { class: "model-jobs" });
  const runtimeCapabilities = new Map<string, RuntimeCapability>();
  const runtimeTargets = new Map<string, RuntimeStatus>();
  const externalTargets = new Set<string>();
  const isExternal = (model: ModelRef): boolean =>
    externalTargets.has(model.runtime_target_id) ||
    runtimeTargets.get(model.runtime_target_id)?.kind === "openai_compatible";

  const renderRuntimes = (items: RuntimeStatus[]): void => {
    runtimeTargets.clear();
    for (const runtime of items) runtimeTargets.set(runtime.target_id, runtime);
    runtimeTable.setRows(
      items.map((runtime) =>
        row([
          idText(runtime.target_id),
          runtime.kind,
          PRESENCE_LABEL[runtime.installed ?? "unknown"],
          PRESENCE_LABEL[runtime.running ?? "unknown"],
          runtime.version ?? "未知",
          formatTime(runtime.observed_at),
          (runtime.evidence ?? []).map((item) => `${item.kind}: ${item.detail}`).join("；") || "—",
        ], { "data-target-id": runtime.target_id }),
      ),
      "服务端没有发现任何运行时。",
    );
    renderTargets();
  };

  const models = new Map<string, ModelRef>();
  const modelSelect = h("select", { name: "verify_model" });
  const roleBoxes = new Map<ModelRole, HTMLInputElement>();
  const verifyStatus = createStatusArea();
  const verificationSlot = h("div", {});

  const renderModels = (items: ModelRef[]): void => {
    models.clear();
    for (const model of items) models.set(model.model_id, model);
    modelTable.setRows(
      items.map((model) =>
        row([
          h("div", {}, h("strong", {}, model.exact_tag), h("div", { class: "note" }, model.model_id)),
          idText(model.runtime_target_id),
          model.digest ? h("code", { class: "id" }, shortDigest(model.digest))
            : model.deployment_revision ?? "未解析",
          PRESENCE_LABEL[model.installed ?? "unknown"],
          PRESENCE_LABEL[model.downloaded ?? "unknown"],
          PRESENCE_LABEL[model.loaded ?? "unknown"],
          model.identity_status ?? "unresolved",
          model.verified_roles && model.verified_roles.length > 0
            ? model.verified_roles.map((role) => ROLE_LABEL[role]).join("、")
            : "未验证",
        ], { "data-model-id": model.model_id }),
      ),
      "服务端目录中没有模型。先检测运行时。",
    );
    renderRoleChoices();
    modelSelect.replaceChildren(
      ...(items.length === 0
        ? [h("option", { value: "" }, "（无模型）")]
        : items.map((model) => h("option", { value: model.model_id }, model.exact_tag))),
    );
  };

  const renderProfiles = (items: Array<{ profile_id: string; revision: string; policy_default: string; role_names?: ModelRole[] }>): void => {
    profileTable.setRows(
      items.map((profile) =>
        row([
          idText(profile.profile_id),
          idText(profile.revision),
          POLICY_LABEL[profile.policy_default as keyof typeof POLICY_LABEL] ?? profile.policy_default,
          (profile.role_names ?? []).map((role) => ROLE_LABEL[role] ?? role).join("、") || "—",
        ], { "data-profile-id": profile.profile_id }),
      ),
      "服务端还没有推理配置。",
    );
    profiles.clear();
    for (const profile of items) profiles.set(profile.profile_id, profile as ProfileSummary);
    const selected = profileRevision.value;
    profileRevision.replaceChildren(
      ...(items.length === 0
        ? [h("option", { value: "" }, "（无配置）")]
        : items.map((profile) => h("option", { value: profile.profile_id }, `${profile.profile_id} @ ${profile.revision}`))),
    );
    profileRevision.value = profiles.has(selectAfterRefresh ?? selected)
      ? (selectAfterRefresh ?? selected)
      : items[0]?.profile_id ?? "";
    selectAfterRefresh = null;
    void selectProfile();
  };

  const profiles = new Map<string, ProfileSummary>();
  let selectedProfile: InferenceProfile | null = null;
  let profileLoadGeneration = 0;
  let savingProfile = false;
  /** Profile to select after the next list refresh (e.g. the one just created). */
  let selectAfterRefresh: string | null = null;
  const profileRevision = h("select", { name: "profile_revision" });
  const profilePolicy = h(
    "select",
    { name: "policy_default" },
    h("option", { value: "local_only" }, POLICY_LABEL.local_only),
    h("option", { value: "configured" }, POLICY_LABEL.configured),
  );
  const rewriterBox = h("input", { type: "checkbox", name: "rewriter_enabled" });
  const profileEditor = h(
    "fieldset",
    { class: "form" },
    h("legend", {}, "编辑推理配置"),
    field("配置", profileRevision),
    field("默认策略", profilePolicy),
    h("label", {}, rewriterBox, " 启用改写角色"),
    h("p", { class: "note" }, "角色绑定按配置修订保持不可变；编辑会生成新的 revision，旧修订仍可查询。"),
    toolbar(button("保存为新修订", () => void saveProfile())),
    profileEditorStatus.element,
    profileActionStatus.element,
  );

  // Creating the first profile is a real operation the page must offer: an
  // install without one cannot answer, and editing only works on an existing
  // revision. Roles come from models whose minimum-call verification passed.
  const newProfileStatus = createStatusArea();
  const newProfileId = h("input", { name: "new_profile_id", placeholder: "留空由服务端生成，如 local-default" });
  const newProfilePolicy = h(
    "select",
    { name: "new_policy_default" },
    h("option", { value: "local_only" }, POLICY_LABEL.local_only),
    h("option", { value: "configured" }, POLICY_LABEL.configured),
  );
  const newProfileRoles = new Map<ModelRole, HTMLSelectElement>();
  for (const role of Object.keys(ROLE_LABEL) as ModelRole[]) {
    newProfileRoles.set(role, h("select", { name: `new_role_${role}` }, h("option", { value: "" }, "（不使用）")));
  }
  const profileCreator = h(
    "fieldset",
    { class: "form", "aria-label": "新建推理配置" },
    h("legend", {}, "新建推理配置"),
    field("配置 ID（可选）", newProfileId),
    field("默认策略", newProfilePolicy),
    ...[...newProfileRoles].map(([role, select]) => field(ROLE_LABEL[role], select)),
    h("p", { class: "note" }, "本地模型按已验证角色选择。切换到按配置策略后，可为生成、向量嵌入和改写角色选择外接模型。"),
    toolbar(button("新建推理配置", () => void createProfile())),
    newProfileStatus.element,
  );
  const renderRoleChoices = (): void => {
    for (const [role, select] of newProfileRoles) {
      const current = select.value;
      // A role is bindable when the server proved it against the model
      // (verified_roles) or when its adapter is a deterministic local algorithm
      // (locally_adapted_roles). The QA core requires support_checker and
      // token_counter; requiring a runtime probe for them made a usable profile
      // impossible to create here.
      const choices = [...models.values()].filter((model) => {
        if (isExternal(model)) {
          if (newProfilePolicy.value !== "configured") return false;
          if (role === "generator") return true;
          return (model.verified_roles ?? []).includes(role)
            && (role === "rewriter" || (role === "embedder" && Boolean(model.deployment_revision)));
        }
        const adapted = (model.locally_adapted_roles ?? []).includes(role);
        const proven = (model.verified_roles ?? []).includes(role);
        return (adapted || proven) && (model.identity_status ?? "unresolved") === "resolved";
      });
      select.replaceChildren(
        h("option", { value: "" }, "（不使用）"),
        ...choices.map((model) => h("option", { value: model.model_id }, `${model.exact_tag}（${model.model_id}）`)),
      );
      select.value = choices.some((model) => model.model_id === current) ? current : "";
    }
  };
  newProfilePolicy.addEventListener("change", renderRoleChoices);
  const createProfile = async (): Promise<void> => {
    const roles: Partial<Record<ModelRole, ModelIdentity>> = {};
    for (const [role, select] of newProfileRoles) {
      const model = models.get(select.value);
      if (!model) continue;
      if (isExternal(model) && newProfilePolicy.value === "configured") {
        roles[role] = {
          model_id: model.model_id,
          exact_tag: model.exact_tag,
          identity_status: "unresolved",
          runtime_target_id: model.runtime_target_id,
          ...(model.deployment_revision ? { deployment_revision: model.deployment_revision } : {}),
        };
        continue;
      }
      if ((model.identity_status ?? "unresolved") !== "resolved" || !model.digest) {
        newProfileStatus.done(`模型 ${model.exact_tag} 的身份未解析，不能绑定到角色 ${ROLE_LABEL[role]}。`);
        return;
      }
      roles[role] = {
        model_id: model.model_id,
        exact_tag: model.exact_tag,
        digest: model.digest,
        identity_status: "resolved",
        runtime_target_id: model.runtime_target_id,
      };
    }
    if (Object.keys(roles).length === 0) {
      newProfileStatus.done("请至少为一个角色选择一个可用模型（已验证或本地适配）后再新建。");
      return;
    }
    const id = newProfileId.value.trim();
    const outcome = await attempt(newProfileStatus, "新建推理配置", () =>
      ctx.client.createProfile({
        ...(id ? { profile_id: id } : {}),
        roles,
        policy_default: newProfilePolicy.value as InferenceSelection["policy"],
      }, { signal: ctx.signal }),
    );
    if (!outcome.ok) return;
    selectAfterRefresh = outcome.value.profile_id;
    newProfileStatus.ok(`已新建推理配置 ${outcome.value.profile_id} @ ${outcome.value.revision}。`);
    await refreshProfiles();
  };
  const selectProfile = async (): Promise<void> => {
    const id = profileRevision.value;
    const summary = profiles.get(id);
    const token = ++profileLoadGeneration;
    selectedProfile = null;
    if (!summary) return;
    const outcome = await attempt(profileEditorStatus, "读取推理配置", () =>
      ctx.client.getProfile(id, summary.revision, { signal: ctx.signal }),
    );
    if (ctx.signal.aborted || token !== profileLoadGeneration || !outcome.ok) return;
    selectedProfile = outcome.value;
    profilePolicy.value = outcome.value.policy_default ?? "local_only";
    rewriterBox.checked = outcome.value.rewriter_enabled ?? false;
  };
  profileRevision.addEventListener("change", () => void selectProfile());
  const saveProfile = async (): Promise<void> => {
    const previous = selectedProfile;
    if (savingProfile || !previous || previous.profile_id !== profileRevision.value) {
      profileEditorStatus.done("请先加载推理配置修订，再保存。");
      return;
    }
    savingProfile = true;
    try {
      const outcome = await attempt(profileEditorStatus, "保存推理配置", () =>
        ctx.client.putProfile(previous.profile_id, {
          profile_id: previous.profile_id,
          expected_revision: previous.revision,
          policy_default: profilePolicy.value as InferenceSelection["policy"],
          rewriter_enabled: rewriterBox.checked,
          roles: { ...previous.roles } as Partial<Record<ModelRole, ModelIdentity>>,
        }, { signal: ctx.signal }),
      );
      if (!outcome.ok) return;
      selectedProfile = outcome.value;
      profileActionStatus.ok(`已保存新修订 ${outcome.value.revision}。`);
      if (!ctx.signal.aborted) await refreshProfiles();
    } finally { savingProfile = false; }
  };

  const verify = button("验证所选角色", () => void runVerify());
  const runVerify = async (): Promise<void> => {
    const modelId = modelSelect.value;
    const roles = [...roleBoxes].filter(([, box]) => box.checked).map(([role]) => role);
    if (!modelId || roles.length === 0) {
      verifyStatus.done("请选择一个模型并至少勾选一个角色。");
      return;
    }
    const outcome = await attempt(verifyStatus, "提交角色验证", () =>
      ctx.client.verifyModel(modelId, { roles }, { idempotencyKey: newId("verify"), signal: ctx.signal }),
    );
    if (!outcome.ok) return;
    verifyStatus.done(`已提交验证任务 ${outcome.value.job_id}，结果见下方任务。`);
    const card = watchJob(ctx.client, outcome.value.job_id, {
      title: "角色验证",
      signal: ctx.signal,
      pollMs: ctx.jobPollMs,
      onTerminal: () => void refreshModels(),
    });
    verificationSlot.append(card.element);
  };
  for (const role of Object.keys(ROLE_LABEL) as ModelRole[]) {
    const box = h("input", { type: "checkbox", name: `role_${role}`, value: role }) as HTMLInputElement;
    roleBoxes.set(role, box);
  }
  const roleGroup = h(
    "fieldset",
    { class: "role-checklist" },
    h("legend", {}, "角色"),
    ...([...roleBoxes].map(([role, box]) => h("label", {}, box, ` ${ROLE_LABEL[role]}`))),
  );

  const installStatus = createStatusArea();
  const modelRefInput = h("input", { name: "model_ref", placeholder: "如 qwen3:8b", required: true });
  const targetSelect = h("select", { name: "target_id" });
  const previewSlot = h("div", {});
  let preview: InstallPreview | null = null;
  /** Preview responses can arrive out of order; only the latest one may render. */
  let previewGeneration = 0;
  const installForm = h(
    "form",
    { class: "form", "aria-label": "按需安装模型" },
    field("运行时目标", targetSelect),
    field("模型标签", modelRefInput),
    toolbar(h("button", { type: "submit" }, "生成安装预览")),
    note("预览只读取运行时元数据，不下载。确认后才创建安装任务；同一目标与模型已有活动任务时不会重复下载。"),
    previewSlot,
    installStatus.element,
  );
  installForm.addEventListener("submit", (event) => {
    event.preventDefault();
    preview = null;
    previewSlot.replaceChildren();
    const token = ++previewGeneration;
    void attempt(installStatus, "生成安装预览", () =>
      ctx.client.previewInstall({ target_id: targetSelect.value, model_ref: modelRefInput.value.trim() }, { signal: ctx.signal }),
    ).then((outcome) => {
      if (!outcome.ok || ctx.signal.aborted || token !== previewGeneration) return;
      preview = outcome.value;
      previewSlot.replaceChildren(installPreviewView(outcome.value, confirmInstall));
    });
  });
  const confirmInstall = async (installPreview: InstallPreview): Promise<boolean> => {
    const outcome = await attempt(installStatus, "确认安装", () =>
      ctx.client.confirmInstall(
        { preview_id: installPreview.preview_id, preview_hash: installPreview.preview_hash, confirmed: true },
        { idempotencyKey: newId("install"), signal: ctx.signal },
      ),
    );
    if (!outcome.ok) return false;
    installStatus.done(`已创建安装任务 ${outcome.value.job_id}。`);
    jobsSlot.append(watchJob(ctx.client, outcome.value.job_id, {
      title: "模型安装",
      signal: ctx.signal,
      pollMs: ctx.jobPollMs,
      onTerminal: () => void refreshModels(),
    }).element);
    return true;
  };

  const discoverStatus = createStatusArea();
  const discoveryTable = dataTable("检测结果", ["目标", "运行中", "已安装", "版本", "诊断"]);

  const renderTargets = (): void => {
    const choices = [...runtimeTargets.values()]
      .filter((runtime) => runtimeCapabilities.has(runtime.kind)
        && runtimeCapabilities.get(runtime.kind)?.supports_install !== "absent");
    targetSelect.replaceChildren(
      ...(choices.length === 0
        ? [h("option", { value: "" }, "（无可用运行时）")]
        : choices.map((runtime) => {
            const capability = runtimeCapabilities.get(runtime.kind);
            return h("option", { value: runtime.target_id },
              `${runtime.target_id}（安装：${PRESENCE_LABEL[capability?.supports_install ?? "unknown"]}）`);
          })),
    );
    installForm.querySelector("button")?.toggleAttribute("disabled", choices.length === 0);
  };

  const loadCapabilities = async (
    client: Client,
    factsElement: HTMLElement,
    status: StatusArea,
  ): Promise<void> => {
    status.pending("读取服务端模型能力…");
    try {
      const caps = await client.modelCapabilities({ signal: ctx.signal });
      if (ctx.signal.aborted) return;
      const runtimes = caps.runtimes ?? [];
      runtimeCapabilities.clear();
      externalTargets.clear();
      for (const runtime of runtimes) {
        runtimeCapabilities.set(runtime.kind, runtime);
        if (runtime.kind === "openai_compatible") {
          externalTargets.add(runtime.target_id ?? EXTERNAL_RUNTIME_ID);
        }
      }
      renderRoleChoices();
      factsElement.replaceChildren(
        ...([
          ["模式", caps.mode ?? "未知"],
          ["已配置运行时类型", String(runtimes.length)],
          ["安装需显式确认", caps.install_requires_confirmation === true ? "是" : "未知"],
          ["可从本页访问的运行时目标", runtimes.map((runtime) => runtime.kind).join("、") || "无"],
        ] as Array<[string, string]>).flatMap(([term, value]) => [h("dt", {}, term), h("dd", {}, value)]),
      );
      if (runtimeCapabilities.size > 0) renderTargets();
      renderRoleChoices();
      status.done("以上为服务端当前公开的能力；运行时目标只能来自服务端 allow-list。");
    } catch (error) {
      if (ctx.signal.aborted) return;
      factsElement.replaceChildren();
      status.fail("读取服务端模型能力", describeError(error));
    }
  };

  const refreshRuntimes = async (): Promise<void> => {
    const outcome = await attempt(runtimeStatus, "刷新运行时列表", () => ctx.client.listRuntimes({ signal: ctx.signal }));
    if (outcome.ok) renderRuntimes(outcome.value);
    else if (!describeError(outcome.error).notImplemented) {
      runtimeTable.setMessage("未能读取运行时列表；这既不是本页扫描出的结果，也不能据此断定服务端没有配置运行时。", "error");
    }
  };
  const refreshModels = async (): Promise<void> => {
    const items: ModelRef[] = [];
    const seen = new Set<string>();
    let cursor: string | undefined;
    let outcome: Awaited<ReturnType<typeof attempt<Awaited<ReturnType<typeof ctx.client.listModels>>>>> | null = null;
    for (;;) {
      if (ctx.signal.aborted) return;
      const pageCursor = cursor;
      outcome = await attempt(modelStatus, "刷新模型列表", () =>
        ctx.client.listModels(pageCursor ? { cursor: pageCursor } : undefined, { signal: ctx.signal }),
      );
      if (ctx.signal.aborted) return;
      if (!outcome.ok) break;
      items.push(...(outcome.value.items ?? []));
      const next = outcome.value.next_cursor ?? undefined;
      if (!next || seen.has(next)) break;
      seen.add(next);
      cursor = next;
    }
    if (outcome?.ok) renderModels(items);
    else if (outcome && !describeError(outcome.error).notImplemented) {
      modelTable.setMessage("未能读取模型目录；这既不是本页推断出的结果，也不能据此断定服务端没有模型。", "error");
    }
  };
  const refreshProfiles = async (): Promise<void> => {
    const outcome = await attempt(profileStatus, "刷新推理配置", () => ctx.client.listProfiles({ signal: ctx.signal }));
    if (outcome.ok) renderProfiles(outcome.value.items ?? []);
    else if (!describeError(outcome.error).notImplemented) {
      profileTable.setMessage("未能读取推理配置；这可能来自运行时未配置、尚未检测或尚未绑定，请按上方提示逐项排查。", "error");
    }
  };
  const discover = async (): Promise<void> => {
    // The contract takes allow-listed target IDs, and an empty list means
    // "every configured target" (model_ports.authorize_discovery). Only send
    // explicit IDs we actually observed; never conclude from a local empty set
    // that the server has nothing configured.
    const targets = [...runtimeTargets.values()]
      .filter((runtime) => runtimeCapabilities.has(runtime.kind))
      .map((runtime) => runtime.target_id);
    for (const id of externalTargets) {
      if (!targets.includes(id)) targets.push(id);
    }
    const outcome = await attempt(discoverStatus, "检测运行时", () =>
      ctx.client.discoverRuntimes(targets, { signal: ctx.signal }),
    );
    if (!outcome.ok) return;
    const runtimes = outcome.value.runtimes ?? [];
    discoveryTable.setRows(
      runtimes.map((runtime) =>
        row([
          idText(runtime.target_id),
          PRESENCE_LABEL[runtime.running ?? "unknown"],
          PRESENCE_LABEL[runtime.installed ?? "unknown"],
          runtime.version ?? "未知",
          runtime.diagnostic ?? "—",
        ]),
      ),
      // An empty report is a server fact: it reported no target. It does not
      // tell us whether the allow-list is empty or discovery simply observed
      // nothing, so the wording must not claim either cause.
      "服务端本次没有报告任何可检测的运行时目标；请检查服务端 allow-list 配置或运行时是否可达。",
    );
    await refreshRuntimes();
    await refreshModels();
  };

  const discoveryStatus = discoverStatus;
  const runtimes = section(
    "运行时",
    toolbar(
      button("检测运行时", () => void discover()),
      button("刷新运行时列表", () => void refreshRuntimes()),
    ),
    runtimeStatus.element,
    runtimeTable.element,
    discoveryTable.element,
    discoveryStatus.element,
    note("检测在后端主机进行，只针对服务端 allow-list 中的目标；本页不会扫描浏览器所在电脑，也不接受 URL、路径或凭据。"),
  );

  const modelsSection = section(
    "模型与推理配置",
    toolbar(
      button("刷新模型列表", () => void refreshModels()),
      button("刷新推理配置", () => void refreshProfiles()),
    ),
    modelStatus.element,
    modelTable.element,
    profileStatus.element,
    profileTable.element,
    profileEditor,
    profileCreator,
  );

  const verificationSection = section(
    "角色验证",
    field("模型", modelSelect),
    roleGroup,
    toolbar(verify),
    verifyStatus.element,
    verificationSlot,
    note("验证会真实调用所选模型；未通过角色验证的模型不能绑定到推理配置。"),
  );

  const installSection = section("按需安装", installForm);

  void loadCapabilities(ctx.client, capabilityFacts, capabilityStatus).then(() => {
    if (ctx.signal.aborted) return;
    renderTargets();
    void refreshRuntimes();
    void refreshModels();
    void refreshProfiles();
  });

  return h(
    "div",
    { class: "page" },
    pageIntro(
      "模型",
      "检测、配置、按需安装与角色验证都在后端服务所在主机进行。本页只显示服务端返回的状态，不扫描浏览器所在电脑，也不接受 provider URL、路径或凭据。",
    ),
    section("服务端模型能力", capabilityStatus.element, capabilityFacts),
    section("状态字段说明", stateTable, note("已下载不等于已验证；未通过角色验证的模型不能被选为推理配置。")),
    runtimes,
    modelsSection,
    verificationSection,
    installSection,
    section("模型任务", jobsSlot, note("安装与验证任务由服务端 worker 执行；结果未知时需按服务端状态对账。")),
  );
}

function installPreviewView(preview: InstallPreview, confirm: (preview: InstallPreview) => Promise<boolean>): HTMLElement {
  const unknown = preview.unknown_fields ?? [];
  // One confirmation per preview: the button stays disabled once the server has
  // accepted it, and only comes back if the attempt failed.
  const confirmButton = button("确认安装", () => {
    if (confirmButton.disabled) return;
    confirmButton.disabled = true;
    void confirm(preview).then((accepted) => {
      if (!accepted) confirmButton.disabled = false;
    });
  });
  return h(
    "div",
    { class: "install-preview", "aria-label": "安装预览" },
    facts([
      ["模型", preview.model_ref],
      ["运行时目标", preview.target_id],
      ["执行位置", preview.target_location],
      ["已解析身份", preview.identity_status ?? "unresolved"],
      ["大小", preview.size_bytes === null || preview.size_bytes === undefined ? "未知" : formatBytes(preview.size_bytes)],
      ["缺失层数", preview.missing_layers === null || preview.missing_layers === undefined ? "未知" : String(preview.missing_layers)],
      ["许可", preview.license_url ?? "未知"],
      ["预览过期", formatTime(preview.expires_at)],
      ["未知字段", unknown.length > 0 ? unknown.join("、") : "无"],
    ]),
    note("预览不下载任何数据。确认后才会创建安装任务。"),
    toolbar(confirmButton),
  );
}

/** Kept for pages/tests that only need to refresh the capability facts. */
export async function loadCapabilities(
  client: Client,
  factsElement: HTMLElement,
  status: StatusArea,
): Promise<void> {
  status.pending("读取服务端模型能力…");
  try {
    const caps = await client.modelCapabilities();
    const runtimes = caps.runtimes ?? [];
    const rows: Array<readonly [string, string]> = [
      ["模式", caps.mode ?? "未知"],
      ["已配置运行时类型", String(runtimes.length)],
      ["安装需显式确认", caps.install_requires_confirmation === true ? "是" : "未知"],
    ];
    factsElement.replaceChildren(...rows.flatMap(([term, value]) => [h("dt", {}, term), h("dd", {}, value)]));
    status.done("以上为服务端返回的静态能力说明，不代表已检测本机。");
  } catch (error) {
    factsElement.replaceChildren();
    status.fail("读取服务端模型能力", describeError(error));
  }
}

export function loadRuntimes(client: Client, status: StatusArea): Promise<void> {
  return runList(status, "刷新运行时列表", () => client.listRuntimes());
}

export function loadModels(client: Client, status: StatusArea): Promise<void> {
  return runList(status, "刷新模型列表", () => client.listModels());
}

export function loadProfiles(client: Client, status: StatusArea): Promise<void> {
  return runList(status, "刷新推理配置", () => client.listProfiles());
}

async function runList(status: StatusArea, label: string, action: () => Promise<unknown>): Promise<void> {
  const outcome = await attempt(status, label, action);
  if (!outcome.ok) return;
  status.done(`${label}：服务端返回的数据已更新。`);
}

void isConflict;
