"""Carton label master — /api/v1/production/carton-labels (migration 143).

Same approach as test_bom_router.py (whose client fixture this file imports):
the real app and the real permission gate, the token round trip faked one level
down, and a connection fake that records SQL and answers from canned rows.

What matters here:
  * the job-card read resolves DMart from every Avenue Supermarts spelling and
    finds the article by its NORMALISED name, and says why when there is no
    sticker (other customer / article not set up) instead of 404ing;
  * a DMart-brand row cannot exist without an MRP, an imported row without the
    importer block and a valid EAN-13 — the sticker would print blanks;
  * PATCH writes only what was sent, and updated_by comes from the token;
  * the migration seeds exactly the 16 BarTender articles with valid data and
    grants the new permissions to admin only.

Run:  PYTHONPATH=. python -m pytest tests/services/test_carton_labels.py
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.modules.production.services import carton_label_service as svc
from tests.services.test_bom_router import _session, client_with  # noqa: F401 - fixture

try:
    import pglast
except ImportError:  # pragma: no cover
    pglast = None

requires_pglast = pytest.mark.skipif(pglast is None, reason="pglast optional")

BASE = "/api/v1/production/carton-labels"
MIGRATION = Path(__file__).parents[2] / "app" / "db" / "143_carton_label_master.sql"
NOW = datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)

PUMPKIN = {
    "label_id": 3, "customer_key": "dmart",
    "fg_sku_name": "Healthy Choice Roasted Pumpkin Seeds 100 g",
    "label_format": "dmart_brand",
    "name_on_label": "HEALTHY CHOICE ROASTED PUMPKIN SEEDS - 100 g",
    "pack_size_g": Decimal("100.00"), "packets_per_carton": 50,
    "mrp": Decimal("150.00"), "shelf_life_months": 9,
    "importer_name": None, "importer_address": None, "importer_fssai": None,
    "country_of_origin": None, "ean_code": None, "is_active": True,
    "created_at": NOW, "updated_at": NOW, "updated_by": "migration 143",
}

BLUEBERRY = {
    **PUMPKIN, "label_id": 13, "fg_sku_name": "Dried Blueberry 100gm",
    "label_format": "imported", "name_on_label": "DRIED BLUEBERRY",
    "packets_per_carton": 24, "mrp": None,
    "importer_name": "Tajir Pvt. Ltd,",
    "importer_address": "Adie Mansion,1st Floor ,334 Maulana Shaukat Ali\nRoad,Greater Mumbai 400007,Maharashtra",
    "importer_fssai": "10012022000597", "country_of_origin": "USA",
    "ean_code": "8906064917464",
}


def _jc(customer, article="Healthy Choice Roasted Pumpkin Seeds 100 g", jc_id=91839840):
    return {"job_card_id": jc_id, "job_card_number": "JC-91839840", "fg_sku_name": article,
            "customer_name": customer, "entity": "cfpl", "floor": "Dmart Packing", "output_kind": "FG"}


class Conn:
    """Answers the service's statements by the table they name; records all."""

    def __init__(self, *, jc=None, label=None, existing=None, clash=None,
                 current=None, labels=(), missing=()):
        self.jc = jc
        self.label = label
        self.existing = existing
        self.clash = clash
        self.current = current
        self.labels = list(labels)
        self.missing = list(missing)
        self.calls: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if "plan_line_so_link" in sql:      # projection_orders wait probe: not waiting
            return None
        if "FROM job_card_v2" in sql:
            return self.jc
        if sql.startswith("INSERT INTO carton_label_master"):
            cols = re.search(r"\(([^)]*)\) VALUES", sql).group(1).split(", ")
            return {**PUMPKIN, **dict(zip(cols, args)), "label_id": 99}
        if sql.startswith("UPDATE carton_label_master"):
            sets = re.search(r"SET (.*) WHERE", sql).group(1).split(", ")
            row = dict(self.current)
            for s in sets:
                m = re.match(r"(\w+) = \$(\d+)", s)
                if m:
                    row[m.group(1)] = args[int(m.group(2)) - 1]
            return row
        if "FOR UPDATE" in sql:
            return self.current
        if "label_id <> $3" in sql:
            return self.clash
        if "SELECT label_id FROM carton_label_master" in sql:
            return self.existing
        if "FROM carton_label_master" in sql:
            # The job-card lookup is by customer key: the customer's own row
            # first, then the article's 'candor' row (migration 152).
            if self.label is not None and args and args[0] != self.label.get("customer_key", args[0]):
                return None
            return self.label
        return None

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if "WITH seen AS" in sql:
            return [{"norm": m.lower(), "name": m} for m in self.missing]
        if "FROM carton_label_master" in sql:
            return self.labels
        return []

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return None

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "OK"

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(_s):
                conn.calls.append(("BEGIN", ()))

            async def __aexit__(_s, *exc):
                conn.calls.append(("COMMIT" if exc[0] is None else "ROLLBACK", ()))
                return False
        return _Tx()

    def sql_of(self, *needles):
        return [c for c in self.calls if all(n in c[0] for n in needles)]


# ── Registration + gate ──────────────────────────────────────────────────────
@pytest.mark.parametrize("path, method", [
    (BASE, "GET"), (BASE, "POST"), (f"{BASE}/{{label_id}}", "PATCH"),
    (f"{BASE}/job-card/{{job_card_id}}", "GET"),
])
def test_routes_are_registered(path, method):
    assert any(getattr(r, "path", None) == path and method in r.methods for r in app.routes)


@pytest.mark.parametrize("path", [BASE, f"{BASE}/job-card/1"])
def test_requires_authentication(path):
    assert TestClient(app).get(path).status_code in (401, 403)


def test_master_list_is_gated_on_carton_labels_view(client_with, monkeypatch):
    import app.modules.auth.services.permission_service as perm_svc
    seen = []

    async def _deny(conn, role_ids, is_admin, module, sub, subsub, action, **kw):
        seen.append((module, sub, action))
        return False

    monkeypatch.setattr(perm_svc, "check_permission", _deny)
    conn = Conn(labels=[PUMPKIN])
    res = client_with(conn, _session(is_admin=False)).get(BASE)
    assert res.status_code == 403
    assert seen == [("production", "carton_labels", "view")]
    assert conn.sql_of("carton_label_master") == []


def test_job_card_read_is_gated_on_job_cards_view_not_the_master(client_with, monkeypatch):
    import app.modules.auth.services.permission_service as perm_svc
    seen = []

    async def _allow(conn, role_ids, is_admin, module, sub, subsub, action, **kw):
        seen.append((module, sub, action))
        return True

    monkeypatch.setattr(perm_svc, "check_permission", _allow)
    res = client_with(Conn(jc=_jc("Avenue Supermarts Limited ( Indore)"), label=PUMPKIN),
                      _session(is_admin=False)).get(f"{BASE}/job-card/91839840")
    assert res.status_code == 200
    assert seen == [("production", "job_cards", "view")]


# ── Job-card read ────────────────────────────────────────────────────────────
def test_job_card_read_returns_the_dmart_label(client_with):
    conn = Conn(jc=_jc("Avenue Supermarts Ltd. ( DC HYD )"), label=PUMPKIN)
    body = client_with(conn).get(f"{BASE}/job-card/91839840").json()
    assert body["customer_key"] == "dmart"
    assert body["reason"] is None
    assert body["label"]["mrp"] == 150.0 and body["label"]["packets_per_carton"] == 50
    assert body["label"]["name_on_label"] == "HEALTHY CHOICE ROASTED PUMPKIN SEEDS - 100 g"


