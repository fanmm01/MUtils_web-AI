import { createHash } from "node:crypto";
import { spawn, spawnSync } from "node:child_process";
import { createServer as createHttpServer, request as httpRequest } from "node:http";
import { createServer as createHttpsServer } from "node:https";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

const repo = fileURLToPath(new URL("../../../", import.meta.url));
const item7Live = process.env.QA_ITEM7_LIVE === "1";
const live = item7Live || process.env.QA_P4_LIVE === "1";
const targetId = live ? "ollama" : "p4-widget-protocol";
const ports = {
  api: Number(process.env.QA_P4_API_PORT ?? "28765"),
  apiTls: Number(process.env.QA_P4_API_TLS_PORT ?? "28766"),
  siteA: Number(process.env.QA_P4_SITE_A_PORT ?? "28767"),
  siteB: Number(process.env.QA_P4_SITE_B_PORT ?? "28768"),
  ollama: Number(process.env.QA_P4_OLLAMA_PORT ?? "28769"),
  // Plain-HTTP liveness probe for Playwright; the sites themselves stay HTTPS
  // so the browser exercises a real secure origin.
  health: Number(process.env.QA_P4_HEALTH_PORT ?? "28770"),
};
const origins = [ports.siteA, ports.siteB].map((port) => `https://127.0.0.1:${port}`);
const apiOrigin = `https://127.0.0.1:${ports.apiTls}`;
const python = join(repo, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
const widgetBundle = join(repo, "WebWidget", "dist", "qa-widget.iife.js");
const workDir = mkdtempSync(join(tmpdir(), "qa-p4-widget-e2e-"));
const certFile = join(workDir, "localhost.pem");
const keyFile = join(workDir, "localhost-key.pem");
const dataDir = join(workDir, "data");
mkdirSync(dataDir, { recursive: true });

const sourceRoots = ["Contracts/src", "Q&A_Assistant/src", "KBManagement/src", "Infrastructure/src", "ServiceAPI/src"]
  .map((path) => join(repo, path))
  .join(";");
const env = {
  ...process.env,
  QA_MODE: "operational",
  QA_HOST: "127.0.0.1",
  QA_PORT: String(ports.api),
  QA_DATA_DIR: dataDir,
  QA_CHUNK_TARGET_TOKENS: "120",
  QA_CHUNK_OVERLAP_TOKENS: "20",
  QA_ALLOWED_ORIGINS: origins.join(","),
  QA_RUNTIME_TARGETS: JSON.stringify([
    { target_id: targetId, kind: "ollama", display_name: live ? "Local Ollama" : "P4 E2E protocol stand-in" },
  ]),
  QA_RUNTIME_ENDPOINTS: JSON.stringify({ [targetId]: `http://127.0.0.1:${live ? 11434 : ports.ollama}` }),
  ...(live ? {
    QA_VECTOR_DIMENSION: "1024",
    QA_GENERATION_CONTEXT_TOKENS: "4096",
    QA_RETRIEVAL_MODE: "fusion",
  } : {}),
  PYTHONUTF8: "1",
  PYTHONPATH: process.env.PYTHONPATH ? `${sourceRoots};${process.env.PYTHONPATH}` : sourceRoots,
};
const children = [];
const servers = [];
let stopping = false;

function run(command, args, options = {}) {
  const result = spawnSync(command, args, { cwd: repo, env, stdio: "inherit", ...options });
  if (result.status !== 0) throw new Error(`${command} exited with ${result.status ?? result.error}`);
}

function listen(server, port) {
  return new Promise((resolveListen, reject) => {
    server.once("error", reject);
    server.listen(port, "127.0.0.1", () => {
      server.removeListener("error", reject);
      servers.push(server);
      resolveListen();
    });
  });
}

async function apiJson(path, method = "GET", body, headers = {}) {
  const response = await fetch(`http://127.0.0.1:${ports.api}${path}`, {
    method,
    headers: body === undefined ? headers : { "content-type": "application/json", ...headers },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const payload = response.status === 204 ? null : await response.json();
  if (!response.ok) throw new Error(`${method} ${path}: ${response.status} ${JSON.stringify(payload)}`);
  return payload;
}

async function waitForApi() {
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    try {
      if ((await fetch(`http://127.0.0.1:${ports.api}/healthz`)).ok) return;
    } catch {}
    await new Promise((resolveWait) => setTimeout(resolveWait, 150));
  }
  throw new Error("qa-api did not become ready within 30 seconds");
}

async function createImportedPublishedKb(name, title, relativePath, text) {
  const kb = await apiJson("/v1/kbs", "POST", { name, description: "Isolated P4 widget browser fixture" });
  const source = await apiJson(`/v1/kbs/${encodeURIComponent(kb.kb_id)}/sources`, "POST", {
    source_id: `src_p4_${kb.kb_id}`,
    kb_id: kb.kb_id,
    kind: "upload",
    display_name: "P4 fixture upload",
    revision: "r1",
  });
  const bytes = Buffer.from(text, "utf8");
  const digest = createHash("sha256").update(bytes).digest("hex");
  const manifest = {
    source_id: source.source_id,
    files: [{ relative_path: relativePath, digest, size: bytes.length }],
  };
  const batch = await apiJson("/v1/uploads", "POST", manifest);
  const uploaded = await fetch(
    `http://127.0.0.1:${ports.api}/v1/uploads/${encodeURIComponent(batch.batch_id)}/files`
    + `?relative_path=${encodeURIComponent(relativePath)}`,
    { method: "PUT", body: bytes, headers: { "content-type": "application/octet-stream" } },
  );
  if (!uploaded.ok) throw new Error(`upload PUT failed: ${uploaded.status}`);
  await apiJson(`/v1/uploads/${encodeURIComponent(batch.batch_id)}/complete`, "POST");
  const preview = await apiJson(`/v1/kbs/${encodeURIComponent(kb.kb_id)}/imports/preview`, "POST", {
    kb_id: kb.kb_id,
    source_id: source.source_id,
  });
  const receipt = await apiJson(`/v1/kbs/${encodeURIComponent(kb.kb_id)}/imports`, "POST", {
    kb_id: kb.kb_id,
    source_id: source.source_id,
    expected_preview_hash: preview.preview_hash,
  }, { "Idempotency-Key": `p4-fixture-${kb.kb_id}` });
  if (receipt.job_id) {
    const deadline = Date.now() + 60_000;
    for (;;) {
      const job = await apiJson(`/v1/jobs/${encodeURIComponent(receipt.job_id)}`);
      if (job.state === "succeeded") break;
      if (job.state === "failed") throw new Error("fixture import job failed");
      if (Date.now() > deadline) throw new Error("fixture import job timed out");
      await new Promise((resolveWait) => setTimeout(resolveWait, 200));
    }
  }
  const current = await apiJson(`/v1/kbs/${encodeURIComponent(kb.kb_id)}`);
  if (!current.active_version_id) {
    const versions = await apiJson(`/v1/kbs/${encodeURIComponent(kb.kb_id)}/versions`);
    const versionId = versions.at(-1)?.version_id;
    if (!versionId) throw new Error(`no ready version created for ${name}`);
    await apiJson(`/v1/versions/${encodeURIComponent(versionId)}/publish`, "POST", {
      expected_active_version_id: null,
    });
  }
  return kb.kb_id;
}

async function createPublishedKb(name, title, text) {
  const kb = await apiJson("/v1/kbs", "POST", { name, description: "Isolated P4 widget browser fixture" });
  await apiJson(`/v1/kbs/${encodeURIComponent(kb.kb_id)}/documents`, "POST", {
    kb_id: kb.kb_id,
    title,
    text,
  });
  // An ordinary edit may already have published the rebuilt snapshot (§3.2.1);
  // publishing again with the old expected value would be a spurious 409.
  const current = await apiJson(`/v1/kbs/${encodeURIComponent(kb.kb_id)}`);
  if (current.active_version_id) return kb.kb_id;
  const versions = await apiJson(`/v1/kbs/${encodeURIComponent(kb.kb_id)}/versions`);
  const versionId = versions.at(-1)?.version_id;
  if (!versionId) throw new Error(`no ready version created for ${name}`);
  await apiJson(`/v1/versions/${encodeURIComponent(versionId)}/publish`, "POST", {
    expected_active_version_id: null,
  });
  return kb.kb_id;
}

/**
 * The issues list has a frozen bare-list body and carries its cursor in the
 * response header. A cross-origin browser can only read that header when the
 * server exposes it, so the fixture seeds more rows than one API page.
 */
function seedIssues() {
  const script = [
    "import sqlite3, sys",
    "db = sys.argv[1]",
    "connection = sqlite3.connect(db)",
    "with connection:",
    "    for index in range(51):",
    "        issue_id = f'issue_seed_{index:03d}'",
    "        connection.execute(",
    "            'INSERT OR REPLACE INTO issues (issue_id, answer_id, question, status, revision, created_at) '",
    "            \"VALUES (?, ?, ?, 'open', 0, '2026-11-09T00:00:00Z')\",",
    "            (issue_id, f'answer_seed_{index:03d}', f'跨源分页问题 {index}'),",
    "        )",
    "connection.close()",
  ].join("\n");
  const result = spawnSync(python, ["-c", script, join(dataDir, "qa.sqlite3")], {
    cwd: repo,
    env,
    stdio: "inherit",
  });
  if (result.status !== 0) throw new Error("could not seed the issue pagination fixture");
}

function readRequest(request) {
  return new Promise((resolveBody, reject) => {
    const chunks = [];
    request.on("data", (chunk) => chunks.push(chunk));
    request.on("end", () => resolveBody(Buffer.concat(chunks).toString("utf8")));
    request.on("error", reject);
  });
}

/**
 * OpenSSL is not on the Windows system PATH by default: Git for Windows keeps it
 * under mingw64\bin (Git Bash adds that directory, PowerShell and Explorer do
 * not). Resolve the binary explicitly and surface spawn errors instead of a
 * misleading "OpenSSL is required".
 */
function resolveOpenssl() {
  if (process.env.QA_OPENSSL) return process.env.QA_OPENSSL;
  const probe = spawnSync("openssl", ["version"], { stdio: "ignore" });
  if (probe.status === 0) return "openssl";
  const roots = [
    process.env.ProgramFiles,
    process.env["ProgramFiles(x86)"],
    "C:\\Program Files",
    "D:\\Program Files",
  ].filter(Boolean);
  const candidates = roots.flatMap((root) => [
    join(root, "Git", "mingw64", "bin", "openssl.exe"),
    join(root, "Git", "usr", "bin", "openssl.exe"),
  ]);
  return candidates.find((candidate) => existsSync(candidate)) ?? null;
}

async function start() {
  if (!existsSync(python)) throw new Error(`Missing ${python}; run uv sync --all-packages first`);
  if (!existsSync(widgetBundle)) throw new Error("Build @qa/widget before starting this isolated E2E harness");

  const openssl = resolveOpenssl();
  if (!openssl) {
    throw new Error(
      "Could not find OpenSSL. Set QA_OPENSSL to the openssl executable " +
      "(Git for Windows ships it at <Git>\\mingw64\\bin\\openssl.exe).",
    );
  }
  const certResult = spawnSync(openssl, [
    "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", keyFile,
    "-out", certFile, "-days", "1", "-subj", "/CN=127.0.0.1",
    "-addext", "subjectAltName=IP:127.0.0.1",
  ], { cwd: workDir, stdio: "pipe", encoding: "utf8" });
  if (certResult.status !== 0) {
    const reason = certResult.error?.code
      ?? (certResult.stderr ?? "").trim().split("\n").slice(-1)[0]
      ?? `exit ${certResult.status}`;
    throw new Error(`Could not create the throwaway HTTPS certificate with ${openssl}: ${reason}`);
  }

  const digest = `sha256:${"a".repeat(64)}`;
  const standIn = createHttpServer(async (request, response) => {
    const pathname = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
    if (request.method === "GET" && pathname === "/api/version") {
      response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ version: "0.0-p4-protocol-test" }));
      return;
    }
    if (request.method === "GET" && pathname === "/api/tags") {
      response.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ models: [{ name: "fixture", digest, size: 1 }] }));
      return;
    }
    if (request.method === "POST" && pathname === "/api/generate") {
      const body = JSON.parse(await readRequest(request));
      if (body.prompt === "Reply with OK.") {
        response.writeHead(200, { "content-type": "application/x-ndjson" });
        response.end(`${JSON.stringify({ response: "OK", done: false })}\n${JSON.stringify({ response: "", done: true })}\n`);
        return;
      }
      const prompt = String(body.prompt);
      if (body.format?.properties?.selected) {
        const marker = "DATA_JSON:";
        const data = JSON.parse(prompt.slice(prompt.lastIndexOf(marker) + marker.length));
        const selected = (data.candidates ?? []).map((candidate) => candidate.ref);
        response.writeHead(200, { "content-type": "application/x-ndjson" });
        response.end(`${JSON.stringify({ response: JSON.stringify({ selected }), done: false })}\n${JSON.stringify({ response: "", done: true })}\n`);
        return;
      }
      if (body.format?.properties?.points) {
        const marker = "DATA_JSON:";
        const data = JSON.parse(prompt.slice(prompt.lastIndexOf(marker) + marker.length));
        const manifest = data.evidence?.find((item) => item.text.includes("verifying the release manifest"));
        const evidence = manifest ?? data.evidence?.[0];
        const result = { points: evidence ? [{ text: evidence.text, citation_ids: [String(evidence.ref)] }] : [] };
        response.writeHead(200, { "content-type": "application/x-ndjson" });
        response.write(`${JSON.stringify({ response: JSON.stringify(result), done: false })}\n`);
        if (manifest) await new Promise((resolveWait) => setTimeout(resolveWait, 1500));
        response.end(`${JSON.stringify({ response: "", done: true })}\n`);
        return;
      }
      const marker = "PINNED_CONTEXT_JSON:";
      const offset = prompt.lastIndexOf(marker);
      if (offset < 0) {
        response.writeHead(400, { "content-type": "application/json" }).end(JSON.stringify({ error: "expected grounded prompt" }));
        return;
      }
      const context = JSON.parse(String(body.prompt).slice(offset + marker.length).trim());
      const evidence = context.evidence?.[0];
      if (!evidence?.chunk_id || !evidence?.text) {
        response.writeHead(422, { "content-type": "application/json" }).end(JSON.stringify({ error: "no protocol evidence" }));
        return;
      }
      const sentence = JSON.stringify({ text: evidence.text, citation_ids: [evidence.chunk_id] });
      response.writeHead(200, { "content-type": "application/x-ndjson" });
      response.end(`${JSON.stringify({ response: `${sentence}\n`, done: false })}\n${JSON.stringify({ response: "", done: true })}\n`);
      return;
    }
    response.writeHead(404, { "content-type": "application/json" }).end(JSON.stringify({ error: "unknown Ollama protocol path" }));
  });
  if (!live) await listen(standIn, ports.ollama);

  run(python, ["-m", "qa_service.migrate"]);
  const api = spawn(python, ["-m", "qa_service"], { cwd: repo, env, stdio: "inherit" });
  children.push(api);
  const worker = spawn(python, ["-m", "qa_service.worker"], { cwd: repo, env, stdio: "inherit" });
  children.push(worker);
  for (const child of children) {
    child.once("exit", (code) => {
      if (!stopping) {
        console.error(`p4-widget-serve: backend child exited (${code})`);
        void stop(code ?? 1);
      }
    });
  }
  await waitForApi();

  await apiJson("/v1/models/discovery", "POST", { target_ids: [targetId] });
  const catalog = (await apiJson("/v1/models")).items;
  const identity = (tag) => {
    const item = catalog.find((entry) => entry.exact_tag === tag && entry.runtime_target_id === targetId);
    if (!item) throw new Error(`Missing ${tag} on ${targetId}`);
    const { model_id, exact_tag, digest, identity_status, runtime_target_id } = item;
    return { model_id, exact_tag, digest, identity_status, runtime_target_id };
  };
  const generator = identity(live ? "qwen3:8b" : "fixture");
  const roleNames = ["generator", "support_checker", "token_counter", live ? "rewriter" : "reranker"];
  const profile = await apiJson("/v1/inference-profiles", "POST", {
    roles: {
      ...Object.fromEntries(roleNames.map((role) => [role, generator])),
      ...(live ? { embedder: identity("bge-m3:latest") } : {}),
    },
    policy_default: "local_only",
    rewriter_enabled: live,
  });
  if (!profile.profile_id) throw new Error("browser test profile was not created");

  if (item7Live) {
    const holdout = JSON.parse(readFileSync(join(repo, "docs/course/evidence/item5_holdout.json"), "utf8"));
    await createImportedPublishedKb("远苔步道验收", "远苔步道公告", "trail.md", holdout.corpus["trail.md"]);
  } else if (live) {
    const fileName = "01_乐理基础.md";
    await createImportedPublishedKb(
      "课程乐理验收", "乐理基础", fileName,
      readFileSync(join(repo, "初始语料库", "music", fileName), "utf8"),
    );
  } else {
    await seedProtocolFixtures();
  }

  const tls = {
    cert: readFileSync(certFile),
    key: readFileSync(keyFile),
  };
  await serveHosts(tls);
}

