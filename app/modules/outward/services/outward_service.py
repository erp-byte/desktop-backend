"""Outward — boxes sent out against an invoice.

An outward (app/db/156_outward.sql) is opened with the invoice number, the
transport details and the weight of one empty carton. Each box is then scanned:
the sticker's box id is looked up in sfg_box (carton_id) for the article
details, the operator types the gross weight, and the box is saved in
outward_box with

    net weight = gross weight - empty carton weight.

sfg_box is only read. A box goes out once: one already saved on any outward is
refused, with the invoice it went out on. No stock figure is read or written.

The browser sends the box id and the gross weight, nothing else: the article
details come from sfg_box and the net weight is worked out here from the
outward's own empty carton weight.

An outward prints a delivery challan and gate pass in the inter-unit transfer's
format. It goes to a customer, not to one of our sites, so the customer's name
and address and the site the goods leave from are asked for at Print DC and
kept on the outward (app/db/161_outward_dc.sql). They are read apart from the
rest of the outward, so the module works before that migration has been run.

Refusals are raised as OutwardError (the router turns them into HTTP errors).
Every write must run inside the caller's transaction.
"""
from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

import asyncpg

from app.core.helpers import insert_with_pk_retry, new_short_time_id
from app.core.sites import canonical_site, to_sites

MAX_PAGE_SIZE = 200
INVOICE_INDEX = "uq_outward_invoice"
CARTON_INDEX = "uq_outward_box_carton"
_KG = Decimal("0.001")
# numeric(15,3) holds twelve digits before the point.
_MAX_KG = Decimal("999999999999.999")

OUTWARD_COLS = """outward_id, invoice_number, transporter_name, vehicle_number, driver_name,
                  driver_phone, lr_number, empty_carton_weight, created_by, created_at"""

# What the delivery challan prints that the outward was not opened with
# (migration 161). Kept out of OUTWARD_COLS so every other read works without it.
DC_COLS = "customer_name, customer_address, from_site"
MAX_CUSTOMER_NAME = 200
MAX_CUSTOMER_ADDRESS = 1000

BOX_COLS = """outward_id, carton_id, item_type, article, sfg_code, job_card_id, job_card_number,
              batch_code, units, label_net_weight, label_gross_weight, empty_carton_weight,
              gross_weight, net_weight, scanned_by, scanned_at"""

_SFG_BOX_SQL = """
    SELECT carton_id, item_type, sfg_code, fg_sku_name, job_card_id, job_card_number,
           entity, floor, stage_bucket, batch_code, net_weight, gross_weight, units, status
      FROM sfg_box
     WHERE carton_id = $1
"""

# The outward a box is already saved on, with its invoice.
_SAVED_ON_SQL = """
    SELECT b.outward_id, o.invoice_number
      FROM outward_box b
      JOIN outward o ON o.outward_id = b.outward_id
     WHERE b.carton_id = $1
"""

_TOTALS_SQL = """
    SELECT COUNT(*) AS boxes,
           COALESCE(SUM(gross_weight), 0) AS gross_weight,
           COALESCE(SUM(net_weight), 0)   AS net_weight
      FROM outward_box
     WHERE outward_id = $1
"""

_WEIGHTS = ("empty_carton_weight", "gross_weight", "net_weight", "label_net_weight",
            "label_gross_weight")
_TIMES = ("created_at", "scanned_at")


class OutwardError(Exception):
    """A refusal: the router answers HTTP `http_status` with {error, message, details}."""

    def __init__(self, http_status: int, error: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status = http_status
        self.error = error
        self.message = message
        self.details = details


# ── Reading what was sent ───────────────────────────────────────────────────

def _text(value: Any) -> Optional[str]:
    text = str(value).strip() if value is not None else ""
    return text or None


def read_weight(value: Any, name: str, *, zero_ok: bool) -> Decimal:
    """A weight in kg from a number or its text, rounded to the gram. Refused when
    it is not a number, is negative, is 0 (unless `zero_ok`) or is too large."""
    try:
        kg = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise OutwardError(422, "invalid_weight", f"{name} must be a number.") from None
    if not kg.is_finite():
        raise OutwardError(422, "invalid_weight", f"{name} must be a number.")
    kg = kg.quantize(_KG, rounding=ROUND_HALF_UP)
    if kg < 0 or (kg == 0 and not zero_ok):
        more = "0 or more" if zero_ok else "more than 0"
        raise OutwardError(422, "invalid_weight", f"{name} must be {more}.")
    if kg > _MAX_KG:
        raise OutwardError(422, "invalid_weight", f"{name} is too large.")
    return kg


def net_weight(gross: Decimal, empty_carton: Decimal) -> Decimal:
    """Gross weight less the empty carton. A box that weighs no more than its
    empty carton has nothing in it, so it is refused."""
    net = gross - empty_carton
    if net <= 0:
        raise OutwardError(
            422, "gross_not_above_empty",
            f"Gross weight {gross} kg must be more than the empty carton weight {empty_carton} kg.",
            gross_weight=float(gross), empty_carton_weight=float(empty_carton))
    return net


def box_code(raw: str) -> str:
    """The box id a scanned sticker carries: the `bi` of a warehouse label's JSON
    {"tx","bi"}, otherwise the text itself (a carton sticker's QR is its box id)."""
    text = (raw or "").strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("bi"), str):
            text = data["bi"].strip()
    if not text:
        raise OutwardError(422, "code_required", "Scan a box sticker.")
    return text


