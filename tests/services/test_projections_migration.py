"""Migration 166 (the projection table, the `projections` permissions and role).
Static checks of the file; the server applies it at start, never a test."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.db import startup_migrations as SM

ROOT = Path(__file__).resolve().parents[2]
NAME = "166_projections.sql"
SQL = ROOT / "app" / "db" / NAME
ROUTER = ROOT / "app" / "modules" / "projections" / "router.py"
SERVICE = ROOT / "app" / "modules" / "projections" / "services" / "projection_service.py"

ACTIONS = ("view", "create", "edit", "delete")


def _body() -> str:
    """The statements, without comment lines, whitespace collapsed."""
    lines = [l for l in SQL.read_text(encoding="utf-8").splitlines()
             if not l.strip().startswith("--")]
    return re.sub(r"\s+", " ", "\n".join(lines))


def test_the_server_applies_it_at_start():
    assert NAME in SM.STARTUP_MIGRATIONS
    # Append only: it goes right after the file listed before it.
    names = SM.STARTUP_MIGRATIONS
    assert names.index(NAME) == names.index("165_stock_take_duplicate_issue_reversal.sql") + 1


def test_it_leaves_the_transaction_to_the_runner():
    body = _body().upper()
    assert not re.search(r"\bBEGIN\s*;", body) and not re.search(r"\bCOMMIT\s*;", body)


def test_the_table_has_every_column_the_service_reads_and_writes():
    body = _body()
    assert "CREATE TABLE IF NOT EXISTS public.projection (" in body
    service = SERVICE.read_text(encoding="utf-8")
    cols = re.search(r'COLS = """(.*?)"""', service, re.S).group(1)
    wanted = {c.strip() for c in cols.split(",")} | {
        "created_by_user_id", "updated_by_user_id", "deleted_at", "deleted_by",
        "deleted_by_user_id"}
    table = body.split("CREATE TABLE IF NOT EXISTS public.projection (", 1)[1].split(");", 1)[0]
    for col in wanted:
        assert re.search(rf"\b{col}\b", table), col


def test_the_id_is_eight_digits_and_the_amounts_are_checked():
    body = _body()
    assert "projection_id BETWEEN 10000000 AND 99999999" in body
    assert "quantity_kg > 0" in body
    assert "value_inr >= 0" in body


def test_the_four_actions_are_exactly_what_the_router_gates_on():
    router = ROUTER.read_text(encoding="utf-8")
    assert 'require_permission("projections", action=action)' in router
    gated = set(re.findall(r'Depends\(_perm\("([a-z]+)"\)\)', router))
    assert gated == set(ACTIONS), gated
    body = _body()
    for action in ACTIONS:
        assert f"('projections', '{action}'," in body, action


def test_the_role_and_admins_get_all_four_and_rows_are_not_duplicated():
    body = _body()
    assert "ON CONFLICT" not in body
    assert ("INSERT INTO auth_role (role_name, description, is_admin) SELECT 'projections',"
            in body)
    grants = [b for b in body.split("INSERT INTO ")[1:] if b.startswith("auth_role_permission")]
    assert len(grants) == 1
    assert "r.role_name = 'projections' OR r.is_admin" in grants[0]
    assert "p.action IN ('view', 'create', 'edit', 'delete')" in grants[0]
    # the role, the permissions, the grants
    assert body.count("WHERE NOT EXISTS") + body.count("AND NOT EXISTS") == 3


def test_it_is_valid_postgresql():
    pglast = pytest.importorskip("pglast")
    statements = pglast.parse_sql(SQL.read_text(encoding="utf-8"))
    assert len(statements) == 5  # table, index, permissions, role, grants