def test_job_card_read_matches_the_article_by_its_normalised_name(client_with):
    conn = Conn(jc=_jc("Avenue Supermarts Limited (Dc Antariksh )",
                       article="Healthy Choice  Roasted Pumpkin Seeds 100 g "),
                label=PUMPKIN)
    client_with(conn).get(f"{BASE}/job-card/91839840")
    (sql, args), = conn.sql_of("FROM carton_label_master")
    assert "lower(fg_sku_name) = lower($2)" in sql and "is_active" in sql
    assert args == ("dmart", "Healthy Choice Roasted Pumpkin Seeds 100 g")


def test_job_card_read_for_another_customer_has_no_label_and_says_why(client_with):
    conn = Conn(jc=_jc("Nature's Basket Limited (Howrah)"), label=PUMPKIN)
    body = client_with(conn).get(f"{BASE}/job-card/91839840").json()
    assert body["customer_key"] is None and body["label"] is None
    assert body["reason"] == "no_format_for_customer"
    # The only lookup is for an own-label ('candor') row of the article.
    assert [c[1][0] for c in conn.sql_of("FROM carton_label_master")] == ["candor"]


def test_job_card_read_for_an_article_not_set_up(client_with):
    conn = Conn(jc=_jc("Avenue Supermarts Limited ( Haryana 9841 )",
                       article="Premia Cashew Salted 100 Gm"), label=None)
    body = client_with(conn).get(f"{BASE}/job-card/91839840").json()
    assert body["customer_key"] == "dmart"
    assert body["label"] is None and body["reason"] == "article_not_set_up"


def test_job_card_read_404s_for_an_unknown_card(client_with):
    res = client_with(Conn(jc=None)).get(f"{BASE}/job-card/1")
    assert res.status_code == 404
    assert res.json()["error"] == "not_found"


@pytest.mark.parametrize("name", [
    "Avenue Supermarts Limited ( Indore)", "Avenue Supermarts Ltd. ( DC HYD )",
    "Avenue Supermarts Limited ( Dc  Kheda)", "AVENUE SUPERMARTS LTD",
    "Avenue Super Marts Ltd", "D-Mart", "DMart Bhiwandi", "d mart",
])
def test_customer_key_for_dmart_spellings(name):
    assert svc.customer_key_for(name) == "dmart"


@pytest.mark.parametrize("name", [None, "", "Walmart India", "Nature's Basket", "Smart Bazaar",
                                  "Dmartini Foods"])
def test_customer_key_for_others(name):
    assert svc.customer_key_for(name) is None


def test_sql_pattern_uses_postgres_word_boundaries():
    """\\b in a Postgres regex is a backspace; the SQL twin must use \\y."""
    p = svc.CUSTOMERS["dmart"]["sql_pattern"]
    assert r"\b" not in p and r"\y" in p


# ── List ─────────────────────────────────────────────────────────────────────
def test_list_returns_labels_and_articles_still_to_set_up(client_with):
    conn = Conn(labels=[PUMPKIN, BLUEBERRY], missing=["Premia Cashew Salted 100 Gm"])
    body = client_with(conn).get(BASE).json()
    assert [r["label_id"] for r in body["labels"]] == [3, 13]
    assert body["missing_articles"] == ["Premia Cashew Salted 100 Gm"]
    (sql, args), = conn.sql_of("WITH seen AS")
    assert args[1] == "dmart" and r"\y" in args[0]


def test_list_rejects_an_unknown_customer(client_with):
    res = client_with(Conn()).get(f"{BASE}?customer_key=bigbasket")
    assert res.status_code == 400
    assert res.json()["error"] == "unknown_customer"


# ── Create ───────────────────────────────────────────────────────────────────
NEW_BRAND = {
    "fg_sku_name": "  Premia Cashew Salted 100 Gm ", "label_format": "dmart_brand",
    "name_on_label": "PREMIA CASHEW SALTED - 100 g", "pack_size_g": 100,
    "packets_per_carton": 50, "mrp": 199, "shelf_life_months": 9,
}


def test_create_writes_a_normalised_row_with_the_actor_from_the_token(client_with):
    conn = Conn(existing=None)
    res = client_with(conn).post(BASE, json={**NEW_BRAND, "updated_by": "spoofed"})
    assert res.status_code == 201, res.text
    (sql, args), = conn.sql_of("INSERT INTO carton_label_master")
    cols = re.search(r"\(([^)]*)\) VALUES", sql).group(1).split(", ")
    row = dict(zip(cols, args))
    assert row["fg_sku_name"] == "Premia Cashew Salted 100 Gm"
    assert row["customer_key"] == "dmart"
    assert row["updated_by"] == "Asha Planner"
    assert row["mrp"] == Decimal("199")


def test_create_saves_a_dmart_brand_row_without_mrp(client_with):
    """The MRP is optional on every layout (22 Dec 2026, migration 162): the row
    saves with no MRP, and its sticker prints without the MRP line."""
    conn = Conn(existing=None)
    res = client_with(conn).post(BASE, json={**NEW_BRAND, "mrp": None})
    assert res.status_code == 201, res.text
    (sql, args), = conn.sql_of("INSERT INTO carton_label_master")
    cols = re.search(r"\(([^)]*)\) VALUES", sql).group(1).split(", ")
    row = dict(zip(cols, args))
    assert row["label_format"] == "dmart_brand" and row["mrp"] is None


def test_a_dmart_brand_save_without_mrp_before_migration_162_says_so_instead_of_500(client_with):
    """A database still carrying 143's check refuses the row; the answer names
    the migration to run."""
    import asyncpg

    class Old(Conn):
        async def fetchrow(self, sql, *args):
            if sql.startswith("INSERT INTO carton_label_master"):
                e = asyncpg.CheckViolationError("new row violates check constraint")
                e.constraint_name = "ck_carton_label_mrp_brand"
                raise e
            return await super().fetchrow(sql, *args)

    res = client_with(Old(existing=None)).post(BASE, json={**NEW_BRAND, "mrp": None})
    assert res.status_code == 503
    assert res.json()["error"] == "master_not_installed" and "162" in res.json()["message"]


def test_an_mrp_that_is_given_must_still_be_more_than_0(client_with):
    conn = Conn(existing=None)
    res = client_with(conn).post(BASE, json={**NEW_BRAND, "mrp": 0})
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_number" and res.json()["details"]["field"] == "mrp"
    assert conn.sql_of("INSERT") == []


@pytest.mark.parametrize("missing", ["importer_name", "importer_address", "importer_fssai", "ean_code"])
def test_create_refuses_an_imported_row_missing_its_importer_block(client_with, missing):
    body = {k: v for k, v in BLUEBERRY.items()
            if k in svc._WRITABLE and k != missing}
    body["fg_sku_name"] = "Dried Blueberry 250gm"
    body["pack_size_g"] = 250
    res = client_with(Conn()).post(BASE, json=body)
    assert res.status_code == 400
    assert res.json()["details"]["field"] == missing


def test_create_refuses_a_bad_ean_check_digit(client_with):
    body = {k: v for k, v in BLUEBERRY.items() if k in svc._WRITABLE}
    body.update(fg_sku_name="Dried Blueberry 250gm", pack_size_g=250, ean_code="8906064917465")
    res = client_with(Conn()).post(BASE, json=body)
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_ean"


def test_create_refuses_an_article_that_already_has_a_row(client_with):
    conn = Conn(existing={"label_id": 3})
    res = client_with(conn).post(BASE, json=NEW_BRAND)
    assert res.status_code == 409
    assert res.json()["details"]["label_id"] == 3
    assert conn.sql_of("INSERT") == []


