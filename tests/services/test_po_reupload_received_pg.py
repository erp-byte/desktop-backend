"""Uploading a PO again after boxes were received against it (POST /api/v1/po/commit,
update_only / upsert), against a real Postgres.

The lines used to be deleted and inserted again, which po_box and po_section
refuse once anything is received. The received lines now stay: same line number,
so their boxes stay on the article they were received for.

Runs only when PO_TEST_PG_URL names a throwaway database (it creates and drops
a schema of its own, with the tables of app/db/po_schema.sql); skipped otherwise.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from app.modules.purchase.services import po_commit

PG_URL = os.environ.get("PO_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "po_reupload"
DB = Path(__file__).resolve().parents[2] / "app" / "db"

# The live po_box also has the direct link to po_line from before sections.
EXTRA = """
ALTER TABLE po_header ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS supplier_id TEXT, ADD COLUMN IF NOT EXISTS consignee_address TEXT;
ALTER TABLE po_box ADD CONSTRAINT po_box_transaction_no_line_number_fkey
    FOREIGN KEY (transaction_no, line_number) REFERENCES po_line(transaction_no, line_number);
INSERT INTO po_header (transaction_no, entity, po_number, vendor_supplier_name)
VALUES ('TR-1', 'cfpl', 'PO-1', 'Jagdish Trading Co');
"""


async def _pool():
    import asyncpg
    return await asyncpg.create_pool(PG_URL, min_size=1, max_size=2,
                                     server_settings={"search_path": SCHEMA_NAME})


def _run(fn):
    async def go():
        pool = await _pool()
        try:
            return await fn(pool)
        finally:
            await pool.close()
    return asyncio.run(go())


def _exec(*sqls):
    async def go(pool):
        for sql in sqls:
            await pool.execute(sql)
    _run(go)


@pytest.fixture(autouse=True)
def db():
    _exec(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE; CREATE SCHEMA {SCHEMA_NAME}",
          (DB / "po_schema.sql").read_text(encoding="utf-8"), EXTRA)
    yield
    _exec(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE")


def _stored(*lines):
    """PO-1's lines as an earlier upload left them: (article, kg, rate)."""
    for n, (sku, kg, rate) in enumerate(lines, 1):
        _exec("INSERT INTO po_line (transaction_no, line_number, sku_name, pack_count, po_weight, rate) "
              f"VALUES ('TR-1', {n}, '{sku}', {kg}, {kg}, {rate})")


def _received(line: int, kg: float | None = None):
    """A section on the line, with one box of `kg` (None: its box was deleted)."""
    _exec(f"INSERT INTO po_section (transaction_no, line_number, section_number) VALUES ('TR-1', {line}, 1)")
    if kg is not None:
        _exec("INSERT INTO po_box (box_id, transaction_no, line_number, section_number, box_number, net_weight) "
              f"VALUES ('box-{line}', 'TR-1', {line}, 1, 1, {kg})")


def _upload(*lines, mode="upsert", **header) -> dict:
    """Commit PO-1 with these (article, kg, rate) lines, numbered as the parser does."""
    po = {"header": {"po_number": "PO-1", "vendor_supplier_name": "Jagdish Trading Co", **header},
          "lines": [{"line_number": n, "sku_name": sku, "pack_count": kg, "po_weight": kg, "rate": rate}
                    for n, (sku, kg, rate) in enumerate(lines, 1)]}
    return _run(lambda pool: po_commit.commit(pool, entity="cfpl", mode=mode, pos=[po],
                                              actor_user_id="u1", actor_role="purchase_manager"))


def _lines() -> list[tuple]:
    rows = _run(lambda pool: pool.fetch(
        "SELECT line_number, sku_name, pack_count, rate FROM po_line ORDER BY line_number"))
    return [(r["line_number"], r["sku_name"], float(r["pack_count"]), float(r["rate"])) for r in rows]


def _boxes() -> dict:
    """box id -> the article it stands against."""
    rows = _run(lambda pool: pool.fetch(
        "SELECT b.box_id, l.sku_name, l.pack_count FROM po_box b JOIN po_line l USING (transaction_no, line_number)"))
    return {r["box_id"]: (r["sku_name"], float(r["pack_count"])) for r in rows}


def _header() -> dict:
    return dict(_run(lambda pool: pool.fetchrow("SELECT * FROM po_header WHERE transaction_no = 'TR-1'")))


@pytest.mark.parametrize("mode", ["update_only", "upsert"])
def test_a_received_po_uploads_again_unchanged(mode):
    _stored(("Pumpkin Seed", 50, 10), ("Almonds", 20, 5))
    _received(1, 50)
    out = _upload(("Pumpkin Seed", 50, 10), ("Almonds", 20, 5), mode=mode)
    assert out["errors"] == [] and out["updated"] == ["TR-1"]
    assert _lines() == [(1, "Pumpkin Seed", 50, 10), (2, "Almonds", 20, 5)]
    assert _boxes() == {"box-1": ("Pumpkin Seed", 50)}


def test_a_changed_quantity_and_rate_reach_the_received_line():
    _stored(("Chia", 150, 1.3), ("Sunflower", 150, 1.3))
    _received(2, 150)
    assert _upload(("Chia", 150, 1.3), ("Sunflower", 152, 1.4))["errors"] == []
    assert _lines() == [(1, "Chia", 150, 1.3), (2, "Sunflower", 152, 1.4)]


def test_the_header_is_updated_too():
    _stored(("Chia", 150, 1.3))
    _received(1, 150)
    _upload(("Chia", 150, 1.3), narration="Urgent", total_amount=195)
    assert (_header()["narration"], float(_header()["total_amount"])) == ("Urgent", 195)


