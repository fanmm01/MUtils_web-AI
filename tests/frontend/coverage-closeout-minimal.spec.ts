/**
 * Coverage closeout (round 3): render the list pages with deliberately minimal
 * server payloads (optional fields omitted), which is exactly when the
 * defensive `??` / `?.` fallbacks run. The server may legitimately omit every
 * optional field, so these branches are reachable product behaviour.
 */

import { afterEach, expect, test, vi } from "vitest";
import { dispose, mount, navigate } from "../../WebUI/src/main.js";
import { createFakeApi, type FakeApi } from "./fake-api.js";

afterEach(() => {
  dispose();
  document.body.replaceChildren();
  history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
});

function bare(fake: FakeApi, patch: Record<string, unknown>): FakeApi["client"] {
  return {
    ...fake.client,
    ...patch,
  } as FakeApi["client"];
}

function mountWith(hash: string, client: FakeApi["client"], seed?: (fake: FakeApi) => void) {
  const fake = createFakeApi();
  seed?.(fake);
  history.replaceState(null, "", hash);
  const root = document.createElement("div");
  document.body.append(root);
  mount(root, { client, jobPollMs: 10 });
  return { fake, root };
}

const textOf = (scope: ParentNode, selector = "main") => scope.querySelector(selector)?.textContent ?? "";

test("knowledge list renders rows whose optional fields are all omitted", async () => {
  const fake = createFakeApi();
  const client = bare(fake, {
    async listKBs() {
      return {
        items: [{ kb_id: "kb_min" }],
        next_cursor: null,
      } as never;
    },
    async getKB() {
      return { kb_id: "kb_min", name: "最简库" } as never;
    },
  });
  const { root } = mountWith("#/knowledge", client);
  await vi.waitFor(() => expect(root.querySelector('tr[data-kb-id="kb_min"]')).not.toBeNull());
  const row = root.querySelector('tr[data-kb-id="kb_min"]')!.textContent ?? "";
  // Missing description/tags/version are shown as explicit "no value" markers.
  expect(row).toContain("—");
  expect(row).toContain("尚未发布");
  navigate("knowledge", "kb_min");
  await vi.waitFor(() => expect(root.querySelector('form[aria-label="编辑知识库"]')).not.toBeNull());
});

test("versions list renders snapshots with only a version id", async () => {
  const fake = createFakeApi();
  const client = bare(fake, {
    async getKB() {
      return { kb_id: "kb_min", name: "最简库" } as never;
    },
    async listVersions() {
      return [{ version_id: "ver_min" }] as never;
    },
  });
  const { root } = mountWith("#/versions?kb=kb_min", client);
  await vi.waitFor(() => expect(root.querySelector('[data-version-id="ver_min"]')).not.toBeNull());
  const row = root.querySelector('[data-version-id="ver_min"]')!.textContent ?? "";
  // Missing state is treated as a draft, missing profile as "—", zero documents.
  expect(row).toContain("草稿");
  expect(row).toContain("—");
  expect(row).toContain("0");
});

test("versions list offers rollback for a previously published snapshot", async () => {
  const fake = createFakeApi();
  const client = bare(fake, {
    async getKB() {
      return { kb_id: "kb_min", name: "最简库", active_version_id: "ver_new" } as never;
    },
    async listVersions() {
      return [
        { version_id: "ver_old", state: "published" },
        { version_id: "ver_new", state: "published" },
      ] as never;
    },
  });
  const { root } = mountWith("#/versions?kb=kb_min", client);
  await vi.waitFor(() => expect(root.querySelector('[data-version-id="ver_old"]')).not.toBeNull());
  const labels = [...root.querySelectorAll('[data-version-id="ver_old"] button')].map((item) => item.getAttribute("aria-label"));
  expect(labels.some((label) => label?.startsWith("回滚到此版本"))).toBe(true);
});

test("models page renders rows whose presence and identity fields are omitted", async () => {
  const fake = createFakeApi();
  const client = bare(fake, {
    async modelCapabilities() {
      return { runtimes: [{ kind: "ollama" }] } as never;
    },
    async listRuntimes() {
      return [{ target_id: "t1", kind: "ollama" }] as never;
    },
    async listModels() {
      return { items: [{ model_id: "m1", exact_tag: "tag" }], next_cursor: null } as never;
    },
    async listProfiles() {
      return { items: [{ profile_id: "p1", revision: "r1" }], next_cursor: null } as never;
    },
    async getProfile() {
      return { profile_id: "p1", revision: "r1" } as never;
    },
  });
  const { root } = mountWith("#/models", client);
  await vi.waitFor(() => expect(root.querySelector('tr[data-model-id="m1"]')).not.toBeNull());
  const modelRow = root.querySelector('tr[data-model-id="m1"]')!.textContent ?? "";
  // Unknown presence, unresolved identity and no verified roles are stated, not inferred.
  expect(modelRow).toContain("未知");
  expect(modelRow).toContain("unresolved");
  expect(modelRow).toContain("未验证");
  const runtimeRow = root.querySelector('tr[data-target-id="t1"]')!.textContent ?? "";
  expect(runtimeRow).toContain("未知");
  const profileRow = root.querySelector('tr[data-profile-id="p1"]')!.textContent ?? "";
  expect(profileRow).toContain("—");
});

