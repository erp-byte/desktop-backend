"""app/db/startup_migrations.py against a scripted pool.

The fake keeps what a file's transaction wrote only when the transaction ends
cleanly, so "applied and recorded, or neither" is what is being checked. The SQL
itself is run against the local copy separately (rolled back), not here.
"""
from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import asyncpg
import pytest

from app.db import startup_migrations as SM


class _Tx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        self.conn.pending = []
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            for kind, value in self.conn.pending:
                if kind == "record":
                    self.conn.records[value[0]] = value[1]
                else:
                    self.conn.ran.append(value)
        self.conn.pending = []
        return False


class FakeConn:
    def __init__(self, *, records=None, fail_on=None, tracking_error=None):
        self.records = dict(records or {})
        self.fail_on, self.tracking_error = fail_on, tracking_error
        self.ran: list[str] = []          # migration SQL kept (committed)
        self.pending: list = []
        self.locks = 0

    def transaction(self):
        return _Tx(self)

    async def execute(self, sql, *args):
        s = " ".join(sql.split())
        if s.startswith("SELECT pg_advisory_xact_lock"):
            assert args == (SM.LOCK_KEY,)
            self.locks += 1
        elif s.startswith("SET LOCAL"):
            pass
        elif s.startswith("CREATE TABLE IF NOT EXISTS startup_migration"):
            if self.tracking_error:
                raise self.tracking_error
        elif s.startswith("INSERT INTO startup_migration"):
            self.pending.append(("record", (args[0], args[1])))
        else:
            if self.fail_on and self.fail_on in s:
                raise asyncpg.UndefinedTableError(f'relation "{self.fail_on}" does not exist')
            self.pending.append(("sql", s))
        return "OK"

    async def fetchval(self, sql, *args):
        assert sql.startswith("SELECT checksum FROM startup_migration")
        return self.records.get(args[0])


class FakePool:
    def __init__(self, conn):
        self.conn, self.acquired = conn, 0

    def acquire(self):
        pool = self

        class _Acq:
            async def __aenter__(self):
                pool.acquired += 1
                return pool.conn

            async def __aexit__(self, *exc):
                return False
        return _Acq()


@pytest.fixture
def db_dir(tmp_path: Path) -> Path:
    (tmp_path / "201_a.sql").write_text("INSERT INTO a VALUES (1);\n", encoding="utf-8")
    (tmp_path / "202_b.sql").write_text("INSERT INTO b VALUES (2);\n", encoding="utf-8")
    (tmp_path / "203_c.sql").write_text("INSERT INTO c VALUES (3);\n", encoding="utf-8")
    return tmp_path


FILES = ("201_a.sql", "202_b.sql", "203_c.sql")


def _run(conn, db_dir, files=FILES, **kw):
    return asyncio.run(SM.run_startup_migrations(FakePool(conn), files=files, db_dir=db_dir, **kw))


def _digest(db_dir, name):
    return SM.checksum((db_dir / name).read_text(encoding="utf-8"))


def test_pending_files_run_in_order_and_are_recorded(db_dir):
    conn = FakeConn()
    out = _run(conn, db_dir)
    assert out.applied == list(FILES) and out.failed is None
    assert conn.ran == ["INSERT INTO a VALUES (1);", "INSERT INTO b VALUES (2);", "INSERT INTO c VALUES (3);"]
    assert conn.records == {n: _digest(db_dir, n) for n in FILES}
    # One lock for the tracking table, then one per file.
    assert conn.locks == 1 + len(FILES)


def test_the_next_start_runs_nothing(db_dir):
    conn = FakeConn()
    _run(conn, db_dir)
    conn.ran.clear()
    out = _run(conn, db_dir)
    assert out.applied == [] and out.already == list(FILES)
    assert conn.ran == []