def test_what_stores_filled_in_on_the_line_stays():
    _stored(("Chia", 150, 1.3))
    _received(1, 150)
    _exec("UPDATE po_line SET carton_weight = 0.8")
    _upload(("Chia", 160, 1.3))
    row = _run(lambda pool: pool.fetchrow("SELECT carton_weight, pack_count FROM po_line"))
    assert (float(row["carton_weight"]), float(row["pack_count"])) == (0.8, 160)


def test_the_article_is_the_same_whatever_its_case_and_spacing():
    _stored(("Pumpkin  Seed", 50, 10))
    _received(1, 50)
    assert _upload(("PUMPKIN SEED ", 55, 10))["errors"] == []
    assert len(_lines()) == 1 and _boxes()["box-1"][1] == 55


def test_lines_in_another_order_keep_their_boxes():
    _stored(("Chia", 150, 1.3), ("Sunflower", 75, 1.3))
    _received(1, 150)
    assert _upload(("Sunflower", 75, 1.3), ("Chia", 150, 1.3))["errors"] == []
    assert _boxes() == {"box-1": ("Chia", 150)}


def test_an_added_line_gets_a_number_of_its_own():
    _stored(("Chia", 150, 1.3), ("Sunflower", 75, 1.3))
    _received(2, 75)
    assert _upload(("Chia", 150, 1.3), ("Flax", 10, 2), ("Sunflower", 75, 1.3))["errors"] == []
    assert _lines() == [(1, "Chia", 150, 1.3), (2, "Sunflower", 75, 1.3), (3, "Flax", 10, 2)]


def test_a_line_no_longer_ordered_and_not_received_goes():
    _stored(("Chia", 150, 1.3), ("Sunflower", 75, 1.3))
    _received(1, 150)
    assert _upload(("Chia", 150, 1.3))["errors"] == []
    assert _lines() == [(1, "Chia", 150, 1.3)]


def test_a_number_that_went_is_not_given_to_another_article():
    # COA and NCR records name the line by its number.
    _stored(("Chia", 150, 1.3), ("Sunflower", 75, 1.3))
    _received(1, 150)
    assert _upload(("Chia", 150, 1.3), ("Flax", 10, 2))["errors"] == []
    assert _lines() == [(1, "Chia", 150, 1.3), (3, "Flax", 10, 2)]


def test_a_line_whose_boxes_were_all_deleted_can_go():
    _stored(("Chia", 150, 1.3), ("Sunflower", 75, 1.3))
    _received(1, 150)
    _received(2)
    assert _upload(("Chia", 150, 1.3))["errors"] == []
    assert _lines() == [(1, "Chia", 150, 1.3)]


def test_a_received_article_missing_from_the_file_leaves_the_po_as_it_was():
    _stored(("Chia", 150, 1.3), ("Sunflower", 75, 1.3))
    _received(2, 75)
    out = _upload(("Chia", 160, 1.3), ("Flax", 10, 2), narration="Changed")
    assert out["updated"] == []
    reason = out["errors"][0]["reason"]
    assert "Sunflower" in reason and "1 box" in reason and "Chia" not in reason
    assert "constraint" not in reason
    assert _lines() == [(1, "Chia", 150, 1.3), (2, "Sunflower", 75, 1.3)]
    assert _header()["narration"] is None


# ── The same article on two lines ───────────────────────────────────────────

def test_two_lines_of_one_article_pair_by_quantity_and_rate():
    _stored(("Pasting Work", 100, 5.7), ("Pasting Work", 50, 5.7))
    _received(2, 50)
    assert _upload(("Pasting Work", 50, 5.7), ("Pasting Work", 120, 5.7))["errors"] == []
    assert _boxes() == {"box-2": ("Pasting Work", 50)}
    assert _lines() == [(1, "Pasting Work", 120, 5.7), (2, "Pasting Work", 50, 5.7)]


def test_two_lines_of_one_article_pair_by_position_when_both_changed():
    _stored(("Cartons", 10, 4), ("Cartons", 20, 4))
    _received(1, 10)
    _received(2, 20)
    assert _upload(("Cartons", 11, 4), ("Cartons", 22, 4))["errors"] == []
    assert _boxes() == {"box-1": ("Cartons", 11), "box-2": ("Cartons", 22)}


def test_of_two_lines_of_one_article_the_received_one_stays():
    _stored(("Cartons", 10, 4), ("Cartons", 20, 4))
    _received(2, 20)
    assert _upload(("Cartons", 30, 4))["errors"] == []
    assert _lines() == [(2, "Cartons", 30, 4)]


# ── Receiving status ────────────────────────────────────────────────────────

def test_the_receiving_status_follows_the_new_quantity():
    _stored(("Chia", 100, 1.3))
    _received(1, 100)
    _exec("UPDATE po_header SET status = 'fully received'")
    _upload(("Chia", 200, 1.3))
    assert _header()["status"] == "partially received"
    _upload(("Chia", 100, 1.3))
    assert _header()["status"] == "fully received"


# ── Nothing received yet: as before ─────────────────────────────────────────

def test_a_po_with_nothing_received_takes_the_files_lines_and_numbers():
    _stored(("Chia", 150, 1.3), ("Sunflower", 75, 1.3))
    _exec("UPDATE po_header SET status = 'pending'")
    assert _upload(("Flax", 10, 2), ("Chia", 150, 1.3))["errors"] == []
    assert _lines() == [(1, "Flax", 10, 2), (2, "Chia", 150, 1.3)]
    assert _header()["status"] == "pending"


def test_create_only_still_skips_a_po_already_there():
    _stored(("Chia", 150, 1.3))
    _received(1, 150)
    out = _upload(("Chia", 999, 1.3), mode="create_only")
    assert out["skipped_duplicates"] == ["TR-1"] and _lines() == [(1, "Chia", 150, 1.3)]
