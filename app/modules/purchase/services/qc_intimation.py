"""QC inward arrivals: what Material In records for QC's inward inspection.

Until 28 Dec 2026 this module also sent the qc_inward_intimation WhatsApp
template (an article-list PNG) to every active qc_inspector and qc_manager
whenever a PO's intimation was sent. QC is not messaged any more (the user's
decision, 28 Dec 2026, after QC was taken off every mail): the arrivals are
still recorded, QC's inward inspection works from them, and send_intimation
keeps the reply shape the pages read while saying that nobody was messaged.
The PNG rendering, media upload and template send are in git history before
28 Dec 2026 should a recipient ever be wanted again.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.helpers import insert_with_pk_retry, new_short_time_id

logger = logging.getLogger(__name__)


# ── Arrival persistence ──────────────────────────────────────────────────────


async def record_arrivals(
    pool,
    *,
    conn=None,
    po_number: str | None,
    transaction_no: str,
    supplier_id,
    supplier_name: str | None,
    entity: str | None,
    vehicle_no: str | None,
    invoice_no: str | None,
    lines: list[dict],
) -> int:
    """Persist one qc_intimation (arrival event) row per selected article line.

    Each call inserts NEW rows (no dedup) so the same transaction+article can
    arrive multiple times (partial arrivals). status='pending'. Returns count.

    Skips lines that have neither sku_name/particulars nor sku_id (defensive).
    With `conn` the rows go in on that connection, inside the caller's open
    transaction (the first-print claim); without it a connection is acquired
    from `pool` and the insert commits here.
    """
    rows_to_insert = []
    for line in lines:
        sku_id = line.get("sku_id")
        sku_name_raw = line.get("sku_name")
        sku_name = sku_name_raw or line.get("particulars")
        if not sku_name and sku_id is None:
            logger.debug(
                "record_arrivals: skipping line with no sku_name/particulars and no sku_id"
            )
            continue
        rows_to_insert.append(
            (
                po_number,
                transaction_no,
                sku_id,
                sku_name,
                sku_name_raw,
                supplier_id,
                supplier_name,
                line.get("lot_number"),  # likely None — po_line may not have it
                vehicle_no,
                None,           # warehouse — not known at arrival time
                entity,
                invoice_no,
            )
        )

    if not rows_to_insert:
        logger.warning(
            "record_arrivals: no insertable lines for transaction_no=%s", transaction_no
        )
        return 0

    # qc_intimation_id is an app-supplied 8-digit time-based BIGINT (see
    # app.core.helpers.new_short_time_id). Insert per-row (not executemany) so
    # each row gets a fresh id and PK retry can resolve the same-millisecond
    # collisions expected when several articles arrive in one batch.
    async def _insert_all(c) -> None:
        for row in rows_to_insert:
            async def _insert_arrival(_row=row):
                return await c.execute(
                    """
                    INSERT INTO qc_intimation (
                        qc_intimation_id,
                        po_number, transaction_no,
                        sku_id, sku_name, sku_name_raw,
                        supplier_id, supplier_name,
                        lot_number, vehicle_no, warehouse,
                        entity, invoice_no,
                        status, coa_received
                    ) VALUES (
                        $1,
                        $2, $3,
                        $4, $5, $6,
                        $7, $8,
                        $9, $10, $11,
                        $12, $13,
                        'pending', FALSE
                    )
                    """,
                    new_short_time_id(),
                    *_row,
                )

            await insert_with_pk_retry(c, _insert_arrival)

    if conn is not None:
        await _insert_all(conn)
    else:
        async with pool.acquire() as own:
            async with own.transaction():
                await _insert_all(own)

    logger.info(
        "record_arrivals: inserted %d arrival rows for transaction_no=%s",
        len(rows_to_insert),
        transaction_no,
    )
    return len(rows_to_insert)


# ── Intimation ───────────────────────────────────────────────────────────────

#: The one entry in `skipped` since 28 Dec 2026: the roles that used to get the
#: message, and why nobody does. The Material In pages and the first-print note
#: read the reason.
NOT_MESSAGED = {"role": "qc_inspector/qc_manager", "reason": "qc_not_messaged"}


async def send_intimation(
    pool,
    *,
    po_number: str,
    vendor_name: str,
    article_names: list[str],
    vehicle_number: str,
    invoice_no: str,
) -> dict[str, Any]:
    """Nobody is messaged (28 Dec 2026). The arrivals were recorded by the
    caller (record_arrivals); this only answers in the shape the pages read:

      {"template": None, "recipients": [], "skipped": [NOT_MESSAGED], "errors": []}
    """
    logger.info(
        "QC intimation for PO %s (%s, %d article(s), vehicle %s, invoice %s): QC is not messaged",
        po_number, vendor_name, len(article_names), vehicle_number, invoice_no,
    )
    return {"template": None, "recipients": [], "skipped": [dict(NOT_MESSAGED)], "errors": []}
