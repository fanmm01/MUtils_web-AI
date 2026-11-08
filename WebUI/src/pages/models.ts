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
import { dataTable, facts, formatTime, idText, row } from "../components/data.js";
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
  const jobsSlot = h("div", { class: "model-jobs" });
  const runtimeCapabilities = new Map<string, RuntimeCapability>();
  const runtimeTargets = new Map<string, RuntimeStatus>();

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
          model.digest ? h("code", { class: "id" }, shortDigest(model.digest)) : "未解析",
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
    profileRevision.value = profiles.has(selected) ? selected : items[0]?.profile_id ?? "";
    void selectProfile();
  };

  const profiles = new Map<string, ProfileSummary>();
  let selectedProfile: InferenceProfile | null = null;
  let profileLoadGeneration = 0;
  let savingProfile = false;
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
    profileStatus.element,
  );
  const selectProfile = async (): Promise<void> => {
    const id = profileRevision.value;
    const summary = profiles.get(id);
    const token = ++profileLoadGeneration;
    selectedProfile = null;
    if (!summary) return;
    const outcome = await attempt(profileStatus, "读取推理配置", () =>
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
      profileStatus.done("请先加载推理配置修订，再保存。");
      return;
    }
    savingProfile = true;
    try {
      const outcome = await attempt(profileStatus, "保存推理配置", () =>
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
      profileStatus.ok(`已保存新修订 ${outcome.value.revision}。`);
      await refreshProfiles();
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
    void attempt(installStatus, "生成安装预览", () =>
      ctx.client.previewInstall({ target_id: targetSelect.value, model_ref: modelRefInput.value.trim() }, { signal: ctx.signal }),
    ).then((outcome) => {
      if (!outcome.ok) return;
      preview = outcome.value;
      previewSlot.replaceChildren(installPreviewView(outcome.value, confirmInstall));
    });
  });
  const confirmInstall = async (installPreview: InstallPreview): Promise<void> => {
    const outcome = await attempt(installStatus, "确认安装", () =>
      ctx.client.confirmInstall(
        { preview_id: installPreview.preview_id, preview_hash: installPreview.preview_hash, confirmed: true },
        { idempotencyKey: newId("install") },
      ),
    );
    if (!outcome.ok) return;
    installStatus.done(`已创建安装任务 ${outcome.value.job_id}。`);
    jobsSlot.append(watchJob(ctx.client, outcome.value.job_id, {
      title: "模型安装",
      signal: ctx.signal,
      pollMs: ctx.jobPollMs,
      onTerminal: () => void refreshModels(),
    }).element);
  };

  const discoverStatus = createStatusArea();
  const discoveryTable = dataTable("检测结果", ["目标", "运行中", "已安装", "版本", "诊断"]);

  const renderTargets = (): void => {
    const choices = [...runtimeTargets.values()].filter((runtime) => runtimeCapabilities.has(runtime.kind));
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
      const caps = await client.modelCapabilities();
      const runtimes = caps.runtimes ?? [];
      runtimeCapabilities.clear();
      for (const runtime of runtimes) runtimeCapabilities.set(runtime.kind, runtime);
      factsElement.replaceChildren(
        ...([
          ["模式", caps.mode ?? "未知"],
          ["已配置运行时类型", String(runtimes.length)],
          ["安装需显式确认", caps.install_requires_confirmation === true ? "是" : "未知"],
          ["可从本页访问的运行时目标", runtimes.map((runtime) => runtime.kind).join("、") || "无"],
        ] as Array<[string, string]>).flatMap(([term, value]) => [h("dt", {}, term), h("dd", {}, value)]),
      );
      if (runtimeCapabilities.size > 0) renderTargets();
      status.done("以上为服务端当前公开的能力；运行时目标只能来自服务端 allow-list。");
    } catch (error) {
      factsElement.replaceChildren();
      status.fail("读取服务端模型能力", describeError(error));
    }
  };

  const refreshRuntimes = async (): Promise<void> => {
    const outcome = await attempt(runtimeStatus, "刷新运行时列表", () => ctx.client.listRuntimes({ signal: ctx.signal }));
    if (outcome.ok) renderRuntimes(outcome.value);
    else if (!describeError(outcome.error).notImplemented) runtimeTable.setMessage("服务端没有提供运行时列表；这不是本页扫描出的结果。", "error");
  };
  const refreshModels = async (): Promise<void> => {
    const outcome = await attempt(modelStatus, "刷新模型列表", () => ctx.client.listModels(undefined, { signal: ctx.signal }));
    if (outcome.ok) renderModels(outcome.value.items ?? []);
    else if (!describeError(outcome.error).notImplemented) modelTable.setMessage("服务端没有提供模型目录；这不是本页推断出的结果。", "error");
  };
  const refreshProfiles = async (): Promise<void> => {
    const outcome = await attempt(profileStatus, "刷新推理配置", () => ctx.client.listProfiles({ signal: ctx.signal }));
    if (outcome.ok) renderProfiles(outcome.value.items ?? []);
    else if (!describeError(outcome.error).notImplemented) {
      profileTable.setMessage("服务端没有提供推理配置。", "error");
    }
  };
  const discover = async (): Promise<void> => {
    const targets = [...runtimeCapabilities.keys()];
    if (targets.length === 0) {
      discoverStatus.done("服务端没有配置可检测的运行时目标。");
      return;
    }
    const outcome = await attempt(discoverStatus, "检测运行时", () =>
      ctx.client.discoverRuntimes(targets, { signal: ctx.signal }),
    );
    if (!outcome.ok) return;
    discoveryTable.setRows(
      (outcome.value.runtimes ?? []).map((runtime) =>
        row([
          idText(runtime.target_id),
          PRESENCE_LABEL[runtime.running ?? "unknown"],
          PRESENCE_LABEL[runtime.installed ?? "unknown"],
          runtime.version ?? "未知",
          runtime.diagnostic ?? "—",
        ]),
      ),
      "没有检测到运行时。",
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

function installPreviewView(preview: InstallPreview, confirm: (preview: InstallPreview) => Promise<void>): HTMLElement {
  const unknown = preview.unknown_fields ?? [];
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
    toolbar(button("确认安装", () => void confirm(preview))),
  );
}

async function loadProfileDetail(
  client: Client,
  profileId: string,
  revision: string,
  policy: HTMLSelectElement,
  rewriter: HTMLInputElement,
  status: StatusArea,
): Promise<void> {
  const outcome = await attempt(status, "读取推理配置", () => client.getProfile(profileId, revision || undefined));
  if (!outcome.ok) return;
  const profile: InferenceProfile = outcome.value;
  policy.value = profile.policy_default ?? "local_only";
  rewriter.checked = profile.rewriter_enabled ?? false;
  status.done(`已读取 ${profile.profile_id} 修订 ${profile.revision}。`);
}

function shortDigest(value: string): string {
  return value.length > 20 ? `${value.slice(0, 14)}…${value.slice(-6)}` : value;
}

function formatBytes(value: number): string {
  if (value < 1024) return `${value} 字节`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function newId(prefix: string): string {
  const bytes = crypto.getRandomValues(new Uint8Array(12));
  return `${prefix}_${Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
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
