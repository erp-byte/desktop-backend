"""Migration 160 (planner + production_head get the carton label master).
Static checks of the file; the SQL is applied by the user, never by tests.

Run:  PYTHONPATH=. python -m pytest tests/services/test_carton_labels_role_grant_migration.py
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SQL_160 = ROOT / "app" / "db" / "160_carton_labels_planner_production_head.sql"
ROUTER = ROOT / "app" / "modules" / "production" / "router_carton_labels.py"


def _body() -> str:
    """The statements, without comment lines, whitespace collapsed."""
    lines = [l for l in SQL_160.read_text(encoding="utf-8").splitlines()
             if not l.strip().startswith("--")]
    return re.sub(r"\s+", " ", "\n".join(lines)).strip()


def test_it_only_adds_role_grants():
    body = _body()
    assert body.startswith("INSERT INTO auth_role_permission (role_id, permission_id)")
    assert body.count("INSERT INTO") == 1
    for word in ("DELETE", "UPDATE", "DROP", "ALTER", "TRUNCATE"):
        assert word not in body, word


def test_it_grants_the_two_roles_and_nobody_else():
    body = _body()
    assert "WHERE r.role_name IN ('planner', 'production_head')" in body
    assert body.count("role_name") == 1


def test_it_grants_the_three_master_actions_at_sub_module_level():
    body = _body()
    assert "p.module = 'production'" in body
    assert "p.sub_module = 'carton_labels'" in body
    assert "p.sub_sub_module IS NULL" in body
    assert "p.action IN ('view', 'create', 'update')" in body


def test_the_actions_are_the_ones_the_master_endpoints_check():
    """Every carton_labels action the router gates on is granted, so neither
    role meets a 403 inside the section."""
    router = ROUTER.read_text(encoding="utf-8")
    gated = set(re.findall(
        r'require_permission\("production", "carton_labels", action="(\w+)"\)', router))
    assert gated == {"view", "create", "update"}


def test_it_is_safe_to_run_again_and_leaves_the_transaction_to_the_runner():
    body = _body()
    assert body.endswith("ON CONFLICT DO NOTHING;")
    assert "BEGIN" not in body and "COMMIT" not in body