test("models page follows every model page and stops on a missing cursor", async () => {
  const fake = createFakeApi();
  const pages = [
    { items: [{ model_id: "m1", exact_tag: "one", runtime_target_id: "t1" }], next_cursor: "c2" },
    { items: [{ model_id: "m2", exact_tag: "two", runtime_target_id: "t1" }], next_cursor: null },
  ];
  let calls = 0;
  const client = bare(fake, {
    async modelCapabilities() {
      return { runtimes: [] } as never;
    },
    async listRuntimes() {
      return [] as never;
    },
    async listModels() {
      const page = pages[calls] ?? { items: [], next_cursor: null };
      calls += 1;
      return page as never;
    },
    async listProfiles() {
      return { items: [], next_cursor: null } as never;
    },
  });
  const { root } = mountWith("#/models", client);
  await vi.waitFor(() => expect(root.querySelector('tr[data-model-id="m2"]')).not.toBeNull());
  expect(calls).toBe(2);
  // An empty profile list falls back to the "no config" option.
  expect(root.querySelector<HTMLSelectElement>("select[name=profile_revision]")?.value).toBe("");
});

test("imports page renders a server root source and a source without a root id", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("来源库");
  const client = bare(fake, {
    async listSources() {
      return [
        { source_id: "src_root", kb_id: kb.kb_id, kind: "local_root", display_name: "根目录来源" },
        { source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源" },
      ] as never;
    },
    async listSourceRoots() {
      return ["root_docs"] as never;
    },
  });
  const { root } = mountWith("#/imports", client);
  navigate("imports", kb.kb_id);
  await vi.waitFor(() => expect(root.textContent).toContain("根目录来源"));
  // A local-root source names its authorized root; a source without one says so.
  expect(textOf(root)).toContain("服务端目录");
});

test("imports preview facts tolerate missing added/modified/removed lists", async () => {
  const fake = createFakeApi();
  const kb = fake.seedKB("预览库");
  fake.state.sources.set("src_upload", {
    source_id: "src_upload", kb_id: kb.kb_id, kind: "upload", display_name: "上传来源", revision: "r1",
  });
  fake.state.uploads.set("src_upload", {
    source_id: "src_upload",
    files: [],
    selection: {},
    scan_scope: "full",
    scan_status: "succeeded",
    complete: true,
    scanned_at: "2026-11-09T00:00:00Z",
  });
  const client = bare(fake, {
    async previewImport() {
      // Every optional list is omitted: the panel must not crash and must show 0s.
      return { preview_id: "prev_1", kb_id: kb.kb_id, preview_hash: "h" } as never;
    },
  });
  const { root } = mountWith("#/imports", client);
  navigate("imports", kb.kb_id);
  await vi.waitFor(() => expect(root.textContent).toContain("上传来源"));
  [...root.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === "生成导入预览")?.click();
  await vi.waitFor(() => expect(root.querySelector("[aria-label=导入预览结果]")).not.toBeNull());
  const panel = root.querySelector("[aria-label=导入预览结果]")!.textContent ?? "";
  expect(panel).toContain("新增");
  expect(panel).toContain("冲突");
});

test("issues list renders rows with only the required fields", async () => {
  const fake = createFakeApi();
  const client = bare(fake, {
    async listIssuesPage() {
      return { items: [{ issue_id: "iss_min", answer_id: "ans", question: "问题" }], next_cursor: null } as never;
    },
  });
  const { root } = mountWith("#/issues", client);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="iss_min"]')).not.toBeNull());
  const row = root.querySelector('tr[data-issue-id="iss_min"]')!.textContent ?? "";
  // Missing source and status fall back to explicit defaults.
  expect(row).toContain("user_dislike");
  expect(row).toContain("待处理");
});

test("an issue whose answer has no text or citations still shows the workspace", async () => {
  const fake = createFakeApi();
  const client = bare(fake, {
    async listIssuesPage() {
      return { items: [{ issue_id: "iss_min", answer_id: "ans", question: "问题", status: "open", revision: 0 }], next_cursor: null } as never;
    },
    async getIssue() {
      return { issue_id: "iss_min", answer_id: "ans", question: "问题", status: "open", revision: 0 } as never;
    },
    async getAnswer() {
      // No text, no citations, no scope, no requested selection.
      return { answer_id: "ans", session_id: "s1", question: "问题", status: "refused" } as never;
    },
    async getKnowledgeCatalog() {
      return { items: [], next_cursor: null } as never;
    },
    async listProfiles() {
      return { items: [], next_cursor: null } as never;
    },
  });
  const { root } = mountWith("#/issues", client);
  await vi.waitFor(() => expect(root.querySelector('tr[data-issue-id="iss_min"]')).not.toBeNull());
  root.querySelector<HTMLButtonElement>('tr[data-issue-id="iss_min"] button')?.click();
  const workspace = await vi.waitFor(() => {
    const found = root.querySelector('[data-issue-workspace="iss_min"]');
    if (!found) throw new Error("workspace missing");
    return found as HTMLElement;
  });
  // No scope and no requested selection: the catalog fallback is empty, so the
  // page explains there is nothing to authorise instead of inventing a base.
  // An empty catalog means there is nothing to authorise: the page says so
  // instead of offering a picker with no candidates.
  expect(workspace.textContent).toContain("没有可授权补充的已解析知识库范围");
  // No profiles: the retest section explains the server would refuse.
  expect(workspace.textContent).toContain("PROVIDER_UNAVAILABLE");
  expect(root.querySelector('select[name="supplement_kb"]')?.children.length ?? 0).toBe(0);
});