def _from_index(exc: asyncpg.UniqueViolationError, index: str) -> bool:
    """Whether a unique violation came from the unique index `index`. asyncpg
    names it in constraint_name; the message names it either way."""
    return (getattr(exc, "constraint_name", None) or "") == index or index in str(exc)


def _actor(user) -> str:
    return (getattr(user, "full_name", "") or getattr(user, "phone", "") or "unknown").strip()


def _shape(row) -> dict[str, Any]:
    """A row for JSON: weights as numbers, times as ISO text."""
    out = dict(row)
    for key in _WEIGHTS:
        if out.get(key) is not None:
            out[key] = float(out[key])
    for key in _TIMES:
        if out.get(key) is not None:
            out[key] = out[key].isoformat()
    return out


def _totals(row) -> dict[str, Any]:
    return {"boxes": int(row["boxes"]), "gross_weight": float(row["gross_weight"]),
            "net_weight": float(row["net_weight"])}


def _article(sfg) -> str:
    """The article a box holds: its printed name, else its item code."""
    return (sfg["fg_sku_name"] or "").strip() or (sfg["sfg_code"] or "").strip()


def _box_details(sfg) -> dict[str, Any]:
    """What sfg_box says about a box, as the scan prompt shows it."""
    return {
        "carton_id": sfg["carton_id"],
        "item_type": sfg["item_type"],
        "article": _article(sfg),
        "sfg_code": sfg["sfg_code"],
        "job_card_id": sfg["job_card_id"],
        "job_card_number": sfg["job_card_number"],
        "entity": sfg["entity"],
        "floor": sfg["floor"],
        "stage_bucket": sfg["stage_bucket"],
        "batch_code": sfg["batch_code"],
        "units": sfg["units"],
        "status": sfg["status"],
        "label_net_weight": float(sfg["net_weight"]) if sfg["net_weight"] is not None else None,
        "label_gross_weight": float(sfg["gross_weight"]) if sfg["gross_weight"] is not None else None,
    }


# ── The outward ─────────────────────────────────────────────────────────────

async def create_outward(conn, user, *, invoice_number: str, vehicle_number: str,
                         empty_carton_weight: Any, transporter_name: Optional[str] = None,
                         driver_name: Optional[str] = None, driver_phone: Optional[str] = None,
                         lr_number: Optional[str] = None) -> dict[str, Any]:
    invoice = _text(invoice_number)
    if not invoice:
        raise OutwardError(422, "invoice_required", "Enter the invoice number.")
    vehicle = _text(vehicle_number)
    if not vehicle:
        raise OutwardError(422, "vehicle_required", "Enter the vehicle number.")
    empty = read_weight(empty_carton_weight, "Empty carton weight", zero_ok=True)

    async def _insert():
        return await conn.fetchrow(
            f"""INSERT INTO outward (outward_id, invoice_number, transporter_name, vehicle_number,
                                     driver_name, driver_phone, lr_number, empty_carton_weight,
                                     created_by, created_by_user_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                RETURNING {OUTWARD_COLS}""",
            new_short_time_id(), invoice, _text(transporter_name), vehicle, _text(driver_name),
            _text(driver_phone), _text(lr_number), empty, _actor(user),
            getattr(user, "user_id", None))

    try:
        row = await insert_with_pk_retry(conn, _insert)
    except asyncpg.UniqueViolationError as exc:
        if not _from_index(exc, INVOICE_INDEX):
            raise
        existing = await conn.fetchrow(
            "SELECT outward_id FROM outward WHERE UPPER(BTRIM(invoice_number)) = UPPER($1)", invoice)
        raise OutwardError(
            409, "invoice_exists",
            f"Invoice {invoice} already has an outward. Open it to scan more boxes.",
            outward_id=existing["outward_id"] if existing else None) from None
    return {**_shape(row), "totals": {"boxes": 0, "gross_weight": 0.0, "net_weight": 0.0}}


