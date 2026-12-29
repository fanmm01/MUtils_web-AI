"""Single-step launcher for the Q&A workspace.

This replaces the multi-step development loop (migrate -> qa-api -> qa-worker ->
vite) with one supervised foreground command, and groups the documented
verification commands into named suites:

    python scripts/run.py setup          # uv sync + npm ci
    python scripts/run.py up             # migrate (if needed) + api + worker + web
    python scripts/run.py test gate      # ruff/contracts/preflight + pytest + TS gates

Design rules, matching the project's own honesty rules:

* It never edits settings or service code; it only *sets environment variables*
  for the child processes it starts, and prints every value it chose.
* Migration stays explicit: ``up`` announces it before running it, and it is
  skipped in scaffold mode or with ``--no-migrate``.
* It stops only the processes it started. Existing listeners are reported with
  their PID, never killed.
* A child is stopped as a process tree, because ``.venv/Scripts/python.exe`` is
  a launcher that can leave the real interpreter (and its socket) running.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
IS_WINDOWS = os.name == "nt"
VENV_PY = ROOT / ".venv" / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")
VENV_BIN = ROOT / ".venv" / ("Scripts" if IS_WINDOWS else "bin")

#: Source roots the backend needs when the local venv lacks editable installs
#: (the same list tests/frontend/e2e/serve-api.mjs uses).
SOURCE_ROOTS = (
    "Contracts/src",
    "Q&A_Assistant/src",
    "KBManagement/src",
    "Infrastructure/src",
    "ServiceAPI/src",
)

#: The corpus-derived chunk profile recorded in the P4 verification report
#: (19,467 chunks over the supplied corpus). Service settings have no implicit
#: default by design; the launcher supplies this pair explicitly and prints it.
DEFAULT_CHUNK_TARGET_TOKENS = 120
DEFAULT_CHUNK_OVERLAP_TOKENS = 20

PERSONAL_PRESETS = {
    "personal-all": (DEFAULT_CHUNK_TARGET_TOKENS, DEFAULT_CHUNK_OVERLAP_TOKENS),
    "personal-notes": (96, 16),
    "tech-docs": (180, 30),
    "legal-docs": (240, 40),
}
DEEPSEEK_PROVIDER = {
    "target_id": "deepseek",
    "display_name": "DeepSeek",
    "endpoint": "https://api.deepseek.com",
    "api_prefix": "",
    "api_key_env": "DEEPSEEK_API_KEY",
    "response_format": "json_object",
    "thinking": False,
}

OLLAMA_DEFAULT_URL = "http://127.0.0.1:11434"

#: Set by a console signal (Ctrl+C / Ctrl+Break / SIGTERM). The watch loop
#: polls it so shutdown runs the normal cleanup path instead of killing this
#: process outright — an abrupt exit would orphan every child, and on Windows
#: those children hold the listening sockets.
STOP = threading.Event()


def install_stop_handlers() -> None:
    """Turn console signals into a cooperative stop.

    On Windows ``CTRL_BREAK_EVENT`` terminates the process by default, so the
    ``finally`` blocks that stop children would never run. Registering a
    handler keeps shutdown in-process. ``SIGBREAK`` does not exist elsewhere.
    """
    for name in ("SIGBREAK", "SIGTERM", "SIGINT"):
        code = getattr(signal, name, None)
        if code is None:
            continue
        try:
            signal.signal(code, lambda *_: STOP.set())
        except (ValueError, OSError):
            # Not in the main thread (e.g. imported by a test): nothing to install.
            return


# --------------------------------------------------------------------------- #
# Console helpers
# --------------------------------------------------------------------------- #


def _reconfigure_streams() -> None:
    """Never crash on a glyph the console code page cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


def say(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"warning: {message}", flush=True)


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Environment resolution
# --------------------------------------------------------------------------- #


