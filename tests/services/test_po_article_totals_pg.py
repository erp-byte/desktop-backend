"""GET /api/v1/po/article-totals against a real Postgres: the "Article Totals"
sheet of Material In's Direct (all columns) export — one row per article over
the POs the list's filters select, with ordered and received quantities.

Runs only when PO_TEST_PG_URL names a throwaway database (it creates and drops
a schema of its own, with the tables of app/db/po_schema.sql); skipped otherwise.
"""
from __future__ import annotations

import asyncio
import inspect
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.purchase import po_router
from app.modules.purchase.schemas.po_api import PoArticleTotalsResponse

PG_URL = os.environ.get("PO_TEST_PG_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "po_article_totals"
ADMIN = SimpleNamespace(is_admin=True, allowed_warehouses=[], role_ids=[])
DB = Path(__file__).resolve().parents[2] / "app" / "db"

# TR-1  Pumpkin Seed 50 kg (2 boxes, 25 kg + 25 kg, counts 10 + 10), Almonds 10 kg (1 box 4 kg, no count)
# TR-2  "  pumpkin   seed " 30 kg, nothing in — the same article however it is spelled
# TR-3  CDPL, an article with only Tally's particulars: Figs Dried 8 kg
# TR-4  deleted: Almonds 100 kg — never counted
# TR-5  Almonds 10 kg, 15 kg in (over) — over-receipt does not hide TR-1's shortfall
ROWS = """
ALTER TABLE po_header ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS supplier_id TEXT, ADD COLUMN IF NOT EXISTS consignee_address TEXT;
INSERT INTO po_header (transaction_no, entity, po_number) VALUES
    ('TR-1', 'cfpl', 'PO-1'), ('TR-2', 'cfpl', 'PO-2'), ('TR-3', 'cdpl', 'PO-3'),
    ('TR-4', 'cfpl', 'PO-4'), ('TR-5', 'cfpl', 'PO-5');
UPDATE po_header SET deleted_at = now() WHERE transaction_no = 'TR-4';
INSERT INTO po_line (transaction_no, line_number, sku_name, particulars, uom, pack_count, po_weight) VALUES
    ('TR-1', 1, 'Pumpkin Seed', 'PUMPKIN SEEDS 25KG', 'Kgs', 50, 50),
    ('TR-1', 2, 'Almonds', 'ALMOND', 'Kgs', 10, 10),
    ('TR-2', 1, '  pumpkin   seed ', NULL, 'Kgs', 30, 30),
    ('TR-3', 1, NULL, 'Figs Dried', 'Kgs', NULL, 8),
    ('TR-4', 1, 'Almonds', NULL, 'Kgs', 100, 100),
    ('TR-5', 1, 'Almonds', 'Almond Kernels', 'Kgs', NULL, 10);
INSERT INTO po_section (transaction_no, line_number, section_number) VALUES
    ('TR-1', 1, 1), ('TR-1', 2, 1), ('TR-4', 1, 1), ('TR-5', 1, 1);
INSERT INTO po_box (box_id, transaction_no, line_number, section_number, box_number, net_weight, count) VALUES
    ('b1', 'TR-1', 1, 1, 1, 25, 10), ('b2', 'TR-1', 1, 1, 2, 25, 10), ('b3', 'TR-1', 2, 1, 1, 4, NULL),
    ('b4', 'TR-4', 1, 1, 1, 100, NULL), ('b5', 'TR-5', 1, 1, 1, 15, NULL);
"""


async def _pool():
    import asyncpg
    return await asyncpg.create_pool(PG_URL, min_size=1, max_size=2,
                                     server_settings={"search_path": SCHEMA_NAME})


@pytest.fixture
def db(monkeypatch):
    async def run(*sqls):
        pool = await _pool()
        try:
            async with pool.acquire() as c:
                for sql in sqls:
                    await c.execute(sql)
        finally:
            await pool.close()

    asyncio.run(run(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE; CREATE SCHEMA {SCHEMA_NAME}",
                    (DB / "po_schema.sql").read_text(encoding="utf-8"), ROWS))

    async def every_entity(request, user):
        return None

    async def no_hidden_sites(pool, user):
        return []

    monkeypatch.setattr(po_router, "_allowed_entities_for", every_entity)
    monkeypatch.setattr(po_router, "hidden_sites_for", no_hidden_sites)
    yield
    asyncio.run(run(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE"))


def _totals(**query) -> PoArticleTotalsResponse:
    """GET /api/v1/po/article-totals with the endpoint's defaults, validated as
    its response_model validates it."""
    async def go():
        pool = await _pool()
        try:
            args = {name: getattr(p.default, "default", p.default)
                    for name, p in inspect.signature(po_router.get_article_totals).parameters.items()
                    if name not in ("request", "user")}
            args.update(query)
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)))
            return PoArticleTotalsResponse(**await po_router.get_article_totals(request, user=ADMIN, **args))
        finally:
            await pool.close()
    return asyncio.run(go())


def _rows(resp: PoArticleTotalsResponse) -> dict[str, tuple]:
    return {a.article: (a.po_count, a.ordered_weight, a.received_weight, a.pending_weight,
                        a.ordered_count, a.received_count, a.received_boxes) for a in resp.articles}


@needs_pg
def test_one_row_per_article_over_every_live_po(db):
    resp = _totals()
    assert resp.total_pos == 4                                     # TR-4 is deleted
    assert [a.article for a in resp.articles] == ["Almonds", "Figs Dried", "Pumpkin Seed"]
    rows = _rows(resp)
    #                          POs  PO wt  recv  to receive  PO cnt  recv cnt  boxes
    assert rows["Almonds"] == (2, 20.0, 19.0, 6.0, 10.0, None, 2)
    assert rows["Figs Dried"] == (1, 8.0, 0.0, 8.0, None, None, 0)
    assert rows["Pumpkin Seed"] == (2, 80.0, 50.0, 30.0, 80.0, 20, 2)


@needs_pg
def test_an_article_prints_as_its_first_po_spells_it_with_its_uom(db):
    pumpkin = next(a for a in _totals().articles if a.article == "Pumpkin Seed")
    assert pumpkin.uom == "Kgs"


@needs_pg
def test_the_list_filters_choose_the_pos(db):
    assert _rows(_totals(entity="cdpl")) == {"Figs Dried": (1, 8.0, 0.0, 8.0, None, None, 0)}
    # The search box picks POs by an article; the sheet totals those POs' lines.
    resp = _totals(search="almond")
    assert resp.total_pos == 2
    assert _rows(resp) == {"Almonds": (2, 20.0, 19.0, 6.0, 10.0, None, 2),
                           "Pumpkin Seed": (1, 50.0, 50.0, 0.0, 50.0, 20, 2)}


@needs_pg
def test_no_po_means_no_rows(db):
    resp = _totals(search="pistachio")
    assert (resp.total_pos, resp.articles) == (0, [])


def test_the_route_is_matched_before_a_transaction_number():
    """GET /api/v1/po/{transaction_no} would otherwise answer it as PO
    "article-totals"."""
    paths = [getattr(r, "path", "") for r in po_router.router.routes if "GET" in getattr(r, "methods", set())]
    assert paths.index("/api/v1/po/article-totals") < paths.index("/api/v1/po/{transaction_no}")
