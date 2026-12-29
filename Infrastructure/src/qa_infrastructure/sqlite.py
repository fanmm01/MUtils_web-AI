"""SQLite metadata store: explicit migrations plus an async unit of work.

The store never creates a database file on import or application start. A caller
must run :meth:`SQLiteStore.migrate` (admin action, also exposed as
``qa-migrate``) before :meth:`SQLiteStore.open`.

``sqlite3`` is synchronous; every statement runs in a worker thread while a
single asyncio lock serializes access. A transaction holds that lock for its
whole body (tracked with a context variable so nested repository calls do not
deadlock), which is enough for the single-process course deployment and keeps
read-modify-write sequences honest.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
if not MIGRATIONS_DIR.exists():
    MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


@dataclass(slots=True)
class MigrationResult:
    applied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    version: int = 0


class SQLiteStore:
    """One connection, one asynchronous lock, explicit transactions."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        self._connection: sqlite3.Connection | None = None
        self._lock: asyncio.Lock | None = None
        self._conn_lock = threading.RLock()
        self._in_tx: ContextVar[int | None] = ContextVar(
            f"sqlite_in_tx_{id(self)}", default=None
        )
        self._tx_seq: int = 0
        self._active_tx_id: int | None = None
        self._savepoints: list[str] = []
        self._savepoint_seq: int = 0
        self._sp_lineage: ContextVar[tuple[str, ...]] = ContextVar(
            f"sqlite_sp_lineage_{id(self)}", default=()
        )
        self._sp_cond: asyncio.Condition | None = None
        self._sp_busy: bool = False

    # -- lifecycle --------------------------------------------------------
    async def open(self) -> SQLiteStore:
        return await asyncio.to_thread(self._open_sync)

    def _open_sync(self) -> SQLiteStore:
        with self._conn_lock:
            if self._connection is not None:
                return self
            if not self.database_path.exists():
                raise FileNotFoundError(
                    f"{self.database_path} does not exist;"
                    " run the explicit migration action first"
                )
            connection = sqlite3.connect(
                self.database_path, check_same_thread=False, isolation_level=None
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            self._connection = connection
            return self

    async def close(self) -> None:
        def _close_sync() -> None:
            with self._conn_lock:
                if self._connection is not None:
                    self._connection.close()
                    self._connection = None

        await asyncio.to_thread(_close_sync)

    @property
    def opened(self) -> bool:
        return self._connection is not None

    # -- explicit migration (admin action) -------------------------------
    async def migrate(self, target: str = "head") -> MigrationResult:
        return await asyncio.to_thread(self._migrate_sync, target)

    def _migrate_sync(self, target: str) -> MigrationResult:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database_path, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_meta ("
                " version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            row = connection.execute("SELECT MAX(version) FROM schema_meta").fetchone()
            current = int(row[0] or 0)
            result = MigrationResult(version=current)
            limit = None if target == "head" else int(target)
            for version, path in _migration_files():
                if (limit is not None and version > limit) or version <= current:
                    result.skipped.append(path.name)
                    continue
                script = path.read_text(encoding="utf-8")
                # ``executescript`` commits any open transaction first, so the
                # BEGIN/COMMIT must live inside the same script string.
                script = (
                    "BEGIN IMMEDIATE;\n"
                    f"{script}\n"
                    "INSERT INTO schema_meta (version, applied_at)"
                    f" VALUES ({version}, datetime('now'));\n"
                    "COMMIT;\n"
                )
                try:
                    connection.executescript(script)
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
                result.applied.append(path.name)
                result.version = version
            return result
        finally:
            connection.close()

    # -- transaction ------------------------------------------------------
    def _is_in_active_tx(self) -> bool:
        tx_id = self._in_tx.get()
        return tx_id is not None and tx_id == self._active_tx_id

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[SQLiteStore]:
        """Serialized write transaction; nested use becomes a savepoint."""
        if self._is_in_active_tx():
            cond = self._ensure_sp_cond()
            lineage = self._sp_lineage.get()
            still_in_tx = True
            live_lineage: tuple[str, ...] = ()
            async with cond:
                while self._is_in_active_tx():
                    live_lineage = tuple(sp for sp in lineage if sp in self._savepoints)
                    if not self._sp_busy and tuple(self._savepoints) == live_lineage:
                        break
                    await cond.wait()
                if not self._is_in_active_tx():
                    still_in_tx = False
                else:
                    self._sp_busy = True
            if still_in_tx:
                self._savepoint_seq += 1
                savepoint = f"sp_{id(self):x}_{self._savepoint_seq}"
                try:
                    await self._statement(f"SAVEPOINT {savepoint}")
                except BaseException:
                    async with cond:
                        self._sp_busy = False
                        cond.notify_all()
                    raise
                async with cond:
                    self._savepoints.append(savepoint)
                    self._sp_busy = False
                    cond.notify_all()
                sp_token = self._sp_lineage.set((*live_lineage, savepoint))
                try:
                    yield self
                except BaseException:
                    await self._statement(f"ROLLBACK TO {savepoint}")
                    await self._statement(f"RELEASE {savepoint}")
                    raise
                else:
                    await self._statement(f"RELEASE {savepoint}")
                finally:
                    self._sp_lineage.reset(sp_token)
                    async with cond:
                        if self._savepoints and self._savepoints[-1] == savepoint:
                            self._savepoints.pop()
                        elif savepoint in self._savepoints:
                            self._savepoints.remove(savepoint)
                        cond.notify_all()
                return
        lock = self._ensure_lock()
        async with lock:
            await self._statement("BEGIN IMMEDIATE")
            self._tx_seq += 1
            tx_id = self._tx_seq
            self._active_tx_id = tx_id
            token = self._in_tx.set(tx_id)
            sp_token = self._sp_lineage.set(())
            try:
                yield self
            except BaseException:
                await self._statement("ROLLBACK")
                raise
            else:
                await self._statement("COMMIT")
            finally:
                self._savepoints.clear()
                self._sp_busy = False
                self._active_tx_id = None
                self._in_tx.reset(token)
                self._sp_lineage.reset(sp_token)
                if self._sp_cond is not None:
                    async with self._sp_cond:
                        self._sp_cond.notify_all()

    # -- statements -------------------------------------------------------
    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return await self._run_sync(lambda: self._execute(sql, params).fetchall())

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        rows = await self.fetchall(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        return await self._run_sync(lambda: self._execute(sql, params).rowcount or 0)

    def _run_locked(self, operation):  # type: ignore[no-untyped-def]
        with self._conn_lock:
            return operation()

    async def _statement(self, sql: str) -> None:
        """DDL/top-level transaction control already under the lock."""
        await asyncio.to_thread(self._run_locked, lambda: self._execute(sql))

    async def _run_sync(self, operation):  # type: ignore[no-untyped-def]
        if self._is_in_active_tx():
            return await asyncio.to_thread(self._run_locked, operation)
        lock = self._ensure_lock()
        async with lock:
            return await asyncio.to_thread(self._run_locked, operation)

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._conn_lock:
            if self._connection is None:
                raise RuntimeError("SQLiteStore is not open")
            return self._connection.execute(sql, tuple(params))

    def _ensure_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _ensure_sp_cond(self) -> asyncio.Condition:
        if self._sp_cond is None:
            self._sp_cond = asyncio.Condition()
        return self._sp_cond


def _migration_files() -> list[tuple[int, Path]]:
    files: list[tuple[int, Path]] = []
    if not MIGRATIONS_DIR.exists():
        return files
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        prefix = path.name.split("_", 1)[0]
        if prefix.isdigit():
            files.append((int(prefix), path))
    return files