def read_dotenv(path: Path) -> dict[str, str]:
    """Parse a minimal ``KEY=VALUE`` file; real environment variables win."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def base_environ() -> dict[str, str]:
    """Process environment with ``.env`` filling only the keys it does not own."""
    env = dict(os.environ)
    dotenv = read_dotenv(ROOT / ".env")
    added = 0
    for key, value in dotenv.items():
        if key not in env:
            env[key] = value
            added += 1
    if dotenv:
        say(f"[env] loaded .env ({added} key(s) applied, {len(dotenv) - added} overridden)")
    return env


def _positive_int(raw: object, label: str) -> int:
    try:
        value = int(str(raw))
    except (TypeError, ValueError) as error:
        raise SystemExit(f"{label} must be an integer, got {raw!r}") from error
    if value <= 0:
        raise SystemExit(f"{label} must be positive, got {value}")
    return value


def _free_port(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def port_owner(port: int) -> str | None:
    """Best-effort PID/name of the process listening on ``port`` (read-only)."""
    if IS_WINDOWS:
        try:
            listing = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
            ).stdout
        except OSError:
            return None
        for line in listing.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3] == "LISTENING":
                pid = parts[4]
                try:
                    rows = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                        capture_output=True,
                        text=True,
                        errors="replace",
                        check=False,
                    ).stdout.strip()
                except OSError:
                    rows = ""
                name = rows.split(",")[0].strip('"') if rows else ""
                return f"pid {pid}{(' (' + name + ')') if name else ''}"
        return None
    try:
        listing = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        ).stdout
    except OSError:
        return None
    lines = [line for line in listing.splitlines() if line.strip()][1:]
    return lines[0].split(None, 1)[1] if lines else None


def _port_conflict(label: str, port: int) -> int:
    owner = port_owner(port)
    fail(f"{label} port {port} is already in use{(' by ' + owner) if owner else ''}")
    say("       stop that process yourself, or pass another --api-port/--web-port.")
    say("       `run.py status` shows the owner; this launcher never kills foreign processes.")
    return 1


def http_get(url: str, timeout: float = 2.0) -> tuple[int, object]:
    """Return (status, parsed JSON or None); 503 bodies are parsed like 200s."""
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            try:
                return response.status, json.loads(response.read().decode("utf-8"))
            except ValueError:
                return response.status, None
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode("utf-8"))
        except (ValueError, OSError):
            return error.code, None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 0, None


def probe_ollama(url: str) -> str | None:
    status, body = http_get(f"{url.rstrip('/')}/api/version", timeout=1.5)
    if status == 200 and isinstance(body, dict):
        version = body.get("version")
        return str(version) if version else "unknown"
    return None


def service_env(args: argparse.Namespace) -> dict[str, str]:
    """Environment for qa-api / qa-worker / qa-migrate only.

    Precedence: CLI flag > process environment > .env > launcher default.
    Every resolved value is printed so nothing is implicit.
    """
    env = base_environ()
    requested_mode = env.get("QA_MODE") or "operational"
    mode = "scaffold" if getattr(args, "scaffold", False) else requested_mode
    if mode not in {"scaffold", "operational"}:
        raise SystemExit(f"QA_MODE must be scaffold or operational, got {mode!r}")

    raw_dir = getattr(args, "data_dir", None) or env.get("QA_DATA_DIR") or "var"
    data_dir = Path(str(raw_dir))
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    raw_port = getattr(args, "api_port", None) or env.get("QA_PORT") or "8000"
    api_port = _positive_int(raw_port, "QA_PORT")

    env["QA_MODE"] = mode
    env["QA_DATA_DIR"] = str(data_dir)
    env["QA_HOST"] = "127.0.0.1"
    env["QA_PORT"] = str(api_port)
    # Internal trace variables are launch-scoped: inherited/.env values must
    # never opt an ordinary launch into saving model inputs and outputs.
    env["QA_DEBUG_TRACE"] = "local" if getattr(args, "debug", False) else "off"
    env["QA_TRACE_LAUNCH_ID"] = uuid4().hex
    env["PYTHONUTF8"] = "1"
    pythonpath = os.pathsep.join(str(ROOT / path) for path in SOURCE_ROOTS)
    if env.get("PYTHONPATH"):
        pythonpath = f"{pythonpath}{os.pathsep}{env['PYTHONPATH']}"
    env["PYTHONPATH"] = pythonpath

    say(f"[env] QA_MODE={mode} QA_DATA_DIR={env['QA_DATA_DIR']} QA_PORT={api_port}")
    say(
        f"[trace] --debug={'on' if env['QA_DEBUG_TRACE'] == 'local' else 'off'} "
        f"mode={env['QA_DEBUG_TRACE']} launch_id={env['QA_TRACE_LAUNCH_ID']}"
    )
    say(f"[trace] service logs: {service_log_dir(env)}")
    trace_dir = data_dir / "logs" / "traces" / env["QA_TRACE_LAUNCH_ID"]
    if env["QA_DEBUG_TRACE"] == "local":
        say(f"[trace] local payloads: {trace_dir}")
        say("[trace] this launch saves redacted prompts and raw model output locally")
    else:
        say("[trace] metadata only; use up/api/worker --debug for local payloads")
    if mode == "scaffold":
        say("[env] scaffold mode: business routes answer 501; no migration is needed")

    if mode == "operational":
        arg_target = getattr(args, "chunk_target", None)
        env_target = env.get("QA_CHUNK_TARGET_TOKENS")
        raw_target = (
            arg_target
            if arg_target is not None
            else (env_target if env_target not in (None, "") else None)
        )
        arg_overlap = getattr(args, "chunk_overlap", None)
        env_overlap = env.get("QA_CHUNK_OVERLAP_TOKENS")
        raw_overlap = (
            arg_overlap
            if arg_overlap is not None
            else (env_overlap if env_overlap not in (None, "") else None)
        )
        target = _positive_int(
            raw_target if raw_target is not None else DEFAULT_CHUNK_TARGET_TOKENS,
            "chunk target tokens",
        )
        if raw_overlap is not None:
            try:
                overlap = int(str(raw_overlap))
            except (TypeError, ValueError) as error:
                raise SystemExit(
                    f"chunk overlap tokens must be an integer, got {raw_overlap!r}"
                ) from error
        else:
            overlap = DEFAULT_CHUNK_OVERLAP_TOKENS
        if overlap < 0 or overlap >= target:
            raise SystemExit(f"chunk overlap must be 0 <= overlap < target, got {overlap}/{target}")
        source = (
            "configured"
            if (raw_target is not None and raw_overlap is not None)
            else "launcher default"
        )
        env["QA_CHUNK_TARGET_TOKENS"] = str(target)
        env["QA_CHUNK_OVERLAP_TOKENS"] = str(overlap)
        say(f"[env] chunk profile {target}/{overlap} ({source})")

        if not getattr(args, "no_ollama", False):
            # ``[]`` / ``{}`` / blank are the template's "let the launcher
            # probe" values. Treating the raw string as truthy skipped the
            # probe and made a running Ollama look unavailable.
            targets, endpoints = _parse_runtime_config(
                env.get("QA_RUNTIME_TARGETS"), env.get("QA_RUNTIME_ENDPOINTS")
            )
            missing = _missing_runtime_endpoints(targets, endpoints)
            if targets and not missing:
                say("[env] model runtime: QA_RUNTIME_TARGETS already configured; not probing")
            elif targets:
                # Keep the operator's explicit targets; never replace them with
                # whatever a local probe happens to find.
                say(
                    "[env] model runtime: explicit target(s) have no usable endpoint: "
                    f"{', '.join(missing)}; set QA_RUNTIME_ENDPOINTS for each target"
                )
                env["QA_RUNTIME_TARGETS"] = json.dumps(targets)
            else:
                url = (
                    getattr(args, "ollama_url", None)
                    or env.get("QA_OLLAMA_URL")
                    or OLLAMA_DEFAULT_URL
                )
                version = probe_ollama(url)
                if version is None:
                    if env.get("QA_EXTERNAL_MODEL_ENDPOINT", "").strip() or env.get(
                        "QA_EXTERNAL_PROVIDERS", ""
                    ).strip() not in {"", "[]"}:
                        say(
                            f"[env] no Ollama answered at {url}; external generation is configured."
                        )
                    else:
                        say(
                            f"[env] no Ollama answered at {url}; model routes will report 503. "
                            "Next: start Ollama (`ollama serve`), pass --ollama-url, "
                            "set QA_RUNTIME_TARGETS/QA_RUNTIME_ENDPOINTS, or use --no-ollama."
                        )
                else:
                    env["QA_RUNTIME_TARGETS"] = json.dumps(
                        [
                            {
                                "target_id": "ollama",
                                "kind": "ollama",
                                "display_name": f"Local Ollama {version}",
                            }
                        ]
                    )
                    env["QA_RUNTIME_ENDPOINTS"] = json.dumps({"ollama": url.rstrip("/")})
                    say(f"[env] model runtime: target_id=ollama -> {url} (version {version})")
    return env


def service_log_dir(env: dict[str, str]) -> Path:
    """Keep concurrent/restarted launch logs separate, including ordinary runs."""
    return Path(env["QA_DATA_DIR"]) / "logs" / "launches" / env["QA_TRACE_LAUNCH_ID"]


def _parse_runtime_config(
    targets_raw: str | None, endpoints_raw: str | None
) -> tuple[list, dict]:
    """Parse the runtime env pair; empty JSON means "not configured".

    ``.env.example`` ships ``QA_RUNTIME_TARGETS=[]`` and
    ``QA_RUNTIME_ENDPOINTS={}``; both mean "let the launcher probe", not "a
    runtime is configured but has no targets". Explicit targets are *never*
    discarded: a missing endpoint is reported by the caller so the operator can
    fix it instead of silently losing the configuration.
    """

    def load(raw: str | None) -> object:
        text = (raw or "").strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    targets = load(targets_raw)
    endpoints = load(endpoints_raw)
    if not isinstance(targets, list):
        targets = [targets] if isinstance(targets, dict) else []
    if not isinstance(endpoints, dict):
        endpoints = {}
    usable_endpoints = {
        key: value
        for key, value in endpoints.items()
        if isinstance(key, str) and isinstance(value, str) and value.strip()
    }
    return targets, usable_endpoints


def _missing_runtime_endpoints(targets: list, endpoints: dict) -> list[str]:
    """Target ids the operator configured without a usable endpoint."""
    missing: list[str] = []
    for target in targets:
        target_id = target.get("target_id") if isinstance(target, dict) else None
        if not isinstance(target_id, str) or not target_id.strip():
            missing.append("<missing target_id>")
        elif target_id not in endpoints:
            missing.append(target_id)
    return missing


def web_env(api_port: int) -> dict[str, str]:
    env = base_environ()
    for key in tuple(env):
        if key == "QA_DEBUG_TRACE" or key.startswith("QA_TRACE_"):
            del env[key]
    env["QA_API_TARGET"] = f"http://127.0.0.1:{api_port}"
    return env


# --------------------------------------------------------------------------- #
# Tool resolution and supervision
# --------------------------------------------------------------------------- #


def require_venv() -> str:
    if not VENV_PY.is_file():
        raise SystemExit(
            "the workspace venv is missing; run `python scripts/run.py setup` first"
        )
    return str(VENV_PY)


def require_node() -> str:
    node = shutil.which("node")
    if not node:
        raise SystemExit("node is not on PATH; install Node 24 and reopen the shell")
    return node


def require_npm() -> str:
    npm = shutil.which("npm")
    if not npm:
        raise SystemExit("npm is not on PATH; install Node 24 and reopen the shell")
    return npm


def require_node_modules() -> None:
    if not (ROOT / "node_modules").is_dir():
        raise SystemExit("node_modules is missing; run `python scripts/run.py setup` first")


@dataclass
class Child:
    name: str
    process: subprocess.Popen[str]
    log_path: Path


def _kill_tree(process: subprocess.Popen[str]) -> None:
    if IS_WINDOWS:
        # The venv python.exe is a launcher; killing only it can leave the real
        # interpreter (and its listening socket) alive. Kill the whole tree.
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        process.wait(timeout=5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


class Supervisor:
    """Owns exactly the children this launcher started."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir
        self.children: list[Child] = []

    def spawn(
        self, name: str, command: list[str], cwd: Path, env: dict[str, str]
    ) -> Child:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"{name}.log"
        kwargs: dict[str, object] = {}
        if IS_WINDOWS:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        process = subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **kwargs,
        )
        child = Child(name=name, process=process, log_path=log_path)
        threading.Thread(target=self._pump, args=(child,), daemon=True).start()
        self.children.append(child)
        try:
            shown = log_path.relative_to(ROOT)
        except ValueError:
            shown = log_path
        say(f"[{name}] pid {process.pid}; log {shown}")
        return child

    def _pump(self, child: Child) -> None:
        stream = child.process.stdout
        if stream is None:
            return
        with child.log_path.open("w", encoding="utf-8") as log:
            for line in stream:
                log.write(line)
                log.flush()
                print(f"[{child.name}] {line.rstrip()}", flush=True)

    def watch(self, deadline: float | None = None) -> int:
        while True:
            for child in self.children:
                code = child.process.poll()
                if code is not None:
                    say(f"\n[{child.name}] exited with code {code}")
                    return code
            if STOP.is_set():
                say("\n[up] stop requested; shutting every component down")
                return 0
            if deadline is not None and time.time() >= deadline:
                say("\n[up] --exit-after reached; stopping every component")
                return 0
            time.sleep(0.3)

    def terminate_all(self) -> None:
        for child in reversed(self.children):
            if child.process.poll() is None:
                say(f"[{child.name}] stopping")
                _kill_tree(child.process)


