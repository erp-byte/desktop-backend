"""Migration 167 (process orders against projections: production_plan_line_v2.
projection_id and plan_line_so_link). Static checks of the file; the server
applies it at start, never a test."""
from __future__ import annotations

import re
from pathlib import Path

from app.db import startup_migrations as SM

ROOT = Path(__file__).resolve().parents[2]
NAME = "167_projection_process_orders.sql"
SQL = ROOT / "app" / "db" / NAME


def _body() -> str:
    lines = [l for l in SQL.read_text(encoding="utf-8").splitlines()
             if not l.strip().startswith("--")]
    return re.sub(r"\s+", " ", "\n".join(lines))


def test_listed_last_after_166():
    names = SM.STARTUP_MIGRATIONS
    assert NAME in names
    assert names.index(NAME) == names.index("166_projections.sql") + 1
    assert names[-1] == NAME


def test_no_transaction_statements():
    body = _body().upper()
    assert not re.search(r"\bBEGIN\s*;", body) and not re.search(r"\bCOMMIT\s*;", body)


def test_adds_projection_id_with_fk():
    body = _body()
    assert "ADD COLUMN IF NOT EXISTS projection_id BIGINT" in body
    assert "REFERENCES public.projection(projection_id)" in body
    assert "CREATE INDEX IF NOT EXISTS ix_plan_line_projection" in body


def test_link_table_columns_and_key():
    body = _body()
    assert "CREATE TABLE IF NOT EXISTS public.plan_line_so_link (" in body
    table = body.split("CREATE TABLE IF NOT EXISTS public.plan_line_so_link (", 1)[1].split(");", 1)[0]
    for col in ("plan_line_id", "so_fulfillment_id", "qty_kg", "qty_units", "linked_by",
                "linked_by_user_id", "linked_at"):
        assert re.search(rf"\b{col}\b", table), col
    assert "PRIMARY KEY (plan_line_id, so_fulfillment_id)" in table
    assert "ON DELETE CASCADE" in table
    assert "REFERENCES public.so_fulfillment_v2(so_fulfillment_id)" in table
    assert "CREATE INDEX IF NOT EXISTS ix_plan_line_so_link_fid" in body


def test_parses_with_pglast():
    import pglast
    pglast.parse_sql(SQL.read_text(encoding="utf-8"))