# ── Patch ────────────────────────────────────────────────────────────────────
def test_patch_sets_only_the_fields_sent(client_with):
    conn = Conn(current=PUMPKIN)
    res = client_with(conn).patch(f"{BASE}/3", json={"mrp": 160})
    assert res.status_code == 200, res.text
    (sql, args), = conn.sql_of("UPDATE carton_label_master")
    assert "mrp = $2" in sql and "updated_by = $3" in sql
    for col in ("fg_sku_name", "label_format", "packets_per_carton", "shelf_life_months"):
        assert f"{col} =" not in sql
    assert args == (3, Decimal("160"), "Asha Planner")
    assert res.json()["label"]["mrp"] == 160.0


def test_patch_can_clear_the_mrp_of_a_dmart_brand_row(client_with):
    conn = Conn(current=PUMPKIN)
    res = client_with(conn).patch(f"{BASE}/3", json={"mrp": None})
    assert res.status_code == 200, res.text
    (sql, args), = conn.sql_of("UPDATE carton_label_master")
    assert "mrp = $2" in sql
    assert args[:2] == (3, None)


def test_patch_can_retire_a_row(client_with):
    conn = Conn(current=PUMPKIN)
    res = client_with(conn).patch(f"{BASE}/3", json={"is_active": False})
    assert res.status_code == 200
    (sql, args), = conn.sql_of("UPDATE carton_label_master")
    assert "is_active = $2" in sql and args[1] is False


def test_patch_rename_onto_another_article_is_a_conflict(client_with):
    conn = Conn(current=PUMPKIN, clash={"label_id": 4})
    res = client_with(conn).patch(f"{BASE}/3", json={"fg_sku_name": "Healthy Choice Roasted Pumpkin Seeds 200 g"})
    assert res.status_code == 409
    assert conn.sql_of("UPDATE carton_label_master") == []


def test_patch_404s_for_an_unknown_row(client_with):
    res = client_with(Conn(current=None)).patch(f"{BASE}/77", json={"mrp": 10})
    assert res.status_code == 404


# ── Migration ────────────────────────────────────────────────────────────────
def _seed_rows():
    sql = MIGRATION.read_text(encoding="utf-8")
    block = sql.split("FROM (VALUES", 2)[2].split(") AS v(", 1)[0]
    return re.findall(r"\(\s*'([^']+)',\s*'(dmart_brand|imported)',\s*'([^']+)',\s*(\d+)(?:::numeric)?,"
                       r"\s*(\d+),\s*(NULL|[\d.]+)(?:::numeric)?,\s*(\d+),(.*?)\)(?=,\s*\n|\s*\n\s*\) AS)",
                       block + "\n  ) AS", re.S)


def test_migration_seeds_the_16_bartender_articles():
    rows = _seed_rows()
    assert len(rows) == 16
    names = {r[0] for r in rows}
    assert "Healthy Choice Roasted Pumpkin Seeds 100 g" in names
    assert "Sliced American Cranberry 200gm" in names
    for name, fmt, _label, pack, packets, mrp, months, _rest in rows:
        assert months in ("6", "9")
        if fmt == "dmart_brand":
            # 143 still has ck_carton_label_mrp_brand when it seeds (162 drops it).
            assert mrp != "NULL", f"{name}: migration 143 cannot seed a DMart-brand row without an MRP"
            assert packets == "50"


def test_migration_seed_eans_are_valid():
    eans = re.findall(r"'(\d{13})'\)", MIGRATION.read_text(encoding="utf-8"))
    assert sorted(eans) == sorted(["8906064917464", "8906064917501", "8906064915019", "8906064917747"])
    assert all(svc.ean13_valid(e) for e in eans)


def test_migration_grants_the_new_permissions_to_admin_only():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert set(re.findall(r"r\.role_name\s*=\s*'([^']+)'", sql)) == {"admin"}
    assert "IN ('view', 'create', 'update')" in sql
    assert "NOT EXISTS" in sql and "IS NOT DISTINCT FROM" in sql


@requires_pglast
def test_migration_is_valid_postgres():
    stmts = pglast.parse_sql(MIGRATION.read_text(encoding="utf-8"))
    # BEGIN, CREATE TABLE, CREATE INDEX, ALTER sfg_box, catalog, grants, seed, COMMIT
    assert len(stmts) == 8


@requires_pglast
def test_service_sql_is_valid_postgres():
    sqls = [
        f"SELECT {svc._COLUMNS} FROM carton_label_master WHERE customer_key = $1 AND is_active",
        "SELECT 1 FROM t WHERE " + svc._NORM_SQL.format(col="s.name") + " = 'x'",
    ]
    for s in sqls:
        pglast.parse_sql(s.replace("$1", "'dmart'"))


def test_ean13_check_digit():
    assert svc.ean13_valid("8906064917464")
    assert not svc.ean13_valid("8906064917460")
    assert not svc.ean13_valid("890606491746")
    assert not svc.ean13_valid("89060649174a4")


def test_job_card_read_before_migration_143_says_so_instead_of_500(client_with):
    import asyncpg

    class NoTable(Conn):
        async def fetchrow(self, sql, *args):
            if "FROM carton_label_master" in sql:
                self.calls.append((sql, args))
                raise asyncpg.UndefinedTableError('relation "carton_label_master" does not exist')
            return await super().fetchrow(sql, *args)

    res = client_with(NoTable(jc=_jc("Avenue Supermarts Limited (Jaipur)"))).get(f"{BASE}/job-card/34362692")
    assert res.status_code == 200
    body = res.json()
    assert body["customer_key"] == "dmart" and body["label"] is None
    assert body["reason"] == "master_not_installed"


def test_master_list_before_migration_143_is_a_503_naming_it(client_with):
    import asyncpg

    class NoTable(Conn):
        async def fetch(self, sql, *args):
            raise asyncpg.UndefinedTableError('relation "carton_label_master" does not exist')

    res = client_with(NoTable()).get(BASE)
    assert res.status_code == 503
    assert res.json()["error"] == "master_not_installed"
    assert "143" in res.json()["message"]


# ── Cartons: one box per sticker, each with its own QR ───────────────────────
CARTONS = f"{BASE}/job-card/91839840/cartons"


class CartonConn(Conn):
    """Adds the minting statements: the job card read (with deleted_at), the
    two advisory locks, the per-card counter and the sfg_box inserts."""

    def __init__(self, *, last=0, **kw):
        super().__init__(**kw)
        self.last = last
        self.depth = 0
        self.inserted: list[tuple] = []

    def is_in_transaction(self):
        return self.depth > 0

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(_s):
                conn.depth += 1
                conn.calls.append(("BEGIN", ()))

            async def __aexit__(_s, *exc):
                conn.depth -= 1
                conn.calls.append(("COMMIT" if exc[0] is None else "ROLLBACK", ()))
                return False
        return _Tx()

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        if "MAX(CAST(split_part(carton_id" in sql:
            return self.last
        if sql.lstrip().startswith("INSERT INTO sfg_box"):
            self.inserted.append(args)
            return args[0]
        return None

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if "item_type = 'fg'" in sql:
            return [{"box_id": "12345678-3", "batch_code": "B SB28K60150", "units": 50,
                     "net_weight": Decimal("5.000"), "packed_on": __import__("datetime").date(2026, 11, 28),
                     "status": "PRINTED", "created_at": NOW, "created_by": "Asha Planner"}]
        return await super().fetch(sql, *args)


