"""POST /api/v1/po/commit implementation.

Per-PO transaction. mode ∈ {create_only, update_only, upsert}:
    • create_only — INSERT new POs; existing (entity, po_number) → skipped_duplicates
    • update_only — UPDATE existing POs; missing → skipped_missing
    • upsert      — INSERT or UPDATE per row

Per-PO failures DO NOT abort the batch — they collect into `errors[]` and
the response is still 200. The 400/500 envelope is reserved for batch-level
problems (empty pos[], invalid entity, etc.).

On update the preview Excel is the source of truth for the PO's lines. Nothing
received yet: they are replaced wholesale (DELETE + INSERT). Once boxes hang
from them (po_section / po_box), each line is updated in place under its own
number — see _update_received_lines.
"""

from __future__ import annotations

import logging
from datetime import date as date_type, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.modules.purchase.services import po_event_log
from app.modules.purchase.services.receipt_match import BOX_LOCK_SQL, refresh_receiving_status

logger = logging.getLogger(__name__)

# Transaction numbers read as India time, like IMS's inward numbers.
_IST = ZoneInfo("Asia/Kolkata")

# Held until the PO's transaction commits, so two concurrent commits can't
# mint the same transaction_no.
_MINT_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('po_header.transaction_no'))"


_HEADER_COLUMNS: tuple[str, ...] = (
    "entity",
    "po_date",
    "voucher_type",
    "po_number",
    "order_reference_no",
    "narration",
    "vendor_supplier_name",
    "consignee_address",
    "supplier_id",
    "gross_total",
    "total_amount",
    "sgst_amount",
    "cgst_amount",
    "igst_amount",
    "round_off",
    "freight_transport_local",
    "apmc_tax",
    "packing_charges",
    "freight_transport_charges",
    "loading_unloading_charges",
    "other_charges_non_gst",
)

_LINE_COLUMNS: tuple[str, ...] = (
    "sku_name",
    "uom",
    "pack_count",
    "po_weight",
    "rate",
    "amount",
    "particulars",
    "item_category",
    "sub_category",
    "item_type",
    "sales_group",
    "gst_rate",
    "match_score",
    "match_source",
)


def _coerce_date(v: Any) -> date_type | None:
    if v is None or v == "":
        return None
    if isinstance(v, date_type):
        return v
    if isinstance(v, datetime):
        return v.date()
    try:
        return date_type.fromisoformat(str(v)[:10])
    except (ValueError, TypeError):
        return None


async def _mint_txn_no(conn, start: datetime, taken: set[str]) -> str:
    """The first free TR-YYYYMMDDHHMMSS (IST) at or after `start`: not on any PO
    and not handed out earlier in this batch. No suffix — a batch counts up one
    second per PO instead. The caller holds _MINT_LOCK_SQL."""
    t = start.astimezone(_IST)
    while True:
        cand = f"TR-{t.strftime('%Y%m%d%H%M%S')}"
        if cand not in taken and not await conn.fetchval(
            "SELECT 1 FROM po_header WHERE transaction_no = $1", cand
        ):
            taken.add(cand)
            return cand
        t += timedelta(seconds=1)


async def _insert_po(conn, *, transaction_no: str, entity: str,
                     header: dict, lines: list[dict]) -> None:
    """INSERT a fresh po_header + po_line rows. Caller wraps in transaction."""
    h = dict(header)
    h["entity"] = entity
    h["po_date"] = _coerce_date(h.get("po_date"))
    await conn.execute(
        """
        INSERT INTO po_header (
            transaction_no, entity, po_date, voucher_type, po_number,
            order_reference_no, narration, vendor_supplier_name, supplier_id,
            gross_total, total_amount, sgst_amount, cgst_amount, igst_amount,
            round_off, freight_transport_local, apmc_tax, packing_charges,
            freight_transport_charges, loading_unloading_charges,
            other_charges_non_gst, consignee_address
        )
        VALUES (
            $1, $2, $3, $4, $5,
            $6, $7, $8, $9,
            $10, $11, $12, $13, $14,
            $15, $16, $17, $18,
            $19, $20,
            $21, $22
        )
        """,
        transaction_no, entity, h.get("po_date"), h.get("voucher_type"), h.get("po_number"),
        h.get("order_reference_no"), h.get("narration"), h.get("vendor_supplier_name"),
        h.get("supplier_id"),
        h.get("gross_total"), h.get("total_amount"), h.get("sgst_amount"),
        h.get("cgst_amount"), h.get("igst_amount"),
        h.get("round_off"), h.get("freight_transport_local"), h.get("apmc_tax"),
        h.get("packing_charges"),
        h.get("freight_transport_charges"), h.get("loading_unloading_charges"),
        h.get("other_charges_non_gst"), h.get("consignee_address"),
    )
    await _insert_lines(conn, transaction_no, lines)