def run_command(
    label: str, command: list[str], cwd: Path = ROOT, env: dict[str, str] | None = None
) -> int:
    say(f"\n==> {label}")
    started = time.time()
    try:
        code = subprocess.run(command, cwd=str(cwd), env=env, check=False).returncode
    except FileNotFoundError as error:
        fail(f"command not found: {error.filename}")
        return 127
    except KeyboardInterrupt:
        say("\ninterrupted")
        return 130
    say(f"<== {label}: exit {code} ({time.time() - started:.1f}s)")
    return code


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def _ensure_submodules() -> int:
    """Populate Git submodules (notably ``packages/docloc``) after a plain clone."""
    marker = ROOT / "packages" / "docloc" / "pyproject.toml"
    if marker.is_file():
        return 0
    if not (ROOT / ".git").exists():
        fail(
            f"missing {marker} and no .git metadata found; "
            "clone with `git clone --recurse-submodules https://github.com/fanmm01/grounded-kb-qa.git`."
        )
        return 1
    git = shutil.which("git")
    if not git:
        fail("git is not on PATH; cannot initialize submodule packages/docloc")
        return 1
    say("[setup] packages/docloc submodule is empty; initializing automatically...")
    code = run_command(
        "git submodule update --init --recursive",
        [git, "submodule", "update", "--init", "--recursive"],
    )
    if code != 0:
        return code
    if not marker.is_file():
        fail(
            f"submodule initialization finished but {marker} is still missing; "
            "verify network access to https://github.com/fanmm01/docloc.git"
        )
        return 1
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    code = _ensure_submodules()
    if code != 0:
        return code
    uv = shutil.which("uv")
    if not uv:
        fail("uv is not on PATH; see https://docs.astral.sh/uv/")
        return 1
    code = run_command(
        "uv sync --all-packages --group dev",
        [uv, "sync", "--all-packages", "--group", "dev"],
    )
    if code != 0:
        return code
    npm = require_npm()
    if (ROOT / "node_modules").is_dir() and not args.force:
        say("[setup] node_modules exists; skipping npm ci (use --force to reinstall)")
    else:
        code = run_command("npm ci", [npm, "ci"])
        if code != 0:
            return code
    say("\nsetup complete. next: python scripts/run.py up")
    return 0


