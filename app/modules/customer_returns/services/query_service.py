"""Customer-Returns read side: column constants, row mappers, pure helpers,
and the async get_cr/list_crs functions.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.core.sites import scope_keys
from app.core.warehouse_scope import WAREHOUSE_NORM_ANY_SQL
from app.modules.customer_returns.tables import cr_table_names

# _rtv_header carries every header column the module reads (extra id/approved_* are
# harmless), so the header SELECT/RETURNING list is unchanged.
HEADER_COLS = (
    "rtv_id, rtv_date, factory_unit, customer, invoice_number, challan_no, dn_no, "
    "conversion, sales_poc, sales_poc_email, business_head, remark, vehicle_number, "
    "transporter_name, driver_name, inward_manager, status, created_by, created_ts, updated_at"
)


def _to_float(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _line_value(qty: int, rate: float, raw: Any) -> float:
    """Use the supplied value when > 0, else compute qty*rate (source rule)."""
    v = _to_float(raw)
    return v if (v is not None and v > 0) else qty * rate


def _num_str(v: Any) -> str:
    """Serialize a numeric DB value as a string, defaulting to '0'.

    Integral floats/Decimals render without a trailing '.0' ("40", not "40.0")
    and never use scientific notation.
    """
    if v is None:
        return "0"
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v.is_integer():
            return str(int(v))
        return ("%f" % v).rstrip("0").rstrip(".")
    if isinstance(v, Decimal):
        s = format(v, "f")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return s or "0"
    return str(v)


def _like_escape(term: str) -> str:
    """Escape LIKE/ILIKE wildcards so a filter term matches literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _factory_unit_clause(n: int) -> str:
    """The factory_unit filter as a site (app.core.sites): bind scope_keys(factory_unit)
    at $n, so ?factory_unit=Savla D-39 also finds returns stored 'D-39' or 'Old Savla',
    and 'A185' those stored 'A-185' or 'Warehouse A185'."""
    return WAREHOUSE_NORM_ANY_SQL("h.factory_unit", f"${n}")


def _convert_date(s: Optional[str]) -> Optional[date]:
    """Parse a DD-MM-YYYY filter string; 400 on bad format; None passes through."""
    if not s:
        return None
    try:
        return datetime.strptime(s, "%d-%m-%Y").date()
    except ValueError:
        raise HTTPException(
            400,
            detail={"error": "invalid_date", "message": "date must be DD-MM-YYYY",
                    "details": {"value": s}},
        )


# ── IST ─────────────────────────────────────────────────────────────────────
# The warehouse works to Asia/Kolkata, so every CR date is an IST date. The legacy
# _rtv_* columns are `timestamp without time zone` holding UTC (IMS and the ERP
# both write NOW() in a UTC session), so asyncpg hands them back naive; a
# timestamptz column comes back aware; IMS wrote approved_at as utcnow() TEXT.
# _ist() turns any of them into one aware IST datetime, which the API serialises
# with its offset ("2026-10-19T02:00:00+05:30") — never an offset-less UTC clock
# face that a browser would read as its own local time.
IST = ZoneInfo("Asia/Kolkata")


def _ist(v: Any) -> Any:
    """A stored timestamp as an aware IST datetime. Naive means UTC; text is read as
    ISO-8601 (IMS's 'YYYY-MM-DD HH:MM:SS' included) and returned as is when it isn't
    one; a bare date is that IST calendar day; None stays None."""
    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.strip())
        except ValueError:
            return v
    if isinstance(v, datetime):
        if v.utcoffset() is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(IST)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=IST)
    return v


def _ist_text(v: Any) -> Any:
    """_ist() for a str-typed field: the ISO-8601 string with its +05:30 offset
    (unreadable text and None pass through)."""
    t = _ist(v)
    return t.isoformat() if isinstance(t, datetime) else t


