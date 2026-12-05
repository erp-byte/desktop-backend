"""An IMS box's copy on an ERP purchase order, found from the IMS sticker.

scratch/ims_boxes_to_erp.py copied the IMS inward and bulk-entry boxes onto the
ERP purchase orders (po_section / po_box), receiving record only. Each copied box
is marked with client_key 'ims:<company>:<inward|bulk>:box:<IMS row id>' and keeps
the IMS box id, which is printed on its sticker, unless another po_box row already
had that id (po_box.box_id is its primary key): then the copy's id is
'ims-<company><i|b>-<IMS row id>'.

An IMS sticker's QR carries the IMS transaction number, not the PO's, so a lookup on
po_box by (box id, transaction) misses the copy. The RM scanners ask this before the
other tables: the IMS row the sticker names, by (box id, transaction), gives the
copy's key, and the copy is read by its primary key.

Read-only. A table or column that is missing (a database without the IMS tables, or
without migration 131's client_key) is left out of the lookup rather than failing it.
"""
from __future__ import annotations

import logging

import asyncpg

from app.modules.production.services.box_identify_service import _columns

logger = logging.getLogger(__name__)

#: (company, kind, IMS box table): what the copy was made from, and the parts of its key.
SOURCES = (
    ("cfpl", "inward", "cfpl_boxes_v2"),
    ("cfpl", "bulk", "cfpl_bulk_entry_boxes"),
    ("cdpl", "inward", "cdpl_boxes_v2"),
    ("cdpl", "bulk", "cdpl_bulk_entry_boxes"),
)

_IMS_NEED = frozenset({"id", "box_id", "transaction_no"})
_PO_NEED = frozenset({"box_id", "transaction_no", "line_number", "client_key"})


def plan(available: dict[str, frozenset[str]]) -> str:
    """The lookup over the IMS tables that exist with the columns it needs, or ""
    when there is nothing to look in. $1 is the sticker's box id, $2 its transaction.

    LIMIT 2: one IMS row has one copy, so a second row means the sticker names two
    IMS rows (the same box id and transaction twice) and the caller refuses it as
    ambiguous instead of picking one."""
    if not _PO_NEED <= (available.get("po_box") or frozenset()):
        return ""
    arms = [
        f"SELECT '{co}'::text AS co, '{kind}'::text AS kind, id::text AS id FROM {table} "
        f"WHERE box_id::text = $1 AND transaction_no::text = $2"
        for co, kind, table in SOURCES
        if _IMS_NEED <= (available.get(table) or frozenset())
    ]
    if not arms:
        return ""
    return (
        "WITH ims AS (" + " UNION ALL ".join(arms) + ") "
        "SELECT b.box_id, b.transaction_no, b.lot_number, b.net_weight, b.gross_weight, b.count, l.sku_name "
        "FROM ims i "
        "JOIN po_box b ON b.box_id IN ($1, 'ims-' || i.co || left(i.kind, 1) || '-' || i.id) "
        "AND b.client_key = 'ims:' || i.co || ':' || i.kind || ':box:' || i.id "
        "LEFT JOIN po_line l ON l.transaction_no = b.transaction_no AND l.line_number = b.line_number "
        "ORDER BY b.transaction_no, b.box_id "
        "LIMIT 2"
    )


async def find_copies(conn, box_id: str | None, transaction_no: str | None) -> list[dict]:
    """The ERP copies of the IMS box this sticker names: [] for none (or a sticker
    with no transaction), one row normally, two when it is ambiguous. Each row has
    box_id, transaction_no (the PO's), lot_number, net_weight, gross_weight, count
    and sku_name (the PO line's article)."""
    box_id = (box_id or "").strip()
    tx = (transaction_no or "").strip()
    if not box_id or not tx:
        return []
    available = {t: await _columns(conn, t) for t in ("po_box", *(s[2] for s in SOURCES))}
    sql = plan(available)
    if not sql:
        return []
    try:
        return [dict(r) for r in await conn.fetch(sql, box_id, tx)]
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError):
        # The schema moved under the cached column sets: re-read them next time.
        logger.exception("ims-box-copy: schema drifted under a cached column plan; clearing the cache.")
        from app.modules.production.services import box_identify_service
        box_identify_service._COLUMNS.clear()
        return []