PRINT_BODY = {"count": 3, "packets": 50, "batch_no": "  B  SB28K60150 ", "packed_on": "2026-11-28"}


def test_print_mints_one_fg_box_per_carton_from_the_card_counter(client_with):
    conn = CartonConn(jc=_jc("Avenue Supermarts Limited (Jaipur)"), label=PUMPKIN, last=7)
    res = client_with(conn).post(CARTONS, json=PRINT_BODY)
    assert res.status_code == 201, res.text
    body = res.json()
    assert [c["carton_no"] for c in body["cartons"]] == [8, 9, 10]
    assert all(re.fullmatch(r"\d{1,8}-(8|9|10)", c["box_id"]) for c in body["cartons"])
    assert len(conn.inserted) == 3
    (sql, _), = [c for c in conn.calls if c[0].lstrip().startswith("INSERT INTO sfg_box")][:1]
    assert "'fg'" in sql and "'PRINTED'" in sql and "packed_on" in sql
    args = conn.inserted[0]
    # carton_id, jc, jc no, article(sfg_code=fg_sku_name), entity, floor, bucket, batch, net, units, actor, packed_on
    assert args[3] == "Healthy Choice Roasted Pumpkin Seeds 100 g"
    assert args[6] == "Packing" and args[7] == "B SB28K60150"
    assert args[8] == Decimal("5.000") and args[9] == 50
    assert args[10] == "Asha Planner"
    assert str(args[11]) == "2026-11-28"
    assert body["label"]["mrp"] == 150.0 and body["packed_on"] == "2026-11-28"


def test_print_takes_the_box_print_locks_before_reading_the_counter(client_with):
    conn = CartonConn(jc=_jc("Avenue Supermarts Limited (Jaipur)"), label=PUMPKIN)
    client_with(conn).post(CARTONS, json=PRINT_BODY)
    sqls = [c[0] for c in conn.calls]
    lock1 = next(i for i, s in enumerate(sqls) if "jc_box_print:" in s)
    lock2 = next(i for i, s in enumerate(sqls) if s.strip() == "SELECT pg_advisory_xact_lock($1)")
    counter = next(i for i, s in enumerate(sqls) if "MAX(CAST(split_part(carton_id" in s)
    assert lock1 < counter and lock2 < counter


@pytest.mark.parametrize("jc, label, code", [
    ({**_jc("Avenue Supermarts Limited (Jaipur)"), "output_kind": "SFG"}, PUMPKIN, "not_packing_card"),
    (_jc("Nature's Basket Limited (Howrah)"), PUMPKIN, "no_format_for_customer"),
    (_jc("Avenue Supermarts Limited (Jaipur)", article="Premia Cashew Salted 100 Gm"), None, "article_not_set_up"),
])
def test_print_refuses_cards_that_cannot_have_a_carton_sticker(client_with, jc, label, code):
    conn = CartonConn(jc=jc, label=label)
    res = client_with(conn).post(CARTONS, json=PRINT_BODY)
    assert res.status_code == 400
    assert res.json()["error"] == code
    assert conn.inserted == []


@pytest.mark.parametrize("patch, code", [
    ({"count": 0}, "bad_count"), ({"count": 501}, "bad_count"),
    ({"packets": 0}, "bad_packets"), ({"batch_no": "  "}, "batch_required"),
    ({"batch_no": "X" * 41}, "batch_too_long"), ({"packed_on": "2026-02-30"}, "bad_date"),
])
def test_print_refuses_bad_input_and_mints_nothing(client_with, patch, code):
    conn = CartonConn(jc=_jc("Avenue Supermarts Limited (Jaipur)"), label=PUMPKIN)
    res = client_with(conn).post(CARTONS, json={**PRINT_BODY, **patch})
    assert res.status_code == 400, res.text
    assert res.json()["error"] == code
    assert conn.inserted == []


def test_print_404s_for_an_unknown_card(client_with):
    res = client_with(CartonConn(jc=None)).post(CARTONS, json=PRINT_BODY)
    assert res.status_code == 404


def test_print_is_gated_on_box_printing_create(client_with, monkeypatch):
    import app.modules.auth.services.permission_service as perm_svc
    seen = []

    async def _deny(conn, role_ids, is_admin, module, sub, subsub, action, **kw):
        seen.append((module, sub, subsub, action))
        return False

    monkeypatch.setattr(perm_svc, "check_permission", _deny)
    conn = CartonConn(jc=_jc("Avenue Supermarts Limited (Jaipur)"), label=PUMPKIN)
    res = client_with(conn, _session(is_admin=False)).post(CARTONS, json=PRINT_BODY)
    assert res.status_code == 403
    assert seen == [("production", "job_cards", "box_printing", "create")]
    assert conn.inserted == []


def test_list_cartons_for_reprint(client_with):
    body = client_with(CartonConn()).get(CARTONS).json()
    (c,) = body["cartons"]
    assert c["box_id"] == "12345678-3" and c["carton_no"] == 3
    assert c["packed_on"] == "2026-11-28" and c["units"] == 50 and c["net_weight"] == 5.0


def test_migration_adds_packed_on_to_sfg_box():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "ALTER TABLE sfg_box ADD COLUMN IF NOT EXISTS packed_on DATE;" in sql


def test_cartons_on_an_older_143_without_packed_on_is_a_503_saying_rerun(client_with):
    import asyncpg

    class OldSchema(CartonConn):
        async def fetch(self, sql, *args):
            if "item_type = 'fg'" in sql:
                raise asyncpg.UndefinedColumnError('column "packed_on" does not exist')
            return await super().fetch(sql, *args)

    res = client_with(OldSchema()).get(CARTONS)
    assert res.status_code == 503
    assert res.json()["error"] == "master_not_installed"
    assert "143" in res.json()["message"] and "144" in res.json()["message"]


# ── Del Monte (migration 144) ────────────────────────────────────────────────
MIGRATION_144 = Path(__file__).parents[2] / "app" / "db" / "144_carton_label_delmonte.sql"

MEDJOUL = {
    "fg_sku_name": "Del Monte Large Medjoul Dates 500g",
    "label_format": "delmonte",
    "name_on_label": "LARGE\nMEDJOUL DATES 500g",
    "pack_size_g": 500, "packets_per_carton": 16, "shelf_life_months": 6,
    "marketer_name": "Del Monte Foods Private Limited",
    "marketer_address": "Ground Floor, 31, Sarojini Devi Road, Secunderabad - 500003,\nTelangana",
    "marketer_fssai": "10012064000180",
    "packer_name": "Candor Foods Private Limited",
    "packer_address": "W202A, MIDC, TTC Industrial Area, Khairne, Navi Mumbai, Thane,\nMaharashtra - 400710.",
    "packer_fssai": "10016022005363",
    "importer_name": "AAT Impex Private Limited",
    "importer_address": "BLOCK NO. 981/002, NAVAGAM ROAD, BAREJA, Ahmedabad\nMunicipal Corporation, Ahmedabad, Gujarat - 382425",
    "importer_fssai": "10723999000275",
    "country_of_origin": "ISRAEL",
    "storage_text": "Store under refrigeration at 2–4 °C.\nFor extended shelf-life can be stored at −18 °C",
    "ean_code": "7290104570551",
}
DM_ROW = {**PUMPKIN, **MEDJOUL, "label_id": 40, "customer_key": "delmonte", "mrp": None,
          "pack_size_g": Decimal("500.00")}
