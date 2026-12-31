"""GET /api/v1/po (list) + /{txn} (detail) + /{txn}/lines query helpers.

WHERE-clause builder for the rich filter set:
    • Equality: transaction_no, entity, po_number, voucher_type,
      order_reference_no, supplier_id, vendor_supplier_name
    • ILIKE contains: po_number_contains, order_reference_no_contains,
      vendor_supplier_name_contains, narration_contains,
      consignee_address_contains
    • search: PO number, transaction number or article (po_line.particulars)
    • Date range: po_date_from, po_date_to
    • Numeric ranges (_min/_max) on every monetary column
    • Visibility: include_deleted toggle
    • Pagination + sort
    • Entity scope for non-admin actors

All filter values are bound as parameters — no f-string user input. Column
names come from a hardcoded allowlist (`_NUMERIC_RANGE_FIELDS`).
"""

from __future__ import annotations

from datetime import date as date_type
from typing import Any

from app.core.middleware.request_context import AuthError
from app.core.sites import scope_keys
from app.modules.purchase.services.consignee_site import (
    PO_SITE_KEY_SQL,
    consignee_site,
    po_site,
)


_NUMERIC_RANGE_FIELDS: tuple[str, ...] = (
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

_EQUALITY_FIELDS: tuple[str, ...] = (
    "transaction_no",
    "entity",
    "po_number",
    "voucher_type",
    "order_reference_no",
    "supplier_id",
    "vendor_supplier_name",
)

_ILIKE_FIELDS: dict[str, str] = {
    "po_number_contains": "po_number",
    "order_reference_no_contains": "order_reference_no",
    "vendor_supplier_name_contains": "vendor_supplier_name",
    "narration_contains": "narration",
    "consignee_address_contains": "consignee_address",
}

# Sort keys list_page_sql adds to each row, not po_header columns:
# last_received_at, when the PO's last box was entered (Material In's Completed
# section lists the latest received first), and first_received_at, when its
# first box was, i.e. its inward date (the Completed section's date column).
_COMPUTED_SORT_COLUMNS: frozenset[str] = frozenset({"last_received_at", "first_received_at"})

_SORTABLE_COLUMNS: frozenset[str] = frozenset({
    "po_date", "po_number", "vendor_supplier_name", "supplier_id",
    "gross_total", "total_amount", "transaction_no", "created_at",
    # Also-projected columns the PO list UI now offers as sort keys.
    "voucher_type", "order_reference_no", "entity", "consignee_address",
}) | _COMPUTED_SORT_COLUMNS

# "Fully received" tolerance — received net weight must reach at least this
# fraction of the ordered po_weight to count as matched (1% shortfall allowed for
# weighing/moisture drift). Kept in one place so the section filter and the
# receipt-summary endpoint apply the exact same rule.
_WEIGHT_MATCH_FACTOR = 0.99

# A PO is complete (→ the Material In "Completed" section) once the whole order
# is in: po_header.status reads fully or extra received, both of which need every
# line matched (services/receipt_match.py). Until then it stays in its Site /
# Pending section, tagged partially received. The status is refreshed on every
# box change (receipt_match.refresh_receiving_status) and the row's tag is that same
# status, so the section and the tag agree. A status claiming receipt with no box
# behind it does not count. An IMS entry copied with no PO ('NO PO',
# receipt_match.NO_PO_STATUS) is goods already in: Completed too.
_RECEIVED_PREDICATE = (
    "EXISTS (SELECT 1 FROM po_box b WHERE b.transaction_no = po_header.transaction_no)"
)
_COMPLETE_PREDICATE = (
    "po_header.status IN ('fully received', 'extra received', 'NO PO') AND " + _RECEIVED_PREDICATE
)

# When the PO's last box was entered; NULL while none is.
_LAST_RECEIVED_SQL = (
    "(SELECT MAX(b.created_at) FROM po_box b WHERE b.transaction_no = po_header.transaction_no)"
)
# When its first box was: the inward date (the ERP keeps no other); NULL while none is.
_FIRST_RECEIVED_SQL = (
    "(SELECT MIN(b.created_at) FROM po_box b WHERE b.transaction_no = po_header.transaction_no)"
)

_VALID_SECTIONS: frozenset[str] = frozenset({"site", "today", "pending", "completed"})


def _site_keys(raw: Any) -> list[str] | None:
    """Scope keys of a comma-separated `site` filter ("W202,A185"), every
    spelling of each site included; None when no `site` was given."""
    if raw is None:
        return None
    return scope_keys([s.strip() for s in str(raw).split(",") if s.strip()])


def _parse_date(s: str | None, label: str) -> date_type | None:
    if not s:
        return None
    try:
        return date_type.fromisoformat(s)
    except (ValueError, TypeError):
        raise AuthError(
            "validation_error",
            f"Invalid {label}: expected YYYY-MM-DD, got {s!r}",
            400,
        )


def parse_sort(raw: str | None) -> tuple[str, str]:
    """Parse a `field:dir` string into (column, direction). Raises 400 on bad input."""
    if not raw:
        return "po_date", "DESC"
    parts = raw.split(":", 1)
    col = parts[0].strip()
    direction = (parts[1].strip().upper() if len(parts) == 2 else "DESC")
    if col not in _SORTABLE_COLUMNS:
        raise AuthError(
            "validation_error",
            f"Cannot sort by {col!r}. Allowed: {sorted(_SORTABLE_COLUMNS)}",
            400,
        )
    if direction not in ("ASC", "DESC"):
        raise AuthError(
            "validation_error",
            f"Sort direction must be asc or desc, got {direction!r}",
            400,
        )
    return col, direction


def build_where(
    *,
    filters: dict[str, Any],
    include_deleted: bool,
    entity_scope: list[str] | None,
    hidden_sites: list[str] | None = None,
) -> tuple[str, list[Any]]:
    """Return (where_sql, params).

    `entity_scope`: None means "no scope restriction" (admin); a list means
    the user can only see those entities (overrides any user-supplied
    entity= filter that's outside the list).
    `hidden_sites`: site keys whose POs the user may not see
    (po_site_scope.hidden_sites_for); POs for no site stay visible.
    """
    conditions: list[str] = []
    params: list[Any] = []
    idx = 0

    def _add(sql_template: str, *vals: Any) -> None:
        """Append a condition with N positional placeholders.
        sql_template uses ${i} placeholders; we substitute the live indices."""
        nonlocal idx
        substituted = sql_template
        for v in vals:
            idx += 1
            substituted = substituted.replace("${i}", f"${idx}", 1)
            params.append(v)
        conditions.append(substituted)

    # Equality
    for f in _EQUALITY_FIELDS:
        v = filters.get(f)
        if v is not None and v != "":
            _add(f"{f} = ${{i}}", v.lower() if f == "entity" else v)

    # ILIKE contains
    for qparam, col in _ILIKE_FIELDS.items():
        v = filters.get(qparam)
        if v:
            _add(f"{col} ILIKE ${{i}}", f"%{v}%")

    # The search box (Material In, PO Upload): part of the PO number, the
    # transaction number or one of its articles, any case. The articles are an
    # IN list, not a join, so a PO with two matching lines is still one row.
    # Migration 145 gives each of the three columns a trigram index.
    search = str(filters.get("search") or "").strip()
    if search:
        idx += 1
        params.append(f"%{search}%")
        conditions.append(
            f"(po_header.po_number ILIKE ${idx}"
            f" OR po_header.transaction_no ILIKE ${idx}"
            f" OR po_header.transaction_no IN (SELECT l.transaction_no FROM po_line l"
            f" WHERE l.particulars ILIKE ${idx}))"
        )

    # Date range
    df = _parse_date(filters.get("po_date_from"), "po_date_from")
    dt = _parse_date(filters.get("po_date_to"), "po_date_to")
    if df and dt and df > dt:
        raise AuthError(
            "validation_error",
            "po_date_from must be on or before po_date_to",
            400,
        )
    if df:
        _add("po_date >= ${i}", df)
    if dt:
        _add("po_date <= ${i}", dt)

    # Numeric ranges
    for f in _NUMERIC_RANGE_FIELDS:
        lo = filters.get(f"{f}_min")
        hi = filters.get(f"{f}_max")
        if lo is not None and hi is not None and lo > hi:
            raise AuthError(
                "validation_error",
                f"{f}_min must be <= {f}_max",
                400,
            )
        if lo is not None:
            _add(f"{f} >= ${{i}}", lo)
        if hi is not None:
            _add(f"{f} <= ${{i}}", hi)

    # Material In dashboard section partition, by consignee site:
    #   site      — not complete yet (nothing or only part received) AND the PO
    #               is for one of the `site` filter's sites: the Warehouse its
    #               inward is booked to, else the plant code at the start of its
    #               consignee address (consignee_site.PO_SITE_KEY_SQL)
    #   pending   — not complete yet AND, when `site` is given, not for those
    #   completed — the whole order received (_COMPLETE_PREDICATE), whatever the site
    # The older client partitions by date instead: `today` is po_date = its
    # `today_date`, whatever the receipt state, and pending / completed leave
    # that day out when `today_date` is sent. Either way the sections are
    # mutually exclusive, so each paginates independently server side.
    section = filters.get("section")
    if section:
        section = str(section).lower()
        if section not in _VALID_SECTIONS:
            raise AuthError(
                "validation_error",
                f"Invalid section {section!r}; expected site|pending|completed",
                400,
            )
        sites = _site_keys(filters.get("site"))
        site_match = f"COALESCE({PO_SITE_KEY_SQL} = ANY(${{i}}::text[]), FALSE)"
        today = _parse_date(filters.get("today_date"), "today_date")
        if section == "site":
            if sites:
                _add(site_match, sites)
            else:
                conditions.append("FALSE")
            conditions.append(f"NOT ({_COMPLETE_PREDICATE})")
        elif section == "today":
            if today is not None:
                _add("po_date = ${i}", today)
            else:
                conditions.append("po_date = CURRENT_DATE")
        else:
            if today is not None:
                _add("po_date IS DISTINCT FROM ${i}", today)
            if section == "pending" and sites:
                _add(f"NOT {site_match}", sites)
            conditions.append(
                f"({_COMPLETE_PREDICATE})"
                if section == "completed"
                else f"NOT ({_COMPLETE_PREDICATE})"
            )

    # Visibility
    if not include_deleted:
        conditions.append("deleted_at IS NULL")

    # Site scope (po_site_scope): leave out POs for another warehouse.
    if hidden_sites:
        _add(f"NOT COALESCE({PO_SITE_KEY_SQL} = ANY(${{i}}::text[]), FALSE)", hidden_sites)

    # Entity scope (admin → None; non-admin → restricted to allowed list)
    if entity_scope is not None:
        if not entity_scope:
            # Empty scope → see nothing
            conditions.append("FALSE")
        else:
            idx += 1
            conditions.append(f"entity = ANY(${idx}::text[])")
            params.append(list(entity_scope))

    where_sql = " AND ".join(conditions) if conditions else "TRUE"
    return where_sql, params


def list_page_sql(where_sql: str, sort_col: str, sort_dir: str, n_params: int,
                  sites_last: bool = False) -> str:
    """One page of GET /api/v1/po: each header row plus when its first and last
    boxes were entered (first_received_at, last_received_at). sort_col and sort_dir come from parse_sort's
    allowlist, never from the request as given; LIMIT and OFFSET are the two
    parameters after build_where's n_params. With `sites_last`, a third one holds
    the site keys whose POs come after all the others, whatever the sort."""
    site_order = (
        f"COALESCE({PO_SITE_KEY_SQL} = ANY(${n_params + 3}::text[]), FALSE), "
        if sites_last else ""
    )
    return f"""
        SELECT po_header.*, {_LAST_RECEIVED_SQL} AS last_received_at,
               {_FIRST_RECEIVED_SQL} AS first_received_at
          FROM po_header
         WHERE {where_sql}
         ORDER BY {site_order}{sort_col} {sort_dir} NULLS LAST, transaction_no
         LIMIT ${n_params + 1} OFFSET ${n_params + 2}
    """


def article_totals_sql(where_sql: str) -> str:
    """GET /api/v1/po/article-totals: one row per article over the POs that
    build_where's `where_sql` selects (the list's filters). The article is the
    line's matched name, else Tally's particulars; names that differ only in
    case or spaces are one article, shown as the first PO (by transaction no.)
    spells it. Received = the boxes in, as receipt_match.LINE_RECEIPT_SQL counts
    them; still to receive = each line's PO weight less its boxes, never below
    0, summed — so one over-received PO does not hide another's shortfall."""
    return f"""
        WITH h AS (SELECT transaction_no FROM po_header WHERE {where_sql}),
        l AS (
            SELECT l.transaction_no, l.line_number,
                   regexp_replace(btrim(COALESCE(NULLIF(btrim(l.sku_name), ''), l.particulars, '')),
                                  '\\s+', ' ', 'g') AS article,
                   NULLIF(btrim(l.uom), '') AS uom, l.po_weight, l.pack_count,
                   COALESCE(r.rec_wt, 0) AS rec_wt, r.counted, COALESCE(r.n_boxes, 0) AS n_boxes
              FROM po_line l
              JOIN h ON h.transaction_no = l.transaction_no
              LEFT JOIN LATERAL (
                  SELECT SUM(b.net_weight) AS rec_wt, SUM(b.count) AS counted, COUNT(b.box_id) AS n_boxes
                    FROM po_box b
                   WHERE b.transaction_no = l.transaction_no AND b.line_number = l.line_number
              ) r ON TRUE
        )
        SELECT (array_agg(article ORDER BY transaction_no, line_number))[1] AS article,
               string_agg(DISTINCT uom, ', ' ORDER BY uom) AS uom,
               COUNT(DISTINCT transaction_no) AS po_count,
               SUM(po_weight) AS ordered_weight,
               SUM(rec_wt) AS received_weight,
               SUM(GREATEST(COALESCE(po_weight, 0) - rec_wt, 0)) AS pending_weight,
               SUM(pack_count) AS ordered_count,
               SUM(counted) AS received_count,
               SUM(n_boxes) AS received_boxes
          FROM l
         GROUP BY lower(article)
         ORDER BY lower(article)
    """


def article_total_row(r) -> dict:
    """An article_totals_sql row as PoArticleTotal's fields."""
    num = lambda v: float(v) if v is not None else None  # noqa: E731
    return {
        "article": r["article"] or "(no article name)",
        "uom": r["uom"],
        "po_count": int(r["po_count"]),
        "ordered_weight": num(r["ordered_weight"]),
        "received_weight": float(r["received_weight"] or 0),
        "pending_weight": float(r["pending_weight"] or 0),
        "ordered_count": num(r["ordered_count"]),
        "received_count": int(r["received_count"]) if r["received_count"] is not None else None,
        "received_boxes": int(r["received_boxes"] or 0),
    }


def to_iso_date(v: Any) -> str | None:
    if v is None:
        return None
    if hasattr(v, "isoformat"):
        try:
            return v.isoformat()
        except (TypeError, ValueError):
            return str(v)
    return str(v)


def to_iso_ts(v: Any) -> str | None:
    if v is None:
        return None
    if hasattr(v, "isoformat"):
        try:
            return v.isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError):
            return str(v)
    return str(v)


