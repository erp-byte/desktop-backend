"""Which site a PO is for: the Warehouse its inward is booked to (po_header.
warehouse, set on Material In's inward form); until one is saved, the plant
read off the start of its consignee address. The user decided on 2026-12-03 that
the Warehouse wins: a PO addressed to W-202 but received into Eskimo is Eskimo's.
po_site() / po_site_key() / PO_SITE_KEY_SQL give it; Material In's Site column,
site section and site scope (po_site_scope) all go by it.

The address alone:

Tally's consignee address opens with the plant code -- "W-202(A), MIDC,, ...",
"A-185 , MIDC ...", "A-68 , Plot No-68,, ..." -- and once as "Plot No. W202A,
...". The code is one letter and a number, optionally after "Plot No.". Its
site key (upper case, punctuation dropped: "W202", "A185", "A68") is compared
against the scope keys of the sites asked for, so every spelling of a site in
the shared site table counts.

The same rule exists twice: CONSIGNEE_SITE_KEY_SQL / PO_SITE_KEY_SQL for WHERE
clauses and consignee_site() / po_site_key() for the API projection.
tests/services/test_po_consignee_site.py keeps the two in step.
"""

from __future__ import annotations

import re

from app.core.sites import canonical_site, site_key, site_kind
from app.core.warehouse_scope import WAREHOUSE_NORM_SQL

_PATTERN = r"^\s*(?:plot\s*no\.?\s*)?([a-z]\s*-?\s*[0-9]+)"
_RE = re.compile(_PATTERN, re.IGNORECASE)

# Site key of po_header.consignee_address, NULL when it opens with no plant code.
CONSIGNEE_SITE_KEY_SQL = (
    "upper(regexp_replace((regexp_match(consignee_address, "
    f"'{_PATTERN}', 'i'))[1], '[^A-Za-z0-9]', '', 'g'))"
)


def consignee_site_key(address: str | None) -> str | None:
    """'W202' for 'W-202(A), MIDC,, ...'; None when no plant code opens it."""
    m = _RE.match(address or "")
    return site_key(m.group(1)) if m else None


def consignee_site(address: str | None) -> str | None:
    """The canonical site the address is for ('W202', 'A185', 'A68'), or None
    when it opens with no plant code or with one the site table doesn't know."""
    key = consignee_site_key(address)
    if not key or site_kind(key) == "unknown":
        return None
    return canonical_site(key)


def po_site_key(warehouse: str | None, address: str | None) -> str | None:
    """The PO's site key: its inward Warehouse's ('ESKIMO' for 'Eskimo'), else
    its consignee address's; None when neither names one."""
    return site_key(warehouse) or consignee_site_key(address)


def po_site(warehouse: str | None, address: str | None) -> str | None:
    """The site the PO is for, by canonical name: the Warehouse its inward is
    booked to (a spelling the site table doesn't know is shown as typed), else
    the plant its consignee address names (consignee_site)."""
    if site_key(warehouse):
        return canonical_site(warehouse)
    return consignee_site(address)


def po_site_key_sql(table: str = "") -> str:
    """PO_SITE_KEY_SQL with its columns qualified by `table` ('h' -> h.warehouse)."""
    prefix = f"{table}." if table else ""
    return (
        f"COALESCE(NULLIF({WAREHOUSE_NORM_SQL(prefix + 'warehouse')}, ''), "
        f"{CONSIGNEE_SITE_KEY_SQL.replace('consignee_address', prefix + 'consignee_address')})"
    )


# Site key of a po_header row (po_site_key in SQL), NULL when it has none.
PO_SITE_KEY_SQL = po_site_key_sql()