def run_migrate(env: dict[str, str]) -> int:
    return run_command(
        "migrate (explicit; creates QA_DATA_DIR/qa.sqlite3 when missing)",
        [require_venv(), "-m", "qa_service.migrate", "--target", "head"],
        env=env,
    )


def cmd_migrate(args: argparse.Namespace) -> int:
    env = service_env(args)
    if env["QA_MODE"] == "scaffold" and not args.force:
        fail("scaffold mode has no business database; pass --force if you really want one")
        return 1
    code = run_migrate(env)
    if code == 0:
        database = Path(env["QA_DATA_DIR"]) / "qa.sqlite3"
        say(f"[migrate] database: {database}")
    return code


def cmd_init(args: argparse.Namespace) -> int:
    path = ROOT / ".env"
    if path.exists() and not args.force:
        fail(".env already exists; use init --force to update the preset keys")
        return 1
    if any(char in args.data_dir for char in "\r\n"):
        fail("--data-dir must fit on one .env line")
        return 1
    target, overlap = PERSONAL_PRESETS[args.preset]
    try:
        providers = json.loads(read_dotenv(path).get("QA_EXTERNAL_PROVIDERS", "[]") or "[]")
    except json.JSONDecodeError:
        providers = None
    if not isinstance(providers, list) or any(not isinstance(item, dict) for item in providers):
        fail("QA_EXTERNAL_PROVIDERS must be an array of objects")
        return 1
    providers = [item for item in providers if item.get("target_id") != args.provider]
    providers.append(DEEPSEEK_PROVIDER)
    settings = {
        "QA_MODE": "operational",
        "QA_DATA_DIR": args.data_dir,
        "QA_CHUNK_TARGET_TOKENS": str(target),
        "QA_CHUNK_OVERLAP_TOKENS": str(overlap),
        "QA_VECTOR_DIMENSION": "",
        "QA_RETRIEVAL_MODE": "auto",
        "QA_EXTERNAL_PROVIDERS": json.dumps(providers, ensure_ascii=False, separators=(",", ":")),
    }
    old = path.read_text(encoding="utf-8").splitlines() if path.exists() else [
        "# Set DEEPSEEK_API_KEY in the service process environment.",
    ]
    lines = []
    written = set()
    for line in old:
        stripped = line.lstrip()
        key = stripped.removeprefix("export ").partition("=")[0].strip()
        if not stripped.startswith("#") and key in settings:
            if key not in written:
                lines.append(f"{key}={settings[key]}")
                written.add(key)
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in settings.items() if key not in written)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".env.", delete=False
    ) as output:
        temporary = Path(output.name)
        output.write("\n".join(lines) + "\n")
    try:
        if args.force:
            temporary.replace(path)
        else:
            os.link(temporary, path)
    except FileExistsError:
        fail(".env already exists; use init --force to update the preset keys")
        return 1
    finally:
        temporary.unlink(missing_ok=True)
    say(f"[init] {args.preset} ({target}/{overlap}) configured in {path}")
    say("[init] Export DEEPSEEK_API_KEY, then discover and select deepseek-flash in WebUI.")
    if probe_ollama(OLLAMA_DEFAULT_URL):
        say("[init] Ollama detected; optionally bind it as your local embedder.")
    else:
        say("[init] Start with: python scripts/run.py up --prod-web --no-ollama --open")
    return 0