def header_row_to_listitem(row) -> dict:
    """Project a po_header asyncpg.Record into the PoListItem dict shape."""
    def _f(v):
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    return {
        "transaction_no": row["transaction_no"],
        "entity": row["entity"],
        "po_number": row["po_number"],
        "po_date": to_iso_date(row["po_date"]),
        "voucher_type": row["voucher_type"],
        "order_reference_no": row["order_reference_no"],
        "narration": row["narration"],
        "vendor_supplier_name": row["vendor_supplier_name"],
        "consignee_address": row["consignee_address"] if "consignee_address" in row.keys() else None,
        "consignee_site": consignee_site(row["consignee_address"])
        if "consignee_address" in row.keys() else None,
        "site": po_site(row["warehouse"] if "warehouse" in row.keys() else None,
                        row["consignee_address"] if "consignee_address" in row.keys() else None),
        "supplier_id": row["supplier_id"] if "supplier_id" in row.keys() else None,
        "status": row["status"] if "status" in row.keys() else None,
        "last_received_at": to_iso_ts(row["last_received_at"])
        if "last_received_at" in row.keys() else None,
        "first_received_at": to_iso_ts(row["first_received_at"])
        if "first_received_at" in row.keys() else None,
        "gross_total": _f(row["gross_total"]),
        "total_amount": _f(row["total_amount"]),
        "sgst_amount": _f(row["sgst_amount"]),
        "cgst_amount": _f(row["cgst_amount"]),
        "igst_amount": _f(row["igst_amount"]),
        "round_off": _f(row["round_off"]),
        "freight_transport_local": _f(row["freight_transport_local"]),
        "apmc_tax": _f(row["apmc_tax"]),
        "packing_charges": _f(row["packing_charges"]),
        "freight_transport_charges": _f(row["freight_transport_charges"]),
        "loading_unloading_charges": _f(row["loading_unloading_charges"]),
        "other_charges_non_gst": _f(row["other_charges_non_gst"]),
        "deleted_at": to_iso_ts(row["deleted_at"]) if "deleted_at" in row.keys() else None,
    }