async def list_outwards(conn, *, search: Optional[str] = None, page: int = 1,
                        page_size: int = 50) -> dict[str, Any]:
    """Outwards, newest first, each with its box count and weights. `search`
    matches the invoice number, the vehicle number or the transporter."""
    page_size = max(1, min(page_size, MAX_PAGE_SIZE))
    page = max(1, page)
    find = _text(search)
    where, args = "", []
    if find:
        args.append(f"%{find}%")
        where = """WHERE o.invoice_number ILIKE $1 OR o.vehicle_number ILIKE $1
                      OR o.transporter_name ILIKE $1"""
    total = await conn.fetchval(f"SELECT COUNT(*) FROM outward o {where}", *args)
    cols = ", ".join(f"o.{c.strip()}" for c in OUTWARD_COLS.split(","))
    rows = await conn.fetch(
        f"""SELECT {cols},
                   COALESCE(t.boxes, 0)        AS boxes,
                   COALESCE(t.gross_weight, 0) AS total_gross_weight,
                   COALESCE(t.net_weight, 0)   AS total_net_weight
              FROM outward o
              LEFT JOIN (SELECT outward_id, COUNT(*) AS boxes, SUM(gross_weight) AS gross_weight,
                                SUM(net_weight) AS net_weight
                           FROM outward_box GROUP BY outward_id) t ON t.outward_id = o.outward_id
              {where}
             ORDER BY o.created_at DESC, o.outward_id DESC
             LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}""",
        *args, page_size, (page - 1) * page_size)
    outwards = []
    for row in rows:
        item = _shape(row)
        item["totals"] = {"boxes": int(item.pop("boxes")),
                          "gross_weight": float(item.pop("total_gross_weight")),
                          "net_weight": float(item.pop("total_net_weight"))}
        outwards.append(item)
    return {"outwards": outwards, "total": int(total or 0), "page": page, "page_size": page_size}


async def _outward(conn, outward_id: int, *, lock: bool = False):
    row = await conn.fetchrow(
        f"SELECT {OUTWARD_COLS} FROM outward WHERE outward_id = $1{' FOR UPDATE' if lock else ''}",
        outward_id)
    if row is None:
        raise OutwardError(404, "outward_not_found", f"Outward {outward_id} was not found.")
    return row


async def _dc_details(conn, outward_id: int) -> dict[str, Any]:
    """The customer and the site the delivery challan prints. `dc_ready` is
    False, and the three are None, on a database without migration 161."""
    try:
        # A savepoint when the caller is in a transaction, so a missing column
        # does not spoil it.
        async with conn.transaction():
            row = await conn.fetchrow(
                f"SELECT {DC_COLS} FROM outward WHERE outward_id = $1", outward_id)
    except asyncpg.UndefinedColumnError:
        return {"customer_name": None, "customer_address": None, "from_site": None,
                "dc_ready": False}
    return {"customer_name": row["customer_name"] if row else None,
            "customer_address": row["customer_address"] if row else None,
            "from_site": row["from_site"] if row else None,
            "dc_ready": True}


async def get_outward(conn, outward_id: int) -> dict[str, Any]:
    """The outward, what its delivery challan prints, its boxes (latest scan
    first) and their totals."""
    row = await _outward(conn, outward_id)
    dc = await _dc_details(conn, outward_id)
    boxes = await conn.fetch(
        f"""SELECT {BOX_COLS} FROM outward_box WHERE outward_id = $1
             ORDER BY scanned_at DESC, carton_id""", outward_id)
    totals = await conn.fetchrow(_TOTALS_SQL, outward_id)
    return {**_shape(row), **dc, "boxes": [_shape(b) for b in boxes], "totals": _totals(totals)}


async def save_dc_details(conn, outward_id: int, *, customer_name: Any, customer_address: Any,
                          from_site: Any) -> dict[str, Any]:
    """Keep what the delivery challan prints: the customer the goods go to, and
    our site they leave from. The site is stored by its canonical name, so the
    challan can print its name and address from the site table. Saving again
    replaces all three.

    Raises asyncpg.UndefinedColumnError on a database without migration 161."""
    name = _text(customer_name)
    if not name:
        raise OutwardError(422, "customer_required", "Enter the customer name.")
    if len(name) > MAX_CUSTOMER_NAME:
        raise OutwardError(422, "customer_too_long",
                           f"Customer name can be at most {MAX_CUSTOMER_NAME} characters.")
    address = _text(customer_address)
    if not address:
        raise OutwardError(422, "address_required", "Enter the customer address.")
    if len(address) > MAX_CUSTOMER_ADDRESS:
        raise OutwardError(422, "address_too_long",
                           f"Customer address can be at most {MAX_CUSTOMER_ADDRESS} characters.")
    site = canonical_site(_text(from_site))
    if site not in to_sites():
        raise OutwardError(422, "from_site_invalid", "Choose the site the goods are sent from.")
    row = await conn.fetchrow(
        f"""UPDATE outward SET customer_name = $2, customer_address = $3, from_site = $4
             WHERE outward_id = $1
         RETURNING {DC_COLS}""", outward_id, name, address, site)
    if row is None:
        raise OutwardError(404, "outward_not_found", f"Outward {outward_id} was not found.")
    return {"outward_id": outward_id, **dict(row), "dc_ready": True}