async def _update_po(conn, *, transaction_no: str, entity: str,
                     header: dict, lines: list[dict]) -> None:
    """UPDATE po_header + replace po_line rows. Caller wraps in transaction."""
    await conn.execute(BOX_LOCK_SQL, transaction_no)   # no box comes in meanwhile
    h = dict(header)
    h["po_date"] = _coerce_date(h.get("po_date"))
    await conn.execute(
        """
        UPDATE po_header SET
            po_date                       = COALESCE($2,  po_date),
            voucher_type                  = COALESCE($3,  voucher_type),
            po_number                     = COALESCE($4,  po_number),
            order_reference_no            = COALESCE($5,  order_reference_no),
            narration                     = COALESCE($6,  narration),
            vendor_supplier_name          = COALESCE($7,  vendor_supplier_name),
            supplier_id                   = COALESCE($8,  supplier_id),
            gross_total                   = COALESCE($9,  gross_total),
            total_amount                  = COALESCE($10, total_amount),
            sgst_amount                   = COALESCE($11, sgst_amount),
            cgst_amount                   = COALESCE($12, cgst_amount),
            igst_amount                   = COALESCE($13, igst_amount),
            round_off                     = COALESCE($14, round_off),
            freight_transport_local       = COALESCE($15, freight_transport_local),
            apmc_tax                      = COALESCE($16, apmc_tax),
            packing_charges               = COALESCE($17, packing_charges),
            freight_transport_charges     = COALESCE($18, freight_transport_charges),
            loading_unloading_charges     = COALESCE($19, loading_unloading_charges),
            other_charges_non_gst         = COALESCE($20, other_charges_non_gst),
            consignee_address             = COALESCE($22, consignee_address)
         WHERE transaction_no = $1
           AND entity = $21
           AND deleted_at IS NULL
        """,
        transaction_no,
        h.get("po_date"), h.get("voucher_type"), h.get("po_number"),
        h.get("order_reference_no"), h.get("narration"), h.get("vendor_supplier_name"),
        h.get("supplier_id"),
        h.get("gross_total"), h.get("total_amount"), h.get("sgst_amount"),
        h.get("cgst_amount"), h.get("igst_amount"),
        h.get("round_off"), h.get("freight_transport_local"), h.get("apmc_tax"),
        h.get("packing_charges"),
        h.get("freight_transport_charges"), h.get("loading_unloading_charges"),
        h.get("other_charges_non_gst"),
        entity,
        h.get("consignee_address"),
    )
    stored = await conn.fetch(_STORED_LINES_SQL, transaction_no)
    if any(s["boxes"] or s["sections"] for s in stored):
        await _update_received_lines(conn, transaction_no, stored, lines)
    else:
        await conn.execute("DELETE FROM po_line WHERE transaction_no = $1", transaction_no)
        await _insert_lines(conn, transaction_no, lines)


_STORED_LINES_SQL = """
    SELECT l.line_number, l.sku_name, l.pack_count, l.rate,
           (SELECT COUNT(*) FROM po_box b
             WHERE b.transaction_no = l.transaction_no AND b.line_number = l.line_number) AS boxes,
           (SELECT COUNT(*) FROM po_section s
             WHERE s.transaction_no = l.transaction_no AND s.line_number = l.line_number) AS sections
      FROM po_line l
     WHERE l.transaction_no = $1
     ORDER BY l.line_number
"""