# The Stores team's receiving details on po_header (the Material In inward
# form), plus the approval. Material In's expanded row shows them.
_RECEIVING_FIELDS: tuple[str, ...] = (
    "warehouse", "source_location", "customer_party_name", "invoice_number",
    "challan_number", "lr_number", "vehicle_number", "transporter_name",
    "inward_authority", "purchased_by", "grn_number", "system_grn_date",
    "approved_by", "approved_at",
)


def receiving_details(row) -> dict:
    """The receiving details of a po_header record; a blank one is None."""
    out: dict[str, Any] = {}
    for f in _RECEIVING_FIELDS:
        v = row.get(f)
        if f in ("system_grn_date", "approved_at"):
            v = to_iso_ts(v)
        out[f] = v.strip() or None if isinstance(v, str) else v
    return out


def line_row_to_dict(row) -> dict:
    def _f(v):
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    return {
        "transaction_no": row["transaction_no"],
        "line_number": row["line_number"],
        "sku_name": row["sku_name"],
        "uom": row["uom"],
        "pack_count": int(row["pack_count"]) if row["pack_count"] is not None else None,
        "po_weight": _f(row["po_weight"]),
        "rate": _f(row["rate"]),
        "amount": _f(row["amount"]),
        "particulars": row["particulars"],
        "item_category": row["item_category"],
        "sub_category": row["sub_category"],
        "item_type": row["item_type"],
        "sales_group": row["sales_group"],
        "gst_rate": _f(row["gst_rate"]),
        "match_score": _f(row["match_score"]),
        "match_source": row["match_source"] if "match_source" in row.keys() else None,
    }
