"""Migrations the server applies by itself when it starts.

ONLY THE FILES LISTED IN `STARTUP_MIGRATIONS`, each ONCE. Not every file in
app/db: the live database (RDS) has no record of which of those were applied by
hand, several were deliberately never run there, and scripts/migrate.py re-runs
seed and auth files that duplicate rows. A file is added to the list when it is
written for a release, and the deploy applies it.

Each file runs in its own transaction together with the row that records it in
`startup_migration`, so it is either applied and recorded or neither. A file
already recorded is skipped. A recorded file whose content has changed since is
NOT run again (a warning is logged): write a new file instead.

Several workers can start at once (uvicorn --workers, a Lambda cold start): an
advisory lock makes them take turns, and each re-checks the record after
waiting, so a file runs on one of them only.

A FAILURE NEVER STOPS THE SERVER. It is logged, nothing of that file is kept, the
files after it are not tried (they may depend on it), and the next start tries
again. Features that need the file keep failing until then, as they would have
without this runner.

Rules for a listed file: idempotent (safe if it was already applied by hand, as
164 is), and no BEGIN / COMMIT of its own — the runner owns the transaction.

Off switch: RUN_STARTUP_MIGRATIONS=false in the environment or .env.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import asyncpg

log = logging.getLogger(__name__)

DB_DIR = Path(__file__).resolve().parent

#: Applied in this order. Append only; never reorder or remove an entry.
STARTUP_MIGRATIONS: tuple[str, ...] = (
    # 28 Dec 2026: stock_take / upload for the cold storage report upload,
    # granted to inventory_manager (and admin, for the permission matrix).
    "164_stock_take_cold_report_upload.sql",
    # 29 Dec 2026: reverse the hand-posted Stock Take issues that duplicate a
    # floor requisition issue, logged in stocktake_duplicate_issue_fix.
    # Preview first: scripts/preview_duplicate_issue_fix.py.
    "165_stock_take_duplicate_issue_reversal.sql",
    # 29 Dec 2026: the Projections module: the projection table, the
    # projections.{view,create,edit,delete} permissions and the `projections` role.
    "166_projections.sql",
    # 30 Dec 2026: process orders against a projection: production_plan_line_v2.
    # projection_id and plan_line_so_link (what a projection line holds on each
    # SO row once Link SO has run).
    "167_projection_process_orders.sql",
)

#: Taken inside each file's transaction: one worker at a time. 'MIGR'.
LOCK_KEY = 0x4D494752

#: Bounds once the lock is held, so a busy table cannot hang the boot.
LOCK_TIMEOUT = "10s"
STATEMENT_TIMEOUT = "120s"

TRACKING_SQL = """
CREATE TABLE IF NOT EXISTS startup_migration (
    filename    TEXT PRIMARY KEY,
    checksum    TEXT NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    duration_ms INTEGER NOT NULL
)
"""

#: A file that opens or ends its own transaction would commit half-way through
#: the runner's, before the record is written.
_OWN_TRANSACTION = re.compile(r"^\s*(BEGIN|START\s+TRANSACTION|COMMIT|ROLLBACK)\s*;",
                              re.IGNORECASE | re.MULTILINE)


@dataclass
class Outcome:
    applied: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    failed: str | None = None
    error: str | None = None
    not_tried: list[str] = field(default_factory=list)
    disabled: bool = False

    def as_dict(self) -> dict:
        return {"applied": self.applied, "already_applied": self.already,
                "changed_since_applied": self.changed, "failed": self.failed,
                "error": self.error, "not_tried": self.not_tried, "disabled": self.disabled}


def checksum(sql: str) -> str:
    # Line endings normalised: a Windows checkout must not read as a changed file.
    return hashlib.sha256(sql.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def read_file(name: str, db_dir: Path = DB_DIR) -> str:
    path = db_dir / name
    if path.parent != db_dir or not path.is_file():
        raise FileNotFoundError(f"{name} is not a file in {db_dir}")
    sql = path.read_text(encoding="utf-8")
    if _OWN_TRANSACTION.search(sql):
        raise ValueError(f"{name} has its own BEGIN / COMMIT; the runner owns the transaction")
    return sql


async def _apply_one(conn: asyncpg.Connection, name: str, sql: str, digest: str) -> str:
    """'applied', 'already' or 'changed'. Raises on any failure, with nothing kept."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", LOCK_KEY)
        await conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        await conn.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
        recorded = await conn.fetchval(
            "SELECT checksum FROM startup_migration WHERE filename = $1", name)
        if recorded is not None:
            return "already" if recorded == digest else "changed"
        started = time.monotonic()
        await conn.execute(sql)
        await conn.execute(
            "INSERT INTO startup_migration (filename, checksum, duration_ms) VALUES ($1, $2, $3)",
            name, digest, int((time.monotonic() - started) * 1000))
        return "applied"


async def run_startup_migrations(pool: asyncpg.Pool, *, enabled: bool = True,
                                 files: Sequence[str] = STARTUP_MIGRATIONS,
                                 db_dir: Path = DB_DIR) -> Outcome:
    """Apply what is listed and not yet recorded. Never raises; see the module docstring."""
    out = Outcome()
    if not enabled:
        out.disabled = True
        log.info("Startup migrations: off (RUN_STARTUP_MIGRATIONS=false)")
        return out
    current = None
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                # Two workers creating the table at once collide in pg_type.
                await conn.execute("SELECT pg_advisory_xact_lock($1)", LOCK_KEY)
                await conn.execute(TRACKING_SQL)
            for name in files:
                current = name
                sql = read_file(name, db_dir)
                result = await _apply_one(conn, name, sql, checksum(sql))
                if result == "applied":
                    out.applied.append(name)
                    log.info("Startup migration applied: %s", name)
                elif result == "already":
                    out.already.append(name)
                else:
                    out.changed.append(name)
                    log.warning("Startup migration %s changed after it was applied; NOT run again. "
                                "Put the change in a new file.", name)
            current = None
    except Exception as exc:  # noqa: BLE001 - a failed migration must not stop the server
        out.failed = current or "(tracking table)"
        out.error = f"{type(exc).__name__}: {exc}"
        names = list(files)
        out.not_tried = names[names.index(current) + 1:] if current in names else names
        log.exception("Startup migration FAILED: %s; nothing of it was kept, %s not tried, "
                      "next start tries again", out.failed, out.not_tried or "nothing else")
        return out
    log.info("Startup migrations: %d applied, %d already applied, %d changed since applied",
             len(out.applied), len(out.already), len(out.changed))
    return out