async function seedProtocolFixtures() {
  await createImportedPublishedKb(
    "Northstar deployment",
    "Northstar deployment runbook",
    "runbooks/northstar-deployment.md",
    [
      "# Northstar deployment",
      "",
      "This long runbook records the deployment procedure in several sections.",
      "",
      "## Preparation",
      "",
      "Confirm the release ticket and the maintenance window before touching production.",
      "",
      "## Verification",
      "",
      "Northstar deployment begins by verifying the release manifest before starting rollout.",
      "",
      "## Rollback",
      "",
      "If verification fails, stop and preserve the diagnostic bundle for review.",
    ].join("\n"),
  );
  await createPublishedKb(
    "Fieldnotes recovery",
    "Fieldnotes recovery runbook",
    "Fieldnotes recovery begins by preserving the incident log before restarting a worker.",
  );

  seedIssues();
}

async function serveHosts(tls) {
  const proxy = createHttpsServer(tls, (request, response) => {
    const upstream = httpRequest({
      hostname: "127.0.0.1",
      port: ports.api,
      method: request.method,
      path: request.url,
      headers: { ...request.headers, host: `127.0.0.1:${ports.api}` },
    }, (upstreamResponse) => {
      response.writeHead(upstreamResponse.statusCode ?? 502, upstreamResponse.headers);
      upstreamResponse.pipe(response);
    });
    upstream.on("error", () => {
      if (!response.headersSent) response.writeHead(502);
      response.end();
    });
    request.pipe(upstream);
  });
  await listen(proxy, ports.apiTls);

  for (const [port, siteName] of [[ports.siteA, "widget-site-a"], [ports.siteB, "widget-site-b"]]) {
    const root = join(repo, "examples", siteName);
    const site = createHttpsServer(tls, (request, response) => {
      const pathname = decodeURIComponent(new URL(request.url ?? "/", "https://127.0.0.1").pathname);
      let file;
      if (pathname === "/") file = join(root, "index.html");
      else if (pathname === "/auto.html" && siteName === "widget-site-a") file = join(root, "auto.html");
      else if (pathname === "/qa-widget.iife.js") file = widgetBundle;
      else if (["/site.css", "/site.js"].includes(pathname)) file = join(root, pathname.slice(1));
      else {
        response.writeHead(404).end("not found");
        return;
      }
      const absolute = resolve(file);
      if (absolute !== resolve(root) && !absolute.startsWith(`${resolve(root)}${sep}`) && absolute !== resolve(widgetBundle)) {
        response.writeHead(404).end("not found");
        return;
      }
      let content = readFileSync(file);
      if (file.endsWith(".html")) {
        content = Buffer.from(content.toString("utf8").replaceAll("__QA_API_BASE__", apiOrigin));
      }
      const contentType = file.endsWith(".html") ? "text/html; charset=utf-8"
        : file.endsWith(".css") ? "text/css; charset=utf-8"
          : "text/javascript; charset=utf-8";
      response.writeHead(200, {
        "content-type": contentType,
        "content-security-policy": `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' ${apiOrigin}; img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`,
        "referrer-policy": "no-referrer",
        "x-content-type-options": "nosniff",
        "permissions-policy": "camera=(), microphone=(), geolocation=()",
      });
      response.end(content);
    });
    await listen(site, port);
  }

  console.log(`P4 widget ${live ? "live" : "protocol"} E2E ready: ${origins.join(" and ")}; API ${apiOrigin}`);
  await listen(createHttpServer((_request, response) => {
    response.writeHead(200, { "content-type": "text/plain" }).end("ok");
  }), ports.health);
}

async function stop(exitCode = 0) {
  if (stopping) return;
  stopping = true;
  for (const child of children) {
    if (child.exitCode !== null || child.pid === undefined) continue;
    if (process.platform === "win32") {
      spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore" });
    } else {
      child.kill("SIGTERM");
    }
  }
  await Promise.all(servers.map((server) => new Promise((resolveClose) => server.close(() => resolveClose()))));
  rmSync(workDir, { recursive: true, force: true });
  process.exit(exitCode);
}

process.on("SIGINT", () => void stop(0));
process.on("SIGTERM", () => void stop(0));
process.on("SIGHUP", () => void stop(0));
process.on("exit", () => rmSync(workDir, { recursive: true, force: true }));

start().catch((error) => {
  console.error(error);
  void stop(1);
});