for _k in ("marketer_name", "marketer_address", "marketer_fssai", "packer_name",
           "packer_address", "packer_fssai", "storage_text"):
    PUMPKIN.setdefault(_k, None)
    BLUEBERRY.setdefault(_k, None)


@pytest.mark.parametrize("name", ["DEL MONTE FOODS PRIVATE LIMITED", "Del Monte Foods Pvt Ltd",
                                  "Delmonte Foods", "del-monte"])
def test_customer_key_for_del_monte_spellings(name):
    assert svc.customer_key_for(name) == "delmonte"


@pytest.mark.parametrize("name", ["Del Montessori School", "Monte Carlo Foods", "Delhi Mart"])
def test_customer_key_for_near_misses_is_not_del_monte(name):
    assert svc.customer_key_for(name) != "delmonte"


def test_del_monte_sql_pattern_uses_postgres_word_boundaries():
    p = svc.CUSTOMERS["delmonte"]["sql_pattern"]
    assert r"\b" not in p and r"\y" in p


def test_create_a_del_monte_row_keeps_every_block_and_its_lines(client_with):
    conn = Conn(existing=None)
    res = client_with(conn).post(f"{BASE}?customer_key=delmonte", json=MEDJOUL)
    assert res.status_code == 201, res.text
    (sql, args), = conn.sql_of("INSERT INTO carton_label_master")
    cols = re.search(r"\(([^)]*)\) VALUES", sql).group(1).split(", ")
    row = dict(zip(cols, args))
    assert row["customer_key"] == "delmonte" and row["label_format"] == "delmonte"
    assert row["name_on_label"] == "LARGE\nMEDJOUL DATES 500g"
    assert row["marketer_address"].count("\n") == 1 and row["packer_fssai"] == "10016022005363"
    assert row["storage_text"].startswith("Store under refrigeration")


@pytest.mark.parametrize("customer, fmt", [("dmart", "delmonte"), ("delmonte", "dmart_brand"), ("delmonte", "imported")])
def test_a_customer_only_takes_its_own_layouts(client_with, customer, fmt):
    body = {**MEDJOUL, "label_format": fmt, "mrp": 100}
    res = client_with(Conn()).post(f"{BASE}?customer_key={customer}", json=body)
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_format"


@pytest.mark.parametrize("missing", ["marketer_name", "marketer_address", "marketer_fssai",
                                     "packer_name", "packer_address", "packer_fssai", "ean_code"])
def test_del_monte_row_needs_its_marketer_packer_and_ean(client_with, missing):
    res = client_with(Conn()).post(f"{BASE}?customer_key=delmonte", json={**MEDJOUL, missing: None})
    assert res.status_code == 400
    assert res.json()["details"]["field"] == missing


def test_del_monte_importer_block_is_optional_but_whole(client_with):
    none = {**MEDJOUL, "importer_name": None, "importer_address": None, "importer_fssai": None}
    assert client_with(Conn()).post(f"{BASE}?customer_key=delmonte", json=none).status_code == 201
    half = {**MEDJOUL, "importer_fssai": None}
    res = client_with(Conn()).post(f"{BASE}?customer_key=delmonte", json=half)
    assert res.status_code == 400 and res.json()["details"]["field"] == "importer_fssai"


@pytest.mark.parametrize("field", ["name_on_label", "marketer_address", "packer_address", "importer_address", "storage_text"])
def test_del_monte_blocks_fit_two_lines(client_with, field):
    res = client_with(Conn()).post(f"{BASE}?customer_key=delmonte", json={**MEDJOUL, field: "a\nb\nc"})
    assert res.status_code == 400
    assert res.json()["error"] == "too_many_lines" and res.json()["details"]["field"] == field


def test_patch_a_del_monte_row_checks_it_against_del_monte(client_with):
    conn = Conn(current=DM_ROW)
    res = client_with(conn).patch(f"{BASE}/40", json={"storage_text": "Store in a cool, dry place."})
    assert res.status_code == 200, res.text
    res = client_with(Conn(current=DM_ROW)).patch(f"{BASE}/40", json={"label_format": "imported"})
    assert res.status_code == 400 and res.json()["error"] == "invalid_format"


def test_job_card_read_for_del_monte(client_with):
    conn = Conn(jc=_jc("DEL MONTE FOODS PRIVATE LIMITED", article="Del Monte Large Medjoul Dates 500g"), label=DM_ROW)
    body = client_with(conn).get(f"{BASE}/job-card/91839840").json()
    assert body["customer_key"] == "delmonte" and body["customer_label"] == "Del Monte Foods"
    assert body["label"]["packer_name"] == "Candor Foods Private Limited"
    (_, args), = conn.sql_of("FROM carton_label_master")
    assert args[0] == "delmonte"


def test_list_for_del_monte_uses_its_pattern(client_with):
    conn = Conn(labels=[DM_ROW], missing=["Delmonte Prunes 130g [1 Case x 40 unit]"])
    body = client_with(conn).get(f"{BASE}?customer_key=delmonte").json()
    assert body["customer_label"] == "Del Monte Foods"
    (sql, args), = conn.sql_of("WITH seen AS")
    assert args[1] == "delmonte" and "monte" in args[0]


def test_migration_144_widens_both_checks_and_adds_the_blocks():
    sql = MIGRATION_144.read_text(encoding="utf-8")
    for col in ("marketer_name", "marketer_address", "marketer_fssai", "packer_name",
                "packer_address", "packer_fssai", "storage_text"):
        assert f"ADD COLUMN IF NOT EXISTS {col}" in sql
    assert "customer_key IN ('dmart', 'delmonte')" in sql
    assert "label_format IN ('dmart_brand', 'imported', 'delmonte')" in sql
    assert sql.count("DROP CONSTRAINT IF EXISTS") == 2


@requires_pglast
def test_migration_144_is_valid_postgres():
    # BEGIN, ALTER (columns), DROP, ADD, DROP, ADD, COMMIT
    assert len(pglast.parse_sql(MIGRATION_144.read_text(encoding="utf-8"))) == 7


def test_job_card_read_before_migration_144_says_so_instead_of_500(client_with):
    """The reads select 144's columns; a backend deployed before 144 must not
    break DMart's stickers with a 500."""
    import asyncpg

    class NoColumns(Conn):
        async def fetchrow(self, sql, *args):
            if "FROM carton_label_master" in sql:
                raise asyncpg.UndefinedColumnError('column "marketer_name" does not exist')
            return await super().fetchrow(sql, *args)

    res = client_with(NoColumns(jc=_jc("Avenue Supermarts Limited (Jaipur)"))).get(f"{BASE}/job-card/34362692")
    assert res.status_code == 200
    assert res.json()["reason"] == "master_not_installed"


# ── Apollo Healthco (migration 151) ──────────────────────────────────────────
MIGRATION_151 = Path(__file__).parents[2] / "app" / "db" / "151_carton_label_apollo.sql"

ARABIAN = {
    "fg_sku_name": "Apollo Life Arabian Dates 500g",
    "label_format": "apollo",
    "name_on_label": "ARABIAN DATES 500g",
    "pack_size_g": 500, "packets_per_carton": 24, "shelf_life_months": 9,
}
APOLLO_ROW = {**PUMPKIN, **ARABIAN, "label_id": 60, "customer_key": "apollo", "mrp": None,
              "pack_size_g": Decimal("500.00"), "marketer_name": None, "marketer_address": None,
              "marketer_fssai": None, "packer_name": None, "packer_address": None,
              "packer_fssai": None, "storage_text": None}