_UPDATE_LINE_SQL = (
    "UPDATE po_line SET "
    + ", ".join(f"{col} = ${n}" for n, col in enumerate(_LINE_COLUMNS, start=3))
    + " WHERE transaction_no = $1 AND line_number = $2"
)


def _pair_lines(stored, lines: list[dict]) -> dict[int, int]:
    """{stored line_number: index in `lines`} for the stored lines the upload
    still has. A pair is always the same article; an article on several lines
    pairs by quantity and rate, then by position, then in order, with received
    lines choosing before the rest."""
    def article(l) -> str:
        return " ".join(str(l.get("sku_name") or "").split()).lower()

    def num(v):
        return None if v is None else round(float(v), 3)

    def as_ordered(l):
        return article(l), num(l.get("pack_count")), num(l.get("rate"))

    def placed(l):
        return article(l), l.get("line_number")

    every = list(stored)
    received = [s for s in every if s["boxes"]]
    rest = [s for s in every if not s["boxes"]]
    pairs: dict[int, int] = {}
    free = list(range(len(lines)))
    for group, key in ((every, as_ordered), (received, placed), (received, article),
                       (rest, placed), (rest, article)):
        for s in group:
            if s["line_number"] in pairs:
                continue
            i = next((i for i in free if key(lines[i]) == key(s)), None)
            if i is not None:
                pairs[s["line_number"]] = i
                free.remove(i)
    return pairs


async def _update_received_lines(conn, transaction_no: str, stored, lines: list[dict]) -> None:
    """Bring the lines of a PO with receiving on it to the upload's, in place: a
    line keeps its number, so its boxes (and the COA / NCR records naming it)
    stay on their article, and the stores' own fields stay. A line the upload
    no longer has goes, unless boxes were received on it: then the whole PO is
    refused. New lines take numbers never used on this PO."""
    pairs = _pair_lines(stored, lines)
    gone = [s for s in stored if s["line_number"] not in pairs]
    held = [s for s in gone if s["boxes"]]
    if held:
        raise ValueError("Not updated: " + "; ".join(
            f"{s['sku_name']} (line {s['line_number']}) has {s['boxes']} "
            f"box{'' if s['boxes'] == 1 else 'es'} received but is not in this file"
            for s in held))
    if gone:
        numbers = [s["line_number"] for s in gone]
        for table in ("po_section", "po_line"):     # sections left empty by deleted boxes
            await conn.execute(
                f"DELETE FROM {table} WHERE transaction_no = $1 AND line_number = ANY($2::int[])",
                transaction_no, numbers,
            )
    for number, i in pairs.items():
        await conn.execute(_UPDATE_LINE_SQL, transaction_no, number,
                           *(lines[i].get(col) for col in _LINE_COLUMNS))
    paired = set(pairs.values())
    new = [line for i, line in enumerate(lines) if i not in paired]
    first = max(s["line_number"] for s in stored) + 1
    await _insert_lines(conn, transaction_no,
                        [{**line, "line_number": n} for n, line in enumerate(new, start=first)])
    await refresh_receiving_status(conn, transaction_no)


async def _insert_lines(conn, transaction_no: str, lines: list[dict]) -> None:
    for idx, line in enumerate(lines, start=1):
        ln = line.get("line_number") or idx
        await conn.execute(
            """
            INSERT INTO po_line (
                transaction_no, line_number, sku_name, uom, pack_count,
                po_weight, rate, amount, particulars, item_category,
                sub_category, item_type, sales_group, gst_rate,
                match_score, match_source
            )
            VALUES (
                $1, $2, $3, $4, $5,
                $6, $7, $8, $9, $10,
                $11, $12, $13, $14,
                $15, $16
            )
            """,
            transaction_no, ln, line.get("sku_name"), line.get("uom"),
            line.get("pack_count"),
            line.get("po_weight"), line.get("rate"), line.get("amount"),
            line.get("particulars"), line.get("item_category"),
            line.get("sub_category"), line.get("item_type"),
            line.get("sales_group"), line.get("gst_rate"),
            line.get("match_score"), line.get("match_source"),
        )


# ── main entrypoint ──────────────────────────────────────────────────────