def _ist_day_start_utc(d: date) -> datetime:
    """The IST midnight that opens calendar day d, as the naive UTC instant the
    _rtv_* columns are compared with (19 Oct 2026 -> 2026-10-18 18:30)."""
    return datetime(d.year, d.month, d.day, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def _day_bound(value: str, d: date, *, days: int = 0) -> datetime:
    """_ist_day_start_utc(d + days) for the filter string `value`. Two DD-MM-YYYY
    days parse but have no such bound in Python's datetime range (IST midnight on
    01-01-0001 is in year 0 UTC; the day after 31-12-9999 is in year 10000): they
    are a 400 like a malformed date, not an OverflowError's 500."""
    try:
        return _ist_day_start_utc(d + timedelta(days=days))
    except OverflowError:
        raise HTTPException(
            400,
            detail={"error": "invalid_date", "message": "date out of range",
                    "details": {"value": value}},
        )


def _add_date_filters(clauses: list, args: list, from_date: Optional[str],
                      to_date: Optional[str]) -> None:
    """from_date / to_date (DD-MM-YYYY) are IST calendar days, both inclusive. The
    bounds are bound as naive UTC: right for the naive-UTC _rtv_* columns, and for a
    timestamptz column too (Postgres reads the bound in the session TimeZone, UTC).
    A NULL rtv_date matches neither bound, so such rows stay out of a dated list."""
    df = _convert_date(from_date)
    if df:
        args.append(_day_bound(from_date, df)); clauses.append(f"h.rtv_date >= ${len(args)}::timestamp")
    dt = _convert_date(to_date)
    if dt:
        args.append(_day_bound(to_date, dt, days=1))
        clauses.append(f"h.rtv_date < ${len(args)}::timestamp")


def _map_header_row(r: dict) -> dict:
    out = {
        "rtv_id": r.get("rtv_id"),
        "rtv_date": _ist(r.get("rtv_date")),
        "factory_unit": r.get("factory_unit") or "",
        "customer": r.get("customer") or "",
        "invoice_number": r.get("invoice_number"),
        "challan_no": r.get("challan_no"),
        "dn_no": r.get("dn_no"),
        "conversion": _num_str(r.get("conversion")),
        "sales_poc": r.get("sales_poc"),
        "sales_poc_email": r.get("sales_poc_email"),
        "business_head": r.get("business_head"),
        "remark": r.get("remark"),
        "vehicle_number": r.get("vehicle_number"),
        "transporter_name": r.get("transporter_name"),
        "driver_name": r.get("driver_name"),
        "inward_manager": r.get("inward_manager"),
        "status": r.get("status") or "Pending",
        "created_by": r.get("created_by"),
        "created_ts": _ist(r.get("created_ts")),
        "updated_at": _ist(r.get("updated_at")),
    }
    # approved_at is not in HEADER_COLS; a read that does select it gets it in IST
    # as text, since IMS stored it as TEXT (a value that won't parse stays as stored).
    if "approved_at" in r:
        out["approved_at"] = _ist_text(r["approved_at"])
    return out


def _map_line_row(r: dict) -> dict:
    return {
        "rtv_id": r.get("rtv_id"),
        "item_description": r.get("item_description") or "",
        "material_type": r.get("material_type") or "",
        "item_category": r.get("item_category") or "",
        "sub_category": r.get("sub_category") or "",
        "sale_group": r.get("sale_group"),
        "uom": r.get("uom") or "",
        "qty": _num_str(r.get("qty")),
        "rate": _num_str(r.get("rate")),
        "value": _num_str(r.get("value")),
        "conversion": None if r.get("conversion") is None else str(r.get("conversion")),
        "net_weight": _num_str(r.get("net_weight")),
        "carton_weight": _num_str(r.get("carton_weight")),
        "lot_number": r.get("lot_number"),
        "item_mark": r.get("item_mark"),
        "spl_remarks": r.get("spl_remarks"),
        "vakkal": r.get("vakkal"),
        "created_at": _ist(r.get("created_at")),
        "updated_at": _ist(r.get("updated_at")),
    }


def _map_box_row(r: dict) -> dict:
    return {
        "rtv_id": r.get("rtv_id"),
        "article_description": r.get("article_description") or "",
        "box_number": r.get("box_number"),
        "box_id": r.get("box_id"),
        "uom": r.get("uom"),
        "conversion": None if r.get("conversion") is None else str(r.get("conversion")),
        "lot_number": r.get("lot_number"),
        "item_mark": r.get("item_mark"),
        "spl_remarks": r.get("spl_remarks"),
        "vakkal": r.get("vakkal"),
        "net_weight": _num_str(r.get("net_weight")),
        "gross_weight": _num_str(r.get("gross_weight")),
        "count": r.get("count"),
        "created_at": _ist(r.get("created_at")),
        "updated_at": _ist(r.get("updated_at")),
    }


# Legacy _rtv_* lines/boxes are keyed by header_id (no rtv_id column) — surface the
# rtv_id from the header join so the row mappers see the module's expected shape.
# (sale_group + line-level conversion are CFERP-only columns added to _rtv_lines by
# out-of-band migration 079.)
_RTV_LINE_SELECT = (
    "h.rtv_id AS rtv_id, l.item_description, l.material_type, l.item_category, l.sub_category, "
    "l.sale_group, l.uom, l.qty, l.rate, l.value, l.conversion, "
    "l.net_weight, l.carton_weight, l.lot_number, l.item_mark, l.spl_remarks, l.vakkal, "
    "l.created_at, l.updated_at"
)
_RTV_BOX_SELECT = (
    "h.rtv_id AS rtv_id, b.article_description, b.box_number, b.box_id, b.uom, b.conversion, "
    "b.lot_number, b.item_mark, b.spl_remarks, b.vakkal, b.net_weight, b.gross_weight, "
    "b.count, b.created_at, b.updated_at"
)


async def resolve_header_id(conn, tables: dict, cr_id: str) -> int:
    """The legacy surrogate header id for a natural rtv_id (lines/boxes FK it).
    404 if the CR is absent — the single existence check for every write path."""
    hid = await conn.fetchval(f"SELECT id FROM {tables['header']} WHERE rtv_id = $1", cr_id)
    if hid is None:
        raise HTTPException(
            404,
            detail={"error": "customer_return_not_found",
                    "message": f"No customer return {cr_id}", "details": {"rtv_id": cr_id}},
        )
    return hid


async def _fetch_lines(conn, tables: dict, cr_id: str) -> list:
    rows = await conn.fetch(
        f"SELECT {_RTV_LINE_SELECT} FROM {tables['lines']} l "
        f"JOIN {tables['header']} h ON l.header_id = h.id "
        "WHERE h.rtv_id = $1 ORDER BY l.item_description",
        cr_id,
    )
    return [_map_line_row(dict(r)) for r in rows]


async def fetch_lines(conn, company: str, cr_id: str) -> list:
    """The return's lines, as get_cr reads them."""
    return await _fetch_lines(conn, cr_table_names(company), cr_id)


async def _fetch_boxes(conn, tables: dict, cr_id: str) -> list:
    rows = await conn.fetch(
        f"SELECT {_RTV_BOX_SELECT} FROM {tables['boxes']} b "
        f"JOIN {tables['header']} h ON b.header_id = h.id "
        "WHERE h.rtv_id = $1 ORDER BY b.article_description, b.box_number",
        cr_id,
    )
    return [_map_box_row(dict(r)) for r in rows]


# The fingerprint of a return's box set: every box's identity, label and values, in a
# fixed order. A page sends back the one it loaded with each box print and save
# (box_service), so a save made from an out-of-date page is refused instead of putting
# back old values or dropping boxes printed since. Computed by SQL from the stored
# columns, so the read here and the check there always agree.
_BOX_VERSION_SQL = """
    SELECT md5(COALESCE(string_agg(concat_ws('|',
               COALESCE(article_description, '-'), box_number::text, COALESCE(box_id, '-'),
               COALESCE(net_weight::text, '-'), COALESCE(gross_weight::text, '-'),
               COALESCE(count::text, '-'), COALESCE(lot_number, '-'), COALESCE(item_mark, '-'),
               COALESCE(spl_remarks, '-'), COALESCE(vakkal, '-'),
               COALESCE(conversion::text, '-'), COALESCE(uom::text, '-')),
             E'\n' ORDER BY article_description, box_number, id), ''))
      FROM {boxes} WHERE header_id = {header}
"""


async def box_version(conn, tables: dict, header_id: int) -> str:
    return await conn.fetchval(_BOX_VERSION_SQL.format(boxes=tables["boxes"], header="$1"), header_id)


async def box_version_for(conn, tables: dict, cr_id: str) -> str:
    return await conn.fetchval(
        _BOX_VERSION_SQL.format(boxes=tables["boxes"],
                                header=f"(SELECT id FROM {tables['header']} WHERE rtv_id = $1)"),
        cr_id)


# The figures an approver decides on, and their fingerprint: the return's customer,
# factory unit, invoice and challan, and each line's article, unit, quantity, rate,
# value and net weight — what the approval mail, the WhatsApp card and the review
# page show. Every approval link and card carries the fingerprint it was sent with,
# and a decision is refused once the return's figures no longer match it
# (approval_service). Remarks, transport details and boxes are not figures: changing
# them leaves a request valid. Computed from the return as get_cr reads it (numbers
# as values, so 40 and 40.000 are one figure; lines in article order), so the mail
# built from a read and the check made at decision time always agree.
_FIGURE_FIELDS = ("customer", "factory_unit", "invoice_number", "challan_no")
_LINE_TEXT = ("item_description", "uom")
_LINE_NUMBERS = ("qty", "rate", "value", "net_weight")


def _figure_text(v) -> str:
    return " ".join(str(v).split()) if v is not None else ""


def _figure_number(v) -> str:
    s = _figure_text(v) or "0"
    try:
        return format(Decimal(s).normalize(), "f")
    except ArithmeticError:
        return s


def figures_version(detail: dict) -> str:
    """The fingerprint of a return's figures (above), from its header fields and lines."""
    lines = sorted(
        [[_figure_text(line.get(f)) for f in _LINE_TEXT] + [_figure_number(line.get(f)) for f in _LINE_NUMBERS]
         for line in detail.get("lines") or []])
    payload = [[_figure_text(detail.get(f)) for f in _FIGURE_FIELDS], lines]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()[:16]


async def read_figures(conn, tables: dict, cr_id: str, *, for_update: bool = False) -> str | None:
    """The fingerprint of the return's figures as stored now; None when it is absent.
    for_update holds its header row until the caller's transaction ends, so an edit
    can't change the figures between this read and what the caller does with it."""
    hdr = await conn.fetchrow(
        f"SELECT {', '.join(_FIGURE_FIELDS)} FROM {tables['header']} WHERE rtv_id = $1"
        + (" FOR UPDATE" if for_update else ""), cr_id)
    if hdr is None:
        return None
    return figures_version({**dict(hdr), "lines": await _fetch_lines(conn, tables, cr_id)})


def box_lock_key(company: str, cr_id: str) -> str:
    """Advisory-lock key serializing all box writes for one CR. Restores the
    atomicity the natural-key ON CONFLICT gave on the module's own tables — the
    legacy _rtv_boxes has no (header_id, article, box_number) unique constraint
    (adding one could reject a valid IMS row), so concurrent box writes for the
    same CR are serialized with pg_advisory_xact_lock instead. The approval of a
    cold return takes it too, before its status UPDATE, so its cold-stock copy
    (cold_stock_service) sees every box printed before it and none half-written."""
    return f"crbox:{(company or '').strip().upper()}:{cr_id}"


async def lock_box_writes(conn, company: str, cr_id: str) -> None:
    """Hold the CR's box lock until the caller's transaction ends (re-entrant)."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1)::bigint)", box_lock_key(company, cr_id))


async def get_cr(conn, company: str, cr_id: str) -> dict:
    tables = cr_table_names(company)
    hdr = await conn.fetchrow(
        f"SELECT {HEADER_COLS} FROM {tables['header']} WHERE rtv_id = $1", cr_id
    )
    if not hdr:
        raise HTTPException(
            404,
            detail={"error": "customer_return_not_found",
                    "message": f"No customer return {cr_id}",
                    "details": {"rtv_id": cr_id}},
        )
    result = _map_header_row(dict(hdr))
    result["lines"] = await _fetch_lines(conn, tables, cr_id)
    result["boxes"] = await _fetch_boxes(conn, tables, cr_id)
    result["box_version"] = await box_version_for(conn, tables, cr_id)
    result["figures_version"] = figures_version(result)
    return result


# Whitelisted sort columns -> real column names (invalid falls back to created_ts).
_SORTABLE = {
    "created_ts": "created_ts",
    "rtv_date": "rtv_date",
    "customer": "customer",
    "factory_unit": "factory_unit",
    "status": "status",
    "rtv_id": "rtv_id",
}


async def list_crs(conn, *, company: str, page: int, per_page: int,
                   status: Optional[str] = None, factory_unit: Optional[str] = None,
                   customer: Optional[str] = None, from_date: Optional[str] = None,
                   to_date: Optional[str] = None, sort_by: str = "created_ts",
                   sort_order: str = "desc",
                   within_units: Optional[list[str]] = None) -> dict:
    """`within_units` is the reader's warehouse lock (router._read_scope): when given,
    only returns of those factory units are listed, whatever `factory_unit` asks for."""
    tables = cr_table_names(company)
    clauses: list[str] = ["1=1"]
    args: list[Any] = []
    if status:
        args.append(status); clauses.append(f"h.status = ${len(args)}")
    if factory_unit:
        args.append(scope_keys(factory_unit)); clauses.append(_factory_unit_clause(len(args)))
    if within_units is not None:
        args.append(scope_keys(within_units)); clauses.append(_factory_unit_clause(len(args)))
    if customer:
        args.append(f"%{_like_escape(customer)}%")
        clauses.append(f"h.customer ILIKE ${len(args)} ESCAPE '\\'")
    _add_date_filters(clauses, args, from_date, to_date)
    where = " AND ".join(clauses)

    total = await conn.fetchval(
        f"SELECT COUNT(*) FROM {tables['header']} h WHERE {where}", *args
    )

    col = _SORTABLE.get(sort_by, "created_ts")
    direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"
    per_page = max(1, min(per_page, 100))
    page = max(1, page)
    offset = (page - 1) * per_page

    rows = await conn.fetch(
        f"""
        SELECT {HEADER_COLS},
               (SELECT COUNT(*) FROM {tables['lines']} l WHERE l.header_id = h.id) AS items_count,
               (SELECT COUNT(*) FROM {tables['boxes']} b WHERE b.header_id = h.id) AS boxes_count,
               (SELECT COALESCE(SUM(l.qty),0) FROM {tables['lines']} l WHERE l.header_id = h.id) AS total_qty,
               (SELECT COALESCE(SUM(b.net_weight),0) FROM {tables['boxes']} b WHERE b.header_id = h.id) AS total_net_weight
          FROM {tables['header']} h
         WHERE {where}
         ORDER BY h.{col} {direction}, h.rtv_id {direction}
         LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
        """,
        *args, per_page, offset,
    )
    records = []
    for r in rows:
        d = dict(r)
        item = _map_header_row(d)
        item["items_count"] = int(d.get("items_count") or 0)
        item["boxes_count"] = int(d.get("boxes_count") or 0)
        item["total_qty"] = int(d.get("total_qty") or 0)
        item["total_net_weight"] = float(d.get("total_net_weight") or 0)
        records.append(item)

    total = int(total or 0)
    total_pages = (total + per_page - 1) // per_page
    return {"records": records, "total": total, "page": page,
            "per_page": per_page, "total_pages": total_pages}


# Canonical export column order (33). export_cr_records builds dicts with exactly
# these keys; export_xlsx uses this for the header row.
EXPORT_COLUMNS = [
    "RTV ID", "RTV Date", "Factory Unit", "Customer", "Invoice Number", "Challan No",
    "DN No", "Conversion", "Sales POC", "Business Head", "Remark", "Status",
    "Created By", "Created At",
    "Material Type", "Item Category", "Sub Category", "Item Description", "UOM",
    "Qty", "Rate", "Value", "Line Net Weight", "Line Carton Weight",
    "Box ID", "Box Article", "Box Number", "Box UOM", "Box Conversion",
    "Box Net Weight", "Box Gross Weight", "Box Lot Number", "Box Count",
]


def _export_row(r: dict) -> dict:
    """Flatten one joined header/line/box record into the 33-col export dict. RTV Date
    and Created At are aware IST datetimes (export_xlsx writes them as IST dates)."""
    return {
        "RTV ID": r.get("rtv_id") or "",
        "RTV Date": _ist(r.get("rtv_date")) or "",
        "Factory Unit": r.get("factory_unit") or "",
        "Customer": r.get("customer") or "",
        "Invoice Number": r.get("invoice_number") or "",
        "Challan No": r.get("challan_no") or "",
        "DN No": r.get("dn_no") or "",
        "Conversion": str(r.get("conversion")) if r.get("conversion") is not None else "",
        "Sales POC": r.get("sales_poc") or "",
        "Business Head": r.get("business_head") or "",
        "Remark": r.get("remark") or "",
        "Status": r.get("status") or "",
        "Created By": r.get("created_by") or "",
        "Created At": _ist(r.get("created_ts")) or "",
        "Material Type": r.get("material_type") or "",
        "Item Category": r.get("item_category") or "",
        "Sub Category": r.get("sub_category") or "",
        "Item Description": r.get("item_description") or "",
        "UOM": r.get("uom") or "",
        "Qty": float(r["qty"]) if r.get("qty") is not None else "",
        "Rate": float(r["rate"]) if r.get("rate") is not None else "",
        "Value": float(r["value"]) if r.get("value") is not None else "",
        "Line Net Weight": float(r["line_net_weight"]) if r.get("line_net_weight") is not None else "",
        "Line Carton Weight": float(r["line_carton_weight"]) if r.get("line_carton_weight") is not None else "",
        "Box ID": r.get("box_id") or "",
        "Box Article": r.get("box_article") or "",
        "Box Number": r.get("box_number") if r.get("box_number") is not None else "",
        "Box UOM": r.get("box_uom") or "",
        "Box Conversion": r.get("box_conversion") or "",
        "Box Net Weight": float(r["box_net_weight"]) if r.get("box_net_weight") is not None else "",
        "Box Gross Weight": float(r["box_gross_weight"]) if r.get("box_gross_weight") is not None else "",
        "Box Lot Number": r.get("box_lot_number") or "",
        "Box Count": int(r["box_count"]) if r.get("box_count") is not None else "",
    }


async def export_cr_records(conn, *, company: str, status=None, customer=None,
                            factory_unit=None, from_date=None, to_date=None,
                            sort_by="created_ts", sort_order="desc",
                            within_units: Optional[list[str]] = None) -> list:
    """Flattened header⋈line⋈box rows for Excel export. Boxes are scoped to their
    matching line (article_description = item_description) per the design; a box
    with no matching line does not appear. `within_units` as in list_crs."""
    tables = cr_table_names(company)
    clauses, args = ["1=1"], []
    if status:
        args.append(status); clauses.append(f"h.status = ${len(args)}")
    if factory_unit:
        args.append(scope_keys(factory_unit)); clauses.append(_factory_unit_clause(len(args)))
    if within_units is not None:
        args.append(scope_keys(within_units)); clauses.append(_factory_unit_clause(len(args)))
    if customer:
        args.append(f"%{_like_escape(customer)}%")
        clauses.append(f"h.customer ILIKE ${len(args)} ESCAPE '\\'")
    _add_date_filters(clauses, args, from_date, to_date)
    where = " AND ".join(clauses)

    col = _SORTABLE.get(sort_by, "created_ts")
    direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"

    rows = await conn.fetch(
        f"""
        SELECT h.rtv_id, h.rtv_date, h.factory_unit, h.customer, h.invoice_number,
               h.challan_no, h.dn_no, h.conversion, h.sales_poc, h.business_head,
               h.remark, h.status, h.created_by, h.created_ts,
               l.material_type, l.item_category, l.sub_category, l.item_description, l.uom,
               l.qty, l.rate, l.value,
               l.net_weight AS line_net_weight, l.carton_weight AS line_carton_weight,
               b.box_id, b.article_description AS box_article, b.box_number,
               b.uom AS box_uom, b.conversion AS box_conversion,
               b.net_weight AS box_net_weight, b.gross_weight AS box_gross_weight,
               b.lot_number AS box_lot_number, b.count AS box_count
          FROM {tables['header']} h
          LEFT JOIN {tables['lines']} l ON l.header_id = h.id
          LEFT JOIN {tables['boxes']} b
                 ON b.header_id = h.id AND b.article_description = l.item_description
                AND (b.rtv_line_id = l.id OR b.rtv_line_id IS NULL)
         WHERE {where}
         ORDER BY h.{col} {direction}, l.item_description ASC, b.box_number ASC
        """,
        *args,
    )
    return [_export_row(dict(r)) for r in rows]


async def get_edited_cells(conn, rtv_ids: list) -> set:
    """(box_id, field_name) pairs edited for the given CRs, for export highlighting."""
    if not rtv_ids:
        return set()
    rows = await conn.fetch(
        "SELECT box_id, field_name FROM box_edit_logs WHERE transaction_no = ANY($1)",
        rtv_ids,
    )
    return {(r["box_id"], r["field_name"]) for r in rows}