def test_a_failure_keeps_nothing_of_that_file_and_stops_there(db_dir):
    conn = FakeConn(fail_on="INSERT INTO b")
    out = _run(conn, db_dir)            # never raises
    assert out.applied == ["201_a.sql"]
    assert out.failed == "202_b.sql" and "UndefinedTableError" in out.error
    assert out.not_tried == ["203_c.sql"]
    assert list(conn.records) == ["201_a.sql"]
    assert conn.ran == ["INSERT INTO a VALUES (1);"]


def test_the_next_start_retries_the_failed_file(db_dir):
    conn = FakeConn(fail_on="INSERT INTO b")
    _run(conn, db_dir)
    conn.fail_on = None
    out = _run(conn, db_dir)
    assert out.already == ["201_a.sql"] and out.applied == ["202_b.sql", "203_c.sql"]


def test_a_file_changed_after_it_was_applied_is_not_run_again(db_dir):
    conn = FakeConn(records={"201_a.sql": "an older checksum"})
    out = _run(conn, db_dir)
    assert out.changed == ["201_a.sql"] and out.applied == ["202_b.sql", "203_c.sql"]
    assert "INSERT INTO a VALUES (1);" not in conn.ran
    assert conn.records["201_a.sql"] == "an older checksum"


def test_switched_off_it_does_not_touch_the_database(db_dir):
    conn = FakeConn()
    pool = FakePool(conn)
    out = asyncio.run(SM.run_startup_migrations(pool, enabled=False, files=FILES, db_dir=db_dir))
    assert out.disabled and pool.acquired == 0


def test_a_file_with_its_own_commit_is_refused_before_anything_runs(db_dir):
    (db_dir / "202_b.sql").write_text("BEGIN;\nINSERT INTO b VALUES (2);\nCOMMIT;\n", encoding="utf-8")
    conn = FakeConn()
    out = _run(conn, db_dir)
    assert out.applied == ["201_a.sql"] and out.failed == "202_b.sql"
    assert "own BEGIN / COMMIT" in out.error
    assert "INSERT INTO b VALUES (2);" not in " ".join(conn.ran)


def test_plpgsql_blocks_are_not_mistaken_for_a_transaction(db_dir):
    (db_dir / "202_b.sql").write_text(
        "DO $$\nBEGIN\n  IF true THEN\n    PERFORM 1;\n  END IF;\nEND;\n$$;\n", encoding="utf-8")
    out = _run(FakeConn(), db_dir)
    assert out.failed is None and "202_b.sql" in out.applied


def test_a_missing_file_fails_that_entry(db_dir):
    out = _run(FakeConn(), db_dir, files=("201_a.sql", "299_missing.sql"))
    assert out.applied == ["201_a.sql"] and out.failed == "299_missing.sql"


def test_no_tracking_table_means_nothing_is_tried(db_dir):
    conn = FakeConn(tracking_error=asyncpg.InsufficientPrivilegeError("permission denied for schema public"))
    out = _run(conn, db_dir)
    assert out.failed == "(tracking table)" and out.not_tried == list(FILES)
    assert conn.ran == []


def test_windows_line_endings_do_not_read_as_a_change():
    assert SM.checksum("a;\r\nb;\r\n") == SM.checksum("a;\nb;\n")


# ── the real list ───────────────────────────────────────────────────────────

def test_every_listed_file_exists_and_leaves_the_transaction_to_the_runner():
    assert "164_stock_take_cold_report_upload.sql" in SM.STARTUP_MIGRATIONS
    assert len(set(SM.STARTUP_MIGRATIONS)) == len(SM.STARTUP_MIGRATIONS)
    for name in SM.STARTUP_MIGRATIONS:
        SM.read_file(name)          # raises if missing or it has BEGIN / COMMIT


def test_the_server_runs_them_after_the_db_is_up_and_before_reading_it():
    from app import main
    src = inspect.getsource(main.lifespan)
    assert src.index("_wait_for_db(pool)") < src.index("run_startup_migrations(") \
        < src.index("load_master_items(pool)")
    assert "enabled=settings.RUN_STARTUP_MIGRATIONS" in src