def _ensure_widget_bundle(npm: str) -> int:
    bundle = ROOT / "WebWidget" / "dist" / "qa-widget.js"
    if bundle.is_file():
        return 0
    say("[web] WebWidget/dist is missing; building @qa/widget once (WebUI imports it)")
    return run_command("npm run build -w @qa/widget", [npm, "run", "build", "-w", "@qa/widget"])


def _wait_for_api(port: int, api: Child, timeout: float = 60.0) -> bool:
    url = f"http://127.0.0.1:{port}/healthz"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if api.process.poll() is not None:
            return False
        status, body = http_get(url, timeout=0.7)
        if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
            return True
        time.sleep(0.3)
    return False


def cmd_up(args: argparse.Namespace) -> int:
    python = require_venv()
    env = service_env(args)
    api_port = int(env["QA_PORT"])
    prod_web = args.prod_web
    dev_web = not args.no_web and not prod_web
    web_port = api_port if prod_web else args.web_port
    npm = require_npm() if dev_web else None
    env["QA_SERVE_WEBUI"] = "true" if prod_web else "false"
    if dev_web:
        require_node_modules()

    if not _free_port("127.0.0.1", api_port):
        return _port_conflict("API", api_port)
    if dev_web and not _free_port("127.0.0.1", args.web_port):
        return _port_conflict("WebUI", args.web_port)

    if npm is not None:
        code = _ensure_widget_bundle(npm)
        if code != 0:
            return code

    if prod_web and not (ROOT / "WebUI" / "dist" / "index.html").is_file():
        require_node_modules()
        build_npm = require_npm()
        code = run_command(
            "build WebUI", [build_npm, "run", "build", "-w", "@qa/webui"],
            env=web_env(api_port),
        )
        if code != 0:
            return code

    if env["QA_MODE"] == "operational" and not args.no_migrate:
        code = run_migrate(env)
        if code != 0:
            say("[up] migration failed; not starting the services")
            return code

    supervisor = Supervisor(service_log_dir(env))
    try:
        api = supervisor.spawn("api", [python, "-m", "qa_service"], ROOT, env)
        if not args.no_worker:
            supervisor.spawn("worker", [python, "-m", "qa_service.worker"], ROOT, env)
        if npm is not None:
            supervisor.spawn(
                "web",
                [
                    require_node(),
                    "scripts/run-bin.mjs",
                    "vite",
                    "vite",
                    "--port",
                    str(args.web_port),
                    "--strictPort",
                ],
                ROOT / "WebUI",
                web_env(api_port),
            )

        say("\n[up] waiting for /healthz ...")
        if not _wait_for_api(api_port, api):
            fail("qa-api did not become healthy within 60s; see the [api] output above")
            return 1

        status, body = http_get(f"http://127.0.0.1:{api_port}/readyz")
        detail = ""
        if isinstance(body, dict):
            detail = (
                f"management={body.get('management_api_ready')} "
                f"retrieval={body.get('retrieval_roles_ready')} "
                f"answer={body.get('answer_roles_ready')}"
            )
        mode = ""
        _, health = http_get(f"http://127.0.0.1:{api_port}/healthz")
        if isinstance(health, dict):
            mode = str(health.get("mode", ""))
        say(f"[up] API    http://127.0.0.1:{api_port}  (mode={mode}, logs in {supervisor.log_dir})")
        if not args.no_worker:
            say("[up] Worker running (import/model jobs)")
        if dev_web or prod_web:
            say(f"[up] WebUI  http://127.0.0.1:{web_port}")
        say(f"[up] /readyz -> {status} ({detail or 'no body'}); a 503 here is the honest")
        say("     readiness result, not a startup failure: the admin pages use /v1 directly.")
        say("[up] press Ctrl+C to stop everything")

        if args.open and (dev_web or prod_web):
            web_url = f"http://127.0.0.1:{web_port}/"
            for _ in range(30):
                if http_get(web_url, timeout=0.7)[0] == 200:
                    webbrowser.open(web_url)
                    break
                time.sleep(0.2)
            else:
                warn(f"WebUI did not respond at {web_url}")
        deadline = time.time() + args.exit_after if args.exit_after else None
        code = supervisor.watch(deadline)
    except KeyboardInterrupt:
        say("\n[up] interrupted")
        code = 0
    finally:
        supervisor.terminate_all()
    return code


def cmd_api(args: argparse.Namespace) -> int:
    env = service_env(args)
    database = Path(env["QA_DATA_DIR"]) / "qa.sqlite3"
    if env["QA_MODE"] == "operational" and not database.is_file():
        warn(f"{database} does not exist yet; business routes will answer 503 until migrated")
        say("      run `python scripts/run.py migrate` (or use `run.py up`)")
    supervisor = Supervisor(service_log_dir(env))
    try:
        supervisor.spawn("api", [require_venv(), "-m", "qa_service"], ROOT, env)
        say(f"[api] http://127.0.0.1:{env['QA_PORT']}; press Ctrl+C to stop")
        code = supervisor.watch(time.time() + args.exit_after if args.exit_after else None)
    except KeyboardInterrupt:
        code = 0
    finally:
        supervisor.terminate_all()
    return code


def cmd_worker(args: argparse.Namespace) -> int:
    env = service_env(args)
    supervisor = Supervisor(service_log_dir(env))
    try:
        supervisor.spawn("worker", [require_venv(), "-m", "qa_service.worker"], ROOT, env)
        say("[worker] polling for jobs; press Ctrl+C to stop")
        code = supervisor.watch(time.time() + args.exit_after if args.exit_after else None)
    except KeyboardInterrupt:
        code = 0
    finally:
        supervisor.terminate_all()
    return code