# ── Its boxes ───────────────────────────────────────────────────────────────

async def _find_box(conn, outward_id: int, code: str):
    """The sfg_box row a sticker names, once it is known not to have gone out."""
    saved = await conn.fetchrow(_SAVED_ON_SQL, code)
    if saved is not None:
        here = saved["outward_id"] == outward_id
        where = "this invoice" if here else f"invoice {saved['invoice_number']}"
        raise OutwardError(
            409, "duplicate_box", f"Box {code} is already saved on {where}.",
            outward_id=saved["outward_id"], invoice_number=saved["invoice_number"])
    sfg = await conn.fetchrow(_SFG_BOX_SQL, code)
    if sfg is None:
        raise OutwardError(404, "box_not_found", f"Box {code} was not found in the box table (sfg_box).")
    return sfg


async def lookup_box(conn, outward_id: int, raw_code: str) -> dict[str, Any]:
    """What sfg_box says about a scanned box, for the gross weight prompt.
    Refused when the box is not in sfg_box or has already gone out."""
    code = box_code(raw_code)
    outward = await _outward(conn, outward_id)
    sfg = await _find_box(conn, outward_id, code)
    return {"box": _box_details(sfg), "empty_carton_weight": float(outward["empty_carton_weight"])}


async def save_box(conn, user, outward_id: int, *, raw_code: str, gross_weight: Any) -> dict[str, Any]:
    """Save a scanned box against the outward: the article details from sfg_box,
    the typed gross weight, and the net weight left once the outward's empty
    carton weight is taken off."""
    code = box_code(raw_code)
    gross = read_weight(gross_weight, "Gross weight", zero_ok=False)
    # Locked so the empty carton weight read here is the one the row is saved with.
    outward = await _outward(conn, outward_id, lock=True)
    empty = outward["empty_carton_weight"]
    net = net_weight(gross, empty)
    sfg = await _find_box(conn, outward_id, code)
    try:
        async with conn.transaction():
            row = await conn.fetchrow(
                f"""INSERT INTO outward_box (outward_id, carton_id, item_type, article, sfg_code,
                                             job_card_id, job_card_number, batch_code, units,
                                             label_net_weight, label_gross_weight,
                                             empty_carton_weight, gross_weight, net_weight,
                                             scanned_by, scanned_by_user_id)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)
                    RETURNING {BOX_COLS}""",
                outward_id, sfg["carton_id"], sfg["item_type"], _article(sfg), sfg["sfg_code"],
                sfg["job_card_id"], sfg["job_card_number"], sfg["batch_code"], sfg["units"],
                sfg["net_weight"], sfg["gross_weight"], empty, gross, net, _actor(user),
                getattr(user, "user_id", None))
    except asyncpg.UniqueViolationError:
        # Saved by someone else between the check and the insert.
        saved = await conn.fetchrow(_SAVED_ON_SQL, code)
        raise OutwardError(
            409, "duplicate_box", f"Box {code} is already saved on an invoice.",
            outward_id=saved["outward_id"] if saved else None,
            invoice_number=saved["invoice_number"] if saved else None) from None
    totals = await conn.fetchrow(_TOTALS_SQL, outward_id)
    return {"box": _shape(row), "totals": _totals(totals)}


async def remove_box(conn, outward_id: int, carton_id: str) -> dict[str, Any]:
    """Take a box off the outward. The box itself is untouched, so it can be
    scanned again, here or on another invoice."""
    await _outward(conn, outward_id)
    code = (carton_id or "").strip()
    done = await conn.execute(
        "DELETE FROM outward_box WHERE outward_id = $1 AND carton_id = $2", outward_id, code)
    if done == "DELETE 0":
        raise OutwardError(404, "box_not_on_outward", f"Box {code} is not on this outward.")
    totals = await conn.fetchrow(_TOTALS_SQL, outward_id)
    return {"removed": code, "totals": _totals(totals)}