@pytest.mark.parametrize("name", ["APOLLO HEALTHCO LIMITED", "Apollo Healthco Ltd", "apollo pharmacy"])
def test_customer_key_for_apollo_spellings(name):
    assert svc.customer_key_for(name) == "apollo"


@pytest.mark.parametrize("name", ["Apollonia Traders", "Avenue Supermarts Limited (Pune)", "DEL MONTE FOODS PRIVATE LIMITED"])
def test_customer_key_for_near_misses_is_not_apollo(name):
    assert svc.customer_key_for(name) != "apollo"


def test_apollo_sql_pattern_uses_postgres_word_boundaries():
    p = svc.CUSTOMERS["apollo"]["sql_pattern"]
    assert r"\b" not in p and r"\y" in p


def test_create_an_apollo_row_needs_no_mrp_or_ean(client_with):
    conn = Conn(existing=None)
    res = client_with(conn).post(f"{BASE}?customer_key=apollo", json=ARABIAN)
    assert res.status_code == 201, res.text
    (sql, args), = conn.sql_of("INSERT INTO carton_label_master")
    cols = re.search(r"\(([^)]*)\) VALUES", sql).group(1).split(", ")
    row = dict(zip(cols, args))
    assert row["customer_key"] == "apollo" and row["label_format"] == "apollo"
    assert row["name_on_label"] == "ARABIAN DATES 500g" and row["packets_per_carton"] == 24


def test_the_apollo_name_is_one_line(client_with):
    res = client_with(Conn()).post(f"{BASE}?customer_key=apollo",
                                   json={**ARABIAN, "name_on_label": "ARABIAN DATES\n500g"})
    assert res.status_code == 400
    assert res.json()["error"] == "too_many_lines" and res.json()["details"]["field"] == "name_on_label"


@pytest.mark.parametrize("customer, fmt", [("apollo", "delmonte"), ("apollo", "dmart_brand"),
                                           ("dmart", "apollo"), ("delmonte", "apollo")])
def test_apollo_and_the_others_keep_to_their_own_layouts(client_with, customer, fmt):
    body = {**MEDJOUL, "label_format": fmt, "mrp": 100}
    res = client_with(Conn()).post(f"{BASE}?customer_key={customer}", json=body)
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_format"


def test_job_card_read_for_apollo(client_with):
    conn = Conn(jc=_jc("APOLLO HEALTHCO LIMITED", article="Apollo Life Arabian Dates 500g"), label=APOLLO_ROW)
    body = client_with(conn).get(f"{BASE}/job-card/91839840").json()
    assert body["customer_key"] == "apollo" and body["customer_label"] == "Apollo Healthco"
    assert body["label"]["name_on_label"] == "ARABIAN DATES 500g"
    (_, args), = conn.sql_of("FROM carton_label_master")
    assert args == ("apollo", "Apollo Life Arabian Dates 500g")


def test_an_apollo_save_before_migration_151_says_so_instead_of_500(client_with):
    import asyncpg

    class Old(Conn):
        async def fetchrow(self, sql, *args):
            if sql.startswith("INSERT INTO carton_label_master"):
                e = asyncpg.CheckViolationError("new row violates check constraint")
                e.constraint_name = "ck_carton_label_customer"
                raise e
            return await super().fetchrow(sql, *args)

    res = client_with(Old(existing=None)).post(f"{BASE}?customer_key=apollo", json=ARABIAN)
    assert res.status_code == 503
    assert res.json()["error"] == "master_not_installed" and "151" in res.json()["message"]


def test_migration_151_widens_both_checks_and_seeds_the_arabian_dates():
    sql = MIGRATION_151.read_text(encoding="utf-8")
    assert "customer_key IN ('dmart', 'delmonte', 'apollo')" in sql
    assert "label_format IN ('dmart_brand', 'imported', 'delmonte', 'apollo')" in sql
    assert sql.count("DROP CONSTRAINT IF EXISTS") == 2
    # 500 g x 24 packets, 9 months: the photo's 15/12/2026 prints 14/09/2027.
    assert re.search(r"'Apollo Life Arabian Dates 500g', 'apollo', 'ARABIAN DATES 500g', 500,\s*24, NULL, 9", sql)
    assert "WHERE NOT EXISTS" in sql


@requires_pglast
def test_migration_151_is_valid_postgres():
    # BEGIN, DROP, ADD, DROP, ADD, INSERT, COMMIT
    assert len(pglast.parse_sql(MIGRATION_151.read_text(encoding="utf-8"))) == 7


# ── The label files of 20 Dec 2026 (migration 152) ───────────────────────────
MIGRATION_152 = Path(__file__).parents[2] / "app" / "db" / "152_carton_label_more_formats.sql"
MIGRATION_155 = Path(__file__).parents[2] / "app" / "db" / "155_carton_label_ship_to_importer.sql"

CANDOR_BLOCK = {
    "packer_caption": "PROCESSED & PACKED BY", "packer_name": "Candor Foods Private Limited",
    "packer_address": "W-202A MIDC, TTC Industrial Area, Khairne, Navi Mumbai,\nThane, Maharashtra - 400710.",
    "packer_fssai": "10016022005363",
}
TRENT_BLOCK = {
    "marketer_name": "Trent Hypermarket Pvt. Ltd.",
    "marketer_address": "26th Floor,Vios Tower, New Cuffe Parade,\nWadala, Mumbai, Maharashtra – 400 037.",
    "marketer_fssai": "10017022006910",
}
FABSTA = {
    "fg_sku_name": "FABSTA ALMOND RSTD SAL 100G", "label_format": "trent_mrp",
    "name_on_label": "Almond Roasted Salted 100 g", "pack_size_g": 100, "packets_per_carton": 150,
    "mrp": 155, "shelf_life_months": 4, "article_no": "1455546", "ean_code": "2050007700005",
    "storage_text": "STORE IN A COOL & DRY PLACE.", **CANDOR_BLOCK, **TRENT_BLOCK,
}
EZ_LOOSE = {
    "fg_sku_name": "Ez Kishmish Afghani Loose", "label_format": "trent_loose",
    "name_on_label": "Ez Kishmish Afghani Loose", "pack_size_g": 1000, "packets_per_carton": 10,
    "shelf_life_months": 6, "article_no": "1459053", "ean_code": "2050007707356",
    "country_of_origin": "AFGHANISTAN", **CANDOR_BLOCK,
}
PISTA_ROW = {**PUMPKIN, "label_id": 70, "customer_key": "candor",
             "fg_sku_name": "California Pista Inshell Roasted and Salted", "label_format": "candor_own",
             "name_on_label": "ROASTED AND SALTED CALIFORNIA PISTA", "pack_size_g": Decimal("10000.00"),
             "packets_per_carton": 1, "mrp": None, "shelf_life_months": 6}


@pytest.mark.parametrize("name, key", [
    ("TRENT HYPERMARKET PRIVATE LIMITED", "trent"),
    ("NATCH PRODUCTS AND SERVICES PRIVATE LIMITED", "copack"),
    ("Alpino Health Foods Pvt Ltd", "copack"), ("BAJO FOODS PRIVATE LIMITED", "copack"),
    ("More Retail Private Limited (Bangalore)", "more"), ("Aditya Birla Retail Ltd", "more"),
    ("Handful of Health Private Limited (Maharashtra)", "handful"),
    ("M/S MEDPLUS HEALTH SERVICES LIMITED", "medplus"),
    ("SCOOTSY LOGISTICS PRIVATE LIMITED, HYDERABAD", "scootsy"),
])
def test_customer_key_for_the_new_customers(name, key):
    assert svc.customer_key_for(name) == key