def cmd_web(args: argparse.Namespace) -> int:
    require_venv()
    require_node_modules()
    npm = require_npm()
    code = _ensure_widget_bundle(npm)
    if code != 0:
        return code
    api_port = _positive_int(args.api_port or 8000, "--api-port")
    if not _free_port("127.0.0.1", args.web_port):
        return _port_conflict("WebUI", args.web_port)
    supervisor = Supervisor(ROOT / "var" / "logs")
    try:
        supervisor.spawn(
            "web",
            [
                require_node(),
                "scripts/run-bin.mjs",
                "vite",
                "vite",
                "--port",
                str(args.web_port),
                "--strictPort",
            ],
            ROOT / "WebUI",
            web_env(api_port),
        )
        say(f"[web] http://127.0.0.1:{args.web_port} (proxying /v1 -> {api_port})")
        if args.open:
            webbrowser.open(f"http://127.0.0.1:{args.web_port}/")
        code = supervisor.watch(time.time() + args.exit_after if args.exit_after else None)
    except KeyboardInterrupt:
        code = 0
    finally:
        supervisor.terminate_all()
    return code


# --------------------------------------------------------------------------- #
# Verification suites
# --------------------------------------------------------------------------- #

Step = tuple[str, list[str], Path, dict[str, str]]


def _steps(suite: str, args: argparse.Namespace) -> list[Step]:
    python = require_venv()
    node = require_node()
    npm = require_npm()
    ts = ROOT
    backend_pytest: Step = ("pytest", [python, "-m", "pytest", "-q"], ROOT, {})
    cross_stream: Step = (
        "pytest tests/integration/cross_stream",
        [python, "-m", "pytest", "tests/integration/cross_stream", "-q"],
        ROOT,
        {},
    )
    ruff: Step = ("ruff check .", [python, "-m", "ruff", "check", "."], ROOT, {})
    contracts: Step = (
        "contracts export --check",
        [python, "scripts/export_contracts.py", "--check"],
        ROOT,
        {},
    )
    distribution: Step = (
        "distribution --check",
        [python, "scripts/check_distribution.py", "--check"],
        ROOT,
        {},
    )
    typecheck: Step = ("npm run typecheck", [npm, "run", "typecheck"], ts, {})
    scaffold: Step = ("npm run test:scaffold", [npm, "run", "test:scaffold"], ts, {})
    build: Step = ("npm run build", [npm, "run", "build"], ts, {})
    e2e: Step = ("npm run test:e2e (admin, Edge)", [npm, "run", "test:e2e"], ts, {})
    e2e_p4: Step = (
        "playwright p4-widget-hosts",
        [
            node,
            "scripts/run-bin.mjs",
            "@playwright/test",
            "playwright",
            "test",
            "--config",
            "../tests/frontend/e2e/playwright.p4.config.ts",
        ],
        ROOT / "WebUI",
        {},
    )
    live: Step = (
        "pytest tests/live (QA_LIVE_OLLAMA=1)",
        [python, "-m", "pytest", "tests/live", "-q"],
        ROOT,
        {"QA_LIVE_OLLAMA": "1"},
    )
    suites = {
        "fast": [ruff, contracts, distribution, typecheck],
        "backend": [backend_pytest],
        "frontend": [typecheck, scaffold, build],
        "gate": [
            ruff,
            contracts,
            distribution,
            backend_pytest,
            cross_stream,
            typecheck,
            scaffold,
            build,
        ],
        "all": [
            ruff,
            contracts,
            distribution,
            backend_pytest,
            cross_stream,
            typecheck,
            scaffold,
            build,
            e2e,
        ],
        "e2e": [e2e],
        "e2e-p4": [e2e_p4],
        "live": [live],
    }
    if suite in suites:
        return suites[suite]
    # Unknown suite: treat the words as pytest arguments, e.g. `run.py test tests/scaffold -q`.
    return [(f"pytest {suite}", [python, "-m", "pytest", suite, *args.rest], ROOT, {})]


def cmd_test(args: argparse.Namespace) -> int:
    names = sorted(
        ["fast", "backend", "frontend", "gate", "all", "e2e", "e2e-p4", "live"]
    )
    if args.list:
        say("suites:")
        for name in names:
            say(f"  {name}")
        say("anything else is forwarded to pytest, e.g. `test tests/scaffold -q`")
        say("")
        say("  fast      ruff + contract export + distribution + TS typecheck")
        say("  backend   full pytest (tests/, Q&A_Assistant/tests, Evaluation/tests)")
        say("  frontend  TS typecheck + Vitest scaffold + production build")
        say("  gate      fast + backend + cross_stream + frontend (the documented gate)")
        say("  all       gate + admin browser E2E (real Edge, fixed ports)")
        say("  e2e       admin browser E2E only")
        say("  e2e-p4    two-origin widget E2E (separate Playwright config)")
        say("  live      tests/live with QA_LIVE_OLLAMA=1 (needs a real Ollama)")
        return 0
    steps = _steps(args.suite, args)
    results: list[tuple[str, int, float]] = []
    for label, command, cwd, extra in steps:
        env = dict(os.environ)
        env.update(extra)
        started = time.time()
        code = run_command(label, command, cwd=cwd, env=env)
        results.append((label, code, time.time() - started))
        if code != 0 and not args.keep_going:
            break
    say("\n==> summary")
    for label, code, seconds in results:
        say(f"  {'PASS' if code == 0 else 'FAIL'}  {label}  ({seconds:.1f}s)")
    failed = sum(1 for _, code, _ in results if code != 0)
    if failed:
        say(f"  {failed} step(s) failed")
        return 1
    if len(results) != len(steps):
        say(f"  stopped after {len(results)}/{len(steps)} step(s)")
        return 1
    say(f"  all {len(results)} step(s) passed")
    return 0


# --------------------------------------------------------------------------- #
# Read-only reporting
# --------------------------------------------------------------------------- #


