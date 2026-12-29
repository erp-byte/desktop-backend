"""165_stock_take_duplicate_issue_reversal.sql: reverse hand issues that duplicate
a floor requisition issue.

The SQL itself was run on a copy of the live database (data to 24 Dec 2026)
through the startup runner, inside a transaction that was rolled back: it
reversed exactly the three duplicates found by hand (ANJEER 1*2 210 kg,
HAZELNUT KERNAL 80 kg, PISTA KERNEL 160 kg at W202 Store), wrote the day's
ADJUSTMENT rows, and a second run changed nothing. These tests pin what must not
drift without a database.
"""
from __future__ import annotations

import inspect
import re

from app.db import startup_migrations as SM
from app.modules.stock_take.services import transactions_service as T

NAME = "165_stock_take_duplicate_issue_reversal.sql"


def _sql() -> str:
    return SM.read_file(NAME)          # also the runner's own checks: exists, no BEGIN/COMMIT


def _flat(s: str) -> str:
    return " ".join(s.split())


def test_listed_after_164():
    assert SM.STARTUP_MIGRATIONS.index(NAME) == SM.STARTUP_MIGRATIONS.index(
        "164_stock_take_cold_report_upload.sql") + 1


def test_write_back_matches_the_apps_upsert():
    """The ON CONFLICT target has to match uq_nse_adjustment_day exactly, or the
    insert fails; write_back_entry's is the one known to match."""
    src = inspect.getsource(T.write_back_entry)
    want = _flat(re.search(r"(ON CONFLICT \(\(\(.*?WHERE source_kind = 'ADJUSTMENT')", src, re.S).group(1))
    assert want.startswith("ON CONFLICT (((created_at AT TIME ZONE 'Asia/Kolkata')::date)")
    assert want in _flat(_sql())


def test_reversal_rows_only_and_the_hand_entry_is_kept():
    sql = _flat(_sql())
    assert "DELETE FROM stocktake_transactions" not in sql
    assert "UPDATE stocktake_transactions" not in sql
    ins = re.search(r"INSERT INTO stocktake_transactions \((.*?)\) VALUES \((.*?)\) RETURNING", sql)
    cols = [c.strip() for c in ins.group(1).split(",")]
    assert set(cols) <= set(T._INSERT_COLS)
    assert "'ADDITION'" in ins.group(2) and "m.txn_id, TRUE" in ins.group(2)


def test_only_hand_issues_are_candidates():
    sql = _flat(_sql())
    assert "t.reason NOT ILIKE 'issued on floor requisition%'" in sql
    assert "t.reason NOT ILIKE 'material in%'" in sql
    assert "NOT t.is_reversal" in sql
    assert "interval '36 hours'" in sql
    assert "* 1.05" in sql            # no more kg than the requisition issues, 5% leeway
