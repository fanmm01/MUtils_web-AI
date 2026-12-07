"""Reconcile watched directories with each independently published source."""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
import typer
from watchfiles import watch

from qa_client import Client, QAError
from qa_client.files import upload_directory

_IGNORE_DIRS = frozenset({
    ".git", ".obsidian", ".trash", "node_modules", ".venv", "dist", "build",
    "__pycache__", "target",
})


@dataclass(frozen=True)
class WatchRoot:
    kb_id: str
    path: Path
    debounce: float

    @property
    def source_id(self) -> str:
        value = f"{self.kb_id}\0{os.path.normcase(str(self.path))}"
        return "watch_" + hashlib.sha256(value.encode()).hexdigest()


def parse_roots(config: Path | None, kb_id: str | None, path: Path | None, debounce: float):
    if config is None:
        if not kb_id or path is None:
            raise ValueError("provide a KB ID and directory, or --config")
        records = [{"kb_id": kb_id, "path": str(path), "debounce": debounce}]
        base = Path.cwd()
    else:
        if kb_id is not None or path is not None:
            raise ValueError("--config and positional arguments are mutually exclusive")
        records = json.loads(config.read_text(encoding="utf-8-sig"))["roots"]
        base = config.resolve().parent
        if not isinstance(records, list) or not records:
            raise ValueError("watch config requires a nonempty roots array")
    roots = []
    for record in records:
        root = (base / record["path"]).resolve(strict=True)
        wait = float(record.get("debounce", debounce))
        if not root.is_dir() or not record["kb_id"] or not math.isfinite(wait) or wait <= 0:
            raise ValueError("each watch root needs a KB ID, a directory and a positive debounce")
        roots.append(WatchRoot(record["kb_id"], root, wait))
    if len({item.source_id for item in roots}) != len(roots):
        raise ValueError("watch roots must be unique per knowledge base")
    return roots


def _raise_walk_error(error: OSError) -> None:
    raise error


def _ignored(path: Path) -> bool:
    name = path.name.lower()
    return (
        name in _IGNORE_DIRS or name.startswith(("~$", ".~lock.", "#"))
        or name.endswith(("~", ".tmp", ".swp", ".lock"))
    )


def scan(root: Path, extensions: set[str]) -> dict[str, str]:
    result = {}
    for base, dirs, files in root.walk(on_error=_raise_walk_error):
        dirs[:] = [
            name for name in dirs
            if not (_ignored(Path(name)) or (base / name).is_symlink()
                    or (base / name).is_junction())
        ]
        for name in files:
            file = base / name
            if (
                _ignored(file) or file.suffix.lower().lstrip(".") not in extensions
                or file.is_symlink() or not file.is_file()
            ):
                continue
            with file.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            result[file.relative_to(root).as_posix()] = digest
    return result


def sync_root(client: Client, item: WatchRoot) -> str | None:
    source_id = item.source_id
    try:
        client.get_source(source_id)
    except QAError as error:
        if error.status != 404:
            raise
        client.create_source(item.kb_id, {
            "source_id": source_id, "kb_id": item.kb_id, "kind": "upload",
            "display_name": item.path.name or str(item.path),
            "revision": f"rev_{uuid4().hex}",
            "created_at": _timestamp(),
        })
    state = client.get_watch_state(source_id)
    prior = state["digests"]
    current = scan(item.path, set(state["extensions"]))
    changed = sorted(path for path in current if prior.get(path) != current[path])
    removed = {
        path: state["revisions"][path] for path in prior
        if path not in current and path in state["revisions"]
    }
    if not changed and not removed:
        return None
    result = upload_directory(
        client, item.path, {"relative_paths": changed, "removed_revisions": removed},
        source_id=source_id, kb_id=item.kb_id,
    )
    return result["job_id"]


def _timestamp() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def run_watch(client: Client, roots: list[WatchRoot]) -> None:
    jobs: dict[str, tuple[WatchRoot, str]] = {}
    pending = {root: 0.0 for root in roots}
    stop = threading.Event()

    def reconcile() -> None:
        now = time.monotonic()
        for kb_id, (item, job_id) in list(jobs.items()):
            try:
                job = client.get_job(job_id)
            except (QAError, httpx.HTTPError) as error:
                typer.echo(f"{item.path}: {error}", err=True)
                continue
            status = job.get("state")
            if status in {"succeeded", "failed", "cancelled", "outcome_unknown"}:
                del jobs[kb_id]
                if status != "succeeded":
                    typer.echo(f"{item.path}: {job_id} {status}", err=True)
                    pending[item] = now + 5
        for item, deadline in list(pending.items()):
            if deadline > now or item.kb_id in jobs:
                continue
            try:
                job_id = sync_root(client, item)
            except (QAError, httpx.HTTPError, OSError, ValueError) as error:
                typer.echo(f"{item.path}: {error}", err=True)
                pending[item] = now + 5
            else:
                del pending[item]
                if job_id:
                    jobs[item.kb_id] = (item, job_id)
                    typer.echo(f"{item.kb_id}: {job_id}")

    reconcile()
    next_recheck = time.monotonic() + 30
    try:
        for changes in watch(
            *dict.fromkeys(item.path for item in roots), watch_filter=None, stop_event=stop,
            debounce=100, step=50, rust_timeout=500, yield_on_timeout=True,
        ):
            now = time.monotonic()
            if now >= next_recheck:
                for item in roots:
                    pending.setdefault(item, now)
                next_recheck = now + 30
            for _, name in changes:
                changed_path = Path(name)
                for item in roots:
                    if changed_path.is_relative_to(item.path) and not any(
                        _ignored(part) for part in changed_path.relative_to(item.path).parents
                        if part.name
                    ) and not _ignored(changed_path):
                        pending[item] = now + item.debounce
            reconcile()
    except KeyboardInterrupt:
        stop.set()