async def commit(
    pool,
    *,
    entity: str,
    mode: str,
    pos: list[dict],
    actor_user_id: str | None,
    actor_role: str | None,
) -> dict:
    """Apply the batch. Per-PO failures land in `errors[]`.

    HI-02: each PO body is checked against `entity` (the batch-level entity).
    A per-PO `header.entity` or `duplicate_key` whose entity prefix doesn't
    match the batch is rejected into `errors[]` — the body's `extra='allow'`
    pydantic config means we can't catch these at the validation layer.
    """
    base_time = datetime.now(timezone.utc)
    taken: set[str] = set()  # transaction numbers minted in this batch
    out = {
        "created": [], "updated": [], "skipped_duplicates": [],
        "skipped_missing": [], "errors": [],
    }

    entity_lc = entity.lower()

    for po_idx, po in enumerate(pos):
        header = po.get("header") or {}
        lines = po.get("lines") or []
        po_number = header.get("po_number")
        duplicate_key = po.get("duplicate_key") or (
            f"{entity}|{po_number}" if po_number else f"{entity}|<no-po-number>"
        )
        provided_txn = po.get("transaction_no")

        try:
            if not header.get("vendor_supplier_name"):
                raise ValueError("vendor_supplier_name is required")
            if not po_number:
                raise ValueError("header.po_number is required")

            # HI-02: per-PO entity must match the batch entity
            per_po_entity = header.get("entity")
            if per_po_entity and str(per_po_entity).lower() != entity_lc:
                raise ValueError(
                    f"header.entity={per_po_entity!r} does not match batch entity={entity!r}"
                )

            # HI-02: duplicate_key prefix must match the batch entity (if provided)
            dk = po.get("duplicate_key")
            if dk and "|" in dk:
                dk_entity = dk.split("|", 1)[0]
                if dk_entity.lower() != entity_lc:
                    raise ValueError(
                        f"duplicate_key entity prefix {dk_entity!r} does not match batch entity={entity!r}"
                    )

            async with pool.acquire() as conn:
                async with conn.transaction():
                    # Find existing by (entity, po_number)
                    existing = await conn.fetchrow(
                        """
                        SELECT transaction_no FROM po_header
                         WHERE entity = $1 AND po_number = $2 AND deleted_at IS NULL
                        """,
                        entity, po_number,
                    )

                    if existing:
                        if mode == "create_only":
                            out["skipped_duplicates"].append(existing["transaction_no"])
                            continue
                        txn_no = existing["transaction_no"]
                        await _update_po(
                            conn, transaction_no=txn_no, entity=entity,
                            header=header, lines=lines,
                        )
                        out["updated"].append(txn_no)
                        await po_event_log.write(
                            conn, transaction_no=txn_no, entity=entity,
                            event_type=po_event_log.EVENT_UPDATED,
                            actor_user_id=actor_user_id, actor_role=actor_role,
                            payload={"po_number": po_number, "line_count": len(lines)},
                        )
                    else:
                        if mode == "update_only":
                            out["skipped_missing"].append(provided_txn or duplicate_key)
                            continue
                        # Always mint (the preview's number is a placeholder), so
                        # every new PO gets a plain TR-YYYYMMDDHHMMSS.
                        await conn.execute(_MINT_LOCK_SQL)
                        txn_no = await _mint_txn_no(
                            conn, base_time + timedelta(seconds=po_idx), taken,
                        )
                        await _insert_po(
                            conn, transaction_no=txn_no, entity=entity,
                            header=header, lines=lines,
                        )
                        out["created"].append(txn_no)
                        await po_event_log.write(
                            conn, transaction_no=txn_no, entity=entity,
                            event_type=po_event_log.EVENT_CREATED,
                            actor_user_id=actor_user_id, actor_role=actor_role,
                            payload={"po_number": po_number, "line_count": len(lines)},
                        )
        except Exception as e:
            out["errors"].append({
                "po_number": po_number,
                "transaction_no": provided_txn,
                "duplicate_key": duplicate_key,
                "reason": str(e),
            })
            logger.warning(
                "po.commit.row_failed po_number=%s txn=%s err=%r",
                po_number, provided_txn, e,
            )

    return out