@pytest.mark.parametrize("name", [
    "Candor Foods Pvt Ltd (Internal SO)", "Nature's Basket Limited (Howrah)", "Reliance Retail Limited",
    "Trentino Foods", "Moreish Snacks Retail", "Blink Commerce Private Limited",
])
def test_no_customer_resolves_to_the_own_label_key_or_a_near_miss(name):
    assert svc.customer_key_for(name) is None


def test_every_sql_pattern_uses_postgres_word_boundaries():
    for key, c in svc.CUSTOMERS.items():
        if c["sql_pattern"] is None:
            assert key == svc.OWN_LABEL_KEY and c["pattern"] is None
            continue
        assert r"\b" not in c["sql_pattern"] and r"\y" in c["sql_pattern"], key


def test_every_layout_belongs_to_a_customer_and_the_reverse():
    used = {f for c in svc.CUSTOMERS.values() for f in c["formats"]}
    assert used == set(svc.LABEL_FORMATS)


def test_create_a_trent_mrp_row_keeps_the_article_no_and_blocks(client_with):
    conn = Conn(existing=None)
    res = client_with(conn).post(f"{BASE}?customer_key=trent", json=FABSTA)
    assert res.status_code == 201, res.text
    (sql, args), = conn.sql_of("INSERT INTO carton_label_master")
    row = dict(zip(re.search(r"\(([^)]*)\) VALUES", sql).group(1).split(", "), args))
    assert row["customer_key"] == "trent" and row["label_format"] == "trent_mrp"
    assert row["article_no"] == "1455546" and row["packer_caption"] == "PROCESSED & PACKED BY"
    assert row["mrp"] == Decimal("155") and row["packets_per_carton"] == 150


@pytest.mark.parametrize("missing", ["article_no", "ean_code", "packer_name", "packer_fssai",
                                     "marketer_name", "marketer_address"])
def test_a_trent_mrp_row_needs_what_it_prints(client_with, missing):
    res = client_with(Conn()).post(f"{BASE}?customer_key=trent", json={**FABSTA, missing: None})
    assert res.status_code == 400
    assert res.json()["error"] == "missing_field"
    assert res.json()["details"]["field"] == missing


def test_a_trent_mrp_row_saves_without_an_mrp(client_with):
    """Optional since 22 Dec 2026, like on the DMart-brand layout."""
    conn = Conn(existing=None)
    res = client_with(conn).post(f"{BASE}?customer_key=trent", json={**FABSTA, "mrp": None})
    assert res.status_code == 201, res.text
    (sql, args), = conn.sql_of("INSERT INTO carton_label_master")
    row = dict(zip(re.search(r"\(([^)]*)\) VALUES", sql).group(1).split(", "), args))
    assert row["label_format"] == "trent_mrp" and row["mrp"] is None


@pytest.mark.parametrize("fmt", svc.LABEL_FORMATS)
def test_no_layout_asks_for_an_mrp(fmt):
    assert "mrp" not in [k for k, _ in svc.FORMAT_NEEDS.get(fmt, ("", ()))[1]]


def test_migration_162_only_drops_the_mrp_check():
    sql = (MIGRATION.parent / "162_carton_label_mrp_optional.sql").read_text(encoding="utf-8")
    body = re.sub(r"\s+", " ", "\n".join(
        l for l in sql.splitlines() if not l.strip().startswith("--"))).strip()
    assert body == "ALTER TABLE carton_label_master DROP CONSTRAINT IF EXISTS ck_carton_label_mrp_brand;"


def test_a_trent_loose_row_needs_no_mrp_or_marketer_and_keeps_ingredients(client_with):
    conn = Conn(existing=None)
    body = {**EZ_LOOSE, "ingredients": "Inshell Pistachio (98.0%) & Iodized Salt (2%)"}
    res = client_with(conn).post(f"{BASE}?customer_key=trent", json=body)
    assert res.status_code == 201, res.text
    (sql, args), = conn.sql_of("INSERT INTO carton_label_master")
    row = dict(zip(re.search(r"\(([^)]*)\) VALUES", sql).group(1).split(", "), args))
    assert row["ingredients"] == "Inshell Pistachio (98.0%) & Iodized Salt (2%)"
    assert row["pack_size_g"] == Decimal("1000")


def test_the_handful_item_code_must_be_printable_as_code_128(client_with):
    body = {"fg_sku_name": "Dates Maryam Loose", "label_format": "hoh_loose", "name_on_label": "Dates Maryam Loose",
            "pack_size_g": 1000, "packets_per_carton": 1, "shelf_life_months": 6, **CANDOR_BLOCK,
            "marketer_name": "Handful of Health pvt.ltd.", "marketer_address": "Plot No.A-101",
            "marketer_fssai": "11522998000380"}
    ok = client_with(Conn(existing=None)).post(f"{BASE}?customer_key=handful", json={**body, "article_no": "Y0257"})
    assert ok.status_code == 201, ok.text
    bad = client_with(Conn()).post(f"{BASE}?customer_key=handful", json={**body, "article_no": "Y₹257"})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_code"


@pytest.mark.parametrize("customer, fmt", [
    ("trent", "copack"), ("copack", "trent_mrp"), ("more", "hoh_loose"), ("candor", "trent_loose"),
    ("scootsy", "eatrite"), ("medplus", "noice"), ("dmart", "bulk"), ("apollo", "compact"),
])
def test_the_new_customers_keep_to_their_own_layouts(client_with, customer, fmt):
    res = client_with(Conn()).post(f"{BASE}?customer_key={customer}", json={**FABSTA, "label_format": fmt})
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_format"


@pytest.mark.parametrize("customer", ["dmart", "more", "candor"])
def test_the_four_line_sticker_needs_only_the_basics(client_with, customer):
    body = {"fg_sku_name": "Smoked Almond 100g", "label_format": "compact", "name_on_label": "SMOKED ALMOND 100 g",
            "pack_size_g": 100, "packets_per_carton": 24, "shelf_life_months": 6}
    res = client_with(Conn(existing=None)).post(f"{BASE}?customer_key={customer}", json=body)
    assert res.status_code == 201, res.text


def test_a_card_of_any_customer_falls_back_to_the_own_label_row(client_with):
    conn = Conn(jc=_jc("ALIGN RETAIL TRADES PVT LTD", article="California Pista Inshell Roasted and Salted"),
                label=PISTA_ROW)
    body = client_with(conn).get(f"{BASE}/job-card/91839840").json()
    assert body["reason"] is None and body["customer_key"] == "candor"
    assert body["label"]["label_format"] == "candor_own"
    assert [c[1][0] for c in conn.sql_of("FROM carton_label_master")] == ["candor"]


def test_a_customer_with_its_own_format_also_falls_back_to_the_own_label_row(client_with):
    conn = Conn(jc=_jc("Avenue Supermarts Limited (Jaipur)", article="California Pista Inshell Roasted and Salted"),
                label=PISTA_ROW)
    body = client_with(conn).get(f"{BASE}/job-card/91839840").json()
    assert body["customer_key"] == "candor" and body["label"]["label_id"] == 70
    assert [c[1][0] for c in conn.sql_of("FROM carton_label_master")] == ["dmart", "candor"]


def test_print_on_an_own_label_card_mints_the_cartons(client_with):
    conn = CartonConn(jc=_jc("ALIGN RETAIL TRADES PVT LTD", article="California Pista Inshell Roasted and Salted"),
                      label=PISTA_ROW)
    res = client_with(conn).post(CARTONS, json={**PRINT_BODY, "packets": 1, "count": 2})
    assert res.status_code == 201, res.text
    assert len(conn.inserted) == 2
    assert conn.inserted[0][8] == Decimal("10.000")      # 1 x 10 kg