def cmd_status(args: argparse.Namespace) -> int:
    env = base_environ()
    api_port = _positive_int(args.api_port or env.get("QA_PORT") or 8000, "--api-port")
    web_port = _positive_int(args.web_port or 5173, "--web-port")
    data_dir = Path(env.get("QA_DATA_DIR") or "var")
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir

    status, health = http_get(f"http://127.0.0.1:{api_port}/healthz")
    if status == 200 and isinstance(health, dict):
        say(f"API     : 127.0.0.1:{api_port}  healthz {status} mode={health.get('mode')}")
        ready_status, ready = http_get(f"http://127.0.0.1:{api_port}/readyz")
        if isinstance(ready, dict):
            say(
                f"          readyz {ready_status} management={ready.get('management_api_ready')}"
                f" retrieval={ready.get('retrieval_roles_ready')}"
                f" answer={ready.get('answer_roles_ready')}"
            )
    else:
        say(f"API     : 127.0.0.1:{api_port}  not answering (healthz status {status})")
    owner = None if _free_port("127.0.0.1", api_port) else port_owner(api_port)
    if owner:
        say(f"          port owner: {owner}")

    web_free = _free_port("127.0.0.1", web_port)
    say(
        f"WebUI   : 127.0.0.1:{web_port}  "
        + ("free" if web_free else f"listening ({port_owner(web_port) or 'owner unknown'})")
    )

    version = probe_ollama(
        env.get("QA_OLLAMA_URL") or OLLAMA_DEFAULT_URL
    )
    say(f"Ollama  : {OLLAMA_DEFAULT_URL}  {('version ' + version) if version else 'not answering'}")

    database = data_dir / "qa.sqlite3"
    if database.is_file():
        say(f"Data    : {database}  ({database.stat().st_size / 1024:.0f} KiB)")
    else:
        say(f"Data    : {database}  missing (run `run.py migrate`)")
    bundle = ROOT / "WebWidget" / "dist" / "qa-widget.js"
    bundle_state = "present" if bundle.is_file() else "missing (run.py web builds it)"
    say(f"Widget  : {bundle}  {bundle_state}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    del args
    checks: list[tuple[str, bool, str]] = []

    def record(label: str, ok: bool, detail: str) -> None:
        checks.append((label, ok, detail))

    record("python launcher", True, f"{sys.version.split()[0]} ({sys.executable})")
    if VENV_PY.is_file():
        try:
            version = subprocess.run(
                [str(VENV_PY), "--version"],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
            ).stdout.strip()
        except OSError as error:
            version = f"unreadable: {error}"
        record("venv python", True, f"{version} ({VENV_PY})")
    else:
        record("venv python", False, f"missing {VENV_PY}; run setup")
    for tool in ("uv", "node", "npm"):
        path = shutil.which(tool)
        record(tool, path is not None, path or "not on PATH")
    docloc_manifest = ROOT / "packages" / "docloc" / "pyproject.toml"
    docloc_detail = (
        str(docloc_manifest)
        if docloc_manifest.is_file()
        else "empty; run `python scripts/run.py setup`"
    )
    record("docloc submodule", docloc_manifest.is_file(), docloc_detail)
    record("node_modules", (ROOT / "node_modules").is_dir(), str(ROOT / "node_modules"))
    bundle = ROOT / "WebWidget" / "dist" / "qa-widget.js"
    record("widget bundle", bundle.is_file(), str(bundle))
    env = base_environ()
    api_port = _positive_int(env.get("QA_PORT") or 8000, "QA_PORT")
    record("api port free", _free_port("127.0.0.1", api_port), f"127.0.0.1:{api_port}")
    record("web port free", _free_port("127.0.0.1", 5173), "127.0.0.1:5173 (--web-port changes it)")
    version = probe_ollama(env.get("QA_OLLAMA_URL") or OLLAMA_DEFAULT_URL)
    record("ollama", version is not None, f"{OLLAMA_DEFAULT_URL} version {version or 'none'}")

    say("\nenvironment:")
    width = max(len(label) for label, _, _ in checks)
    for label, ok, detail in checks:
        say(f"  {'ok  ' if ok else 'MISS'}  {label.ljust(width)}  {detail}")
    dotenv = ROOT / ".env"
    say(
        "  info  "
        + "config".ljust(width)
        + f"  {dotenv if dotenv.is_file() else 'no .env (optional; .env.example is the template)'}"
    )
    missing = [label for label, ok, _ in checks if not ok]
    if missing:
        say(f"\nmissing: {', '.join(missing)}")
        say("next: python scripts/run.py setup")
        return 1
    say("\nnext: python scripts/run.py up")
    return 0


def cmd_qa(args: argparse.Namespace) -> int:
    env = base_environ()
    env.setdefault(
        "QA_BASE_URL",
        f"http://127.0.0.1:{env.get('QA_PORT') or 8000}",
    )
    forwarded = list(args.qa_args)
    if forwarded and forwarded[0] == "--":
        forwarded = forwarded[1:]
    entry = VENV_BIN / ("qa.exe" if IS_WINDOWS else "qa")
    if entry.is_file():
        command = [str(entry), *forwarded]
    else:
        command = [
            require_venv(),
            "-c",
            "from qa_cli.main import main; main()",
            *forwarded,
        ]
    if not forwarded:
        say(f"qa CLI (base url {env['QA_BASE_URL']}); pass arguments, e.g. `qa kb list --json`")
        command.append("--help")
    try:
        return subprocess.run(command, cwd=str(ROOT), env=env, check=False).returncode
    except KeyboardInterrupt:
        return 130


# --------------------------------------------------------------------------- #
# Argument parsing
# --------------------------------------------------------------------------- #


def add_service_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", help="QA_DATA_DIR (default: .env, else var)")
    parser.add_argument("--api-port", type=int, help="qa-api port (default: .env, else 8000)")
    parser.add_argument(
        "--chunk-target", type=int, help="QA_CHUNK_TARGET_TOKENS (default: 120)"
    )
    parser.add_argument(
        "--chunk-overlap", type=int, help="QA_CHUNK_OVERLAP_TOKENS (default: 20)"
    )
    parser.add_argument(
        "--scaffold", action="store_true", help="force QA_MODE=scaffold (business routes 501)"
    )
    parser.add_argument("--ollama-url", help=f"Ollama endpoint (default: {OLLAMA_DEFAULT_URL})")
    parser.add_argument(
        "--no-ollama", action="store_true", help="do not probe/register a local Ollama"
    )


def add_exit_after(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--exit-after",
        type=float,
        metavar="SECONDS",
        help="smoke test: stop this launcher (and its children) after N seconds",
    )


class LauncherParser(argparse.ArgumentParser):
    def parse_known_args(self, args=None, namespace=None):  # noqa: ANN001, ANN201
        parsed, extras = super().parse_known_args(args, namespace)
        command = getattr(parsed, "command", None)
        if command is not None:
            if not hasattr(parsed, "debug"):
                parsed.debug = False
            if parsed.debug and command not in {"up", "api", "worker"}:
                self.error("--debug only applies to backend launches: up, api, worker")
        return parsed, extras


def add_debug_option(parser: argparse.ArgumentParser) -> None:
    # Both parsers suppress the default so an absent child flag cannot overwrite
    # a true value parsed before the subcommand (or vice versa).
    parser.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="up/api/worker only: save redacted prompts and raw model output for this launch",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = LauncherParser(
        prog="run.py",
        description="One-step launcher for the Q&A workspace (development and verification).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python scripts/run.py setup\n"
            "  python scripts/run.py up\n"
            "  python scripts/run.py up --debug  # local prompt/output traces for this launch\n"
            "  python scripts/run.py --debug api\n"
            "  python scripts/run.py worker --debug\n"
            "  python scripts/run.py up --no-web --exit-after 20\n"
            "  python scripts/run.py test gate\n"
            "  python scripts/run.py qa kb list --json\n"
        ),
    )
    add_debug_option(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write a personal-use .env preset")
    init.add_argument("--preset", choices=PERSONAL_PRESETS, default="personal-all")
    init.add_argument("--provider", choices=["deepseek"], default="deepseek")
    init.add_argument("--data-dir", default="var")
    init.add_argument("--force", action="store_true", help="update existing preset keys")
    init.set_defaults(func=cmd_init)

    setup = sub.add_parser("setup", help="uv sync + npm ci")
    setup.add_argument("--force", action="store_true", help="reinstall node_modules too")
    setup.set_defaults(func=cmd_setup)

    up = sub.add_parser("up", help="migrate (if needed) + api + worker + web in one foreground run")
    add_service_options(up)
    add_debug_option(up)
    add_exit_after(up)
    up.add_argument("--web-port", type=int, default=5173)
    web_mode = up.add_mutually_exclusive_group()
    web_mode.add_argument("--no-web", action="store_true", help="backend only")
    web_mode.add_argument(
        "--prod-web", action="store_true", help="serve built WebUI on the API port"
    )
    up.add_argument("--no-worker", action="store_true", help="skip the import/model worker")
    up.add_argument("--no-migrate", action="store_true", help="do not run the explicit migration")
    up.add_argument("--open", action="store_true", help="open the admin UI in a browser")
    up.set_defaults(func=cmd_up)

    api = sub.add_parser("api", help="start only qa-api")
    add_service_options(api)
    add_debug_option(api)
    add_exit_after(api)
    api.set_defaults(func=cmd_api)

    worker = sub.add_parser("worker", help="start only qa-worker")
    add_service_options(worker)
    add_debug_option(worker)
    add_exit_after(worker)
    worker.set_defaults(func=cmd_worker)

    web = sub.add_parser("web", help="start only the WebUI dev server")
    web.add_argument("--api-port", type=int, help="backend port to proxy to (default 8000)")
    web.add_argument("--web-port", type=int, default=5173)
    web.add_argument("--open", action="store_true")
    add_exit_after(web)
    web.set_defaults(func=cmd_web)

    migrate = sub.add_parser("migrate", help="explicitly apply schema migrations")
    add_service_options(migrate)
    migrate.add_argument("--force", action="store_true", help="allow it in scaffold mode")
    migrate.set_defaults(func=cmd_migrate)

    test = sub.add_parser("test", help="run the documented verification suites")
    test.add_argument("suite", nargs="?", default="gate")
    test.add_argument("--keep-going", action="store_true", help="do not stop at the first failure")
    test.add_argument("--list", action="store_true", help="list suites and exit")
    test.set_defaults(func=cmd_test, rest=[])

    status = sub.add_parser("status", help="read-only: probe API, ports, Ollama and data")
    status.add_argument("--api-port", type=int)
    status.add_argument("--web-port", type=int)
    status.set_defaults(func=cmd_status)

    doctor = sub.add_parser("doctor", help="check the tools this launcher needs")
    doctor.set_defaults(func=cmd_doctor)

    qa = sub.add_parser("qa", help="forward to the `qa` CLI (uses QA_BASE_URL/QA_PORT)")
    qa.add_argument("qa_args", nargs=argparse.REMAINDER)
    qa.set_defaults(func=cmd_qa)

    return parser


def main(argv: list[str] | None = None) -> int:
    _reconfigure_streams()
    install_stop_handlers()
    parser = build_parser()
    args, extras = parser.parse_known_args(argv)
    # ``test`` is the only command that accepts pass-through arguments. Anything
    # left over must not be swallowed silently: an unknown suite name is a
    # pytest target, so the rest becomes its arguments.
    if extras:
        if args.command != "test":
            parser.error(f"unrecognized arguments: {' '.join(extras)}")
        args.rest = extras
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
