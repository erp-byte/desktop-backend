"""refresh_receiving_status leaves an IMS entry copied with no PO alone.

scratch/ims_boxes_to_erp.py --no-po copies IMS entries that have no ERP PO onto
a PO of their own with status 'NO PO'. Every box change recomputes a PO's
status from its lines; for these that would turn 'NO PO' into 'fully received'
and lose the mark, so the refresh skips them.

Runs only when PO_TEST_PG_URL names a throwaway database (it creates and drops
a schema of its own); skipped otherwise.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from app.modules.purchase.services import receipt_match

PG_URL = os.environ.get("PO_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="PO_TEST_PG_URL not set")

SCHEMA_NAME = "po_no_po_status"
SCHEMA = """
CREATE TABLE po_header (transaction_no TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE po_line (transaction_no TEXT, line_number INT, sku_name TEXT, particulars TEXT,
    pack_count NUMERIC, po_weight NUMERIC, PRIMARY KEY (transaction_no, line_number));
CREATE TABLE po_box (box_id TEXT PRIMARY KEY, transaction_no TEXT, line_number INT,
    net_weight NUMERIC, gross_weight NUMERIC, count INT);
"""


def _run(statuses: dict[str, str]) -> dict[str, str]:
    """Each PO: one line ordering 10 kg and one 10 kg box; refresh each, return
    the stored statuses."""
    async def go():
        import asyncpg
        c = await asyncpg.connect(PG_URL)
        try:
            await c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE; CREATE SCHEMA {SCHEMA_NAME}; "
                            f"SET search_path = {SCHEMA_NAME}")
            await c.execute(SCHEMA)
            for txn, status in statuses.items():
                await c.execute("INSERT INTO po_header VALUES ($1, $2)", txn, status)
                await c.execute("INSERT INTO po_line VALUES ($1, 1, 'Raisins', 'Raisins', NULL, 10)", txn)
                await c.execute("INSERT INTO po_box VALUES ($1, $2, 1, 10, 10.5, NULL)", f"{txn}-1", txn)
                await receipt_match.refresh_receiving_status(c, txn)
            return dict(await c.fetch("SELECT transaction_no, status FROM po_header"))
        finally:
            await c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_NAME} CASCADE")
            await c.close()
    return asyncio.run(go())


def test_a_po_gets_its_receiving_status():
    assert _run({"TR-1": "pending"}) == {"TR-1": "fully received"}


def test_a_no_po_entry_keeps_its_status():
    assert _run({"NOPO-CFPL-TR-1": receipt_match.NO_PO_STATUS}) == {"NOPO-CFPL-TR-1": "NO PO"}