def test_the_own_label_list_has_no_articles_to_prompt_for(client_with):
    conn = Conn(labels=[PISTA_ROW], missing=["Something"])
    body = client_with(conn).get(f"{BASE}?customer_key=candor").json()
    assert body["missing_articles"] == [] and conn.sql_of("WITH seen AS") == []


def _seed_rows_152():
    sql = MIGRATION_152.read_text(encoding="utf-8")
    keys = set(svc.CUSTOMERS)
    rows = []
    for m in re.finditer(r"^\s+\('([^']+)',\s+'([^']+)'", sql, re.M):
        rows.append(m.group(2) if m.group(1) in keys else m.group(1))
    return sql, rows


def test_migration_152_seeds_63_rows_with_no_article_twice_per_customer():
    sql, rows = _seed_rows_152()
    assert len(rows) == 63
    assert len({r.lower() for r in rows}) == 63
    assert sql.count("WHERE NOT EXISTS") == 4, "every seed insert is re-run safe"


def test_migration_152_seed_eans_are_valid():
    sql, _ = _seed_rows_152()
    eans = re.findall(r"'(\d{13})'", sql)
    assert len(eans) == 20 + 27 + 9
    assert all(svc.ean13_valid(e) for e in eans)


def test_migration_152_names_every_customer_and_layout_the_service_knows():
    sql = MIGRATION_152.read_text(encoding="utf-8")
    customers = re.search(r"CHECK \(customer_key IN \(([^)]*)\)", sql).group(1)
    assert set(re.findall(r"'(\w+)'", customers)) == set(svc.CUSTOMERS)
    # 155 widens the layout CHECK again; 152's is every layout but 155's two.
    formats = re.search(r"CHECK \(label_format IN \(([^)]*)\)", sql).group(1)
    assert set(re.findall(r"'(\w+)'", formats)) == set(svc.LABEL_FORMATS) - {"importer_text", "ship_to"}
    formats = re.search(r"CHECK \(label_format IN \(([^)]*)\)", MIGRATION_155.read_text(encoding="utf-8")).group(1)
    assert set(re.findall(r"'(\w+)'", formats)) == set(svc.LABEL_FORMATS)
    for col in ("article_no", "ingredients", "packer_caption"):
        assert f"ADD COLUMN IF NOT EXISTS {col}" in sql


@requires_pglast
def test_migration_152_is_valid_postgres():
    pglast.parse_sql(MIGRATION_152.read_text(encoding="utf-8"))


# ── The six labels 152 left for the screen (migration 154) ───────────────────
MIGRATION_154 = Path(__file__).parents[2] / "app" / "db" / "154_carton_label_premia_bulk.sql"


def test_migration_154_seeds_six_rows_in_layouts_their_customer_takes():
    sql = MIGRATION_154.read_text(encoding="utf-8")
    rows = re.findall(r"^\s+\('(\w+)',\s+'([^']+)',\s+'(\w+)',\s+'([^']+)',\s+(\d+)", sql, re.M)
    assert len(rows) == 6 and len({(c, fg.lower()) for c, fg, *_ in rows}) == 6
    for customer, _fg, fmt, _name, _pack in rows:
        assert fmt in svc.CUSTOMERS[customer]["formats"]
    assert sql.count("WHERE NOT EXISTS") == 1 and "ALTER TABLE" not in sql


def test_migration_154_rows_pass_the_service_rules():
    sql = MIGRATION_154.read_text(encoding="utf-8")
    assert svc._check_row({"fg_sku_name": "Apricot Kernel", "name_on_label": "APRICOTS NUTS KERNEL",
                           "label_format": "bulk", "pack_size_g": 50000, "packets_per_carton": 1,
                           "shelf_life_months": 24, "packer_name": "Candor Foods Pvt.Ltd.",
                           "packer_address": "Plot No.A-185", "packer_fssai": "11521998000014"}, "candor") is None
    assert "'11521998000014'" in sql
    assert svc._check_row({"fg_sku_name": "Premia Almond Salted 100 Gm", "name_on_label": "SALTED ALMOND 100 g",
                           "label_format": "compact", "pack_size_g": 100, "packets_per_carton": 24,
                           "shelf_life_months": 6}, "dmart") is None


@requires_pglast
def test_migration_154_is_valid_postgres():
    pglast.parse_sql(MIGRATION_154.read_text(encoding="utf-8"))


# ── Ship-to and importer labels (migration 155) ──────────────────────────────
SHIP_TO = {"fg_sku_name": "Almond Bulk 30 Kg", "label_format": "ship_to", "name_on_label": "JINAL VIKAMSEY",
           "pack_size_g": 30000, "packets_per_carton": 1, "shelf_life_months": 12, "article_no": "+919833414990",
           "packer_caption": "Bigbasket.com", "marketer_name": "SUPERMARKET GROCERY SUPPLIES PVT LTD",
           "marketer_address": "8TH FLOOR FAIRWAY BUSINESS\nBENGALURU,KARNATAKA 560071"}
PECAN = {"fg_sku_name": "Pecan Nuts", "label_format": "importer_text", "name_on_label": "HABIT PECAN MAMMOTH HALVES DR",
         "pack_size_g": 10000, "packets_per_carton": 1, "shelf_life_months": 18, "ingredients": "PECAN",
         "country_of_origin": "USA", "marketer_name": "CHASE PECAN LP, TEXAS 76877.",
         "importer_name": "FRUNUTS EXIM LLP", "importer_address": "F59 APMC MARKET NO.1", "importer_fssai": "10018022007196"}


def test_a_ship_to_row_needs_the_company_and_address_but_no_licence(client_with):
    ok = client_with(Conn(existing=None)).post(f"{BASE}?customer_key=candor", json=SHIP_TO)
    assert ok.status_code == 201, ok.text
    for missing in ("marketer_name", "marketer_address"):
        res = client_with(Conn()).post(f"{BASE}?customer_key=candor", json={**SHIP_TO, missing: None})
        assert res.status_code == 400 and res.json()["details"]["field"] == missing


def test_an_importer_label_row_needs_the_importer_block(client_with):
    ok = client_with(Conn(existing=None)).post(f"{BASE}?customer_key=candor", json=PECAN)
    assert ok.status_code == 201, ok.text
    for missing in ("importer_name", "importer_address", "importer_fssai"):
        res = client_with(Conn()).post(f"{BASE}?customer_key=candor", json={**PECAN, missing: None})
        assert res.status_code == 400 and res.json()["details"]["field"] == missing


@pytest.mark.parametrize("customer", ["dmart", "trent", "copack"])
def test_ship_to_and_importer_labels_are_own_label_layouts_only(client_with, customer):
    res = client_with(Conn()).post(f"{BASE}?customer_key={customer}", json=SHIP_TO)
    assert res.status_code == 400 and res.json()["error"] == "invalid_format"


def test_migration_155_seeds_both_rows_under_the_own_label_key():
    sql = MIGRATION_155.read_text(encoding="utf-8")
    assert "'Pecan Nuts', 'importer_text'" in sql and "'Almond Bulk 30 Kg', 'ship_to'" in sql
    assert "SELECT 'candor'" in sql and sql.count("WHERE NOT EXISTS") == 1


@requires_pglast
def test_migration_155_is_valid_postgres():
    pglast.parse_sql(MIGRATION_155.read_text(encoding="utf-8"))
