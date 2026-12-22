"""Carton label master (migrations 143, 144, 151, 152, 155): per-(customer, article) data for
the shipper-carton stickers printed from a job card's packaging (FG) card.

The ERP knows the article, the customer and the packing date; it does not know
what the customer's carton sticker needs on top of that — the name as printed,
MRP, packets per carton, shelf life, and for imported fruit the importer block
and EAN-13. This table holds exactly that, one row per customer + article.

Three customers have sticker formats, four layouts between them:

    DMart (Avenue Supermarts)
    dmart_brand  DMart's own brands (Healthy Choice, Premia): batch / packing
                 date / use-by, name, "M.R.P. ... Each x N packets", net weight,
                 packed-by block, DMart's customer-care e-mail and phone.
    imported     Imported dried fruit packed and marketed by Candor: importer
                 block with its FSSAI licence, country of origin, net quantity,
                 batch / dates, EAN-13 barcode, handling icons. No MRP line.

    Del Monte Foods (migration 144)
    delmonte     Candor's sticker for Del Monte cartons: the title, "Marketed by"
                 / "Packed at" / "Imported by" blocks each with an FSSAI licence,
                 country of origin, storage, net quantity, batch / dates, EAN-13,
                 QR, stacking and handling marks, veg mark. Every block is per
                 article (all editable), so one layout serves every Del Monte
                 article. No MRP line.

    Apollo Healthco (migration 151)
    apollo       The plain white sticker on Apollo's printed cartons (photo of
                 18 Dec 2026, Arabian Dates 500 g): the name, BATCH NO, PKG.
                 DATE, EXP. DATE and "NET QTY : 24 NOS* 500 = 12KG", veg mark.
                 4 x 2 in. No MRP, no EAN; the name is one line.

    The label files of 20 Dec 2026 (migration 152)
    trent_mrp    Trent's carton label: NON-RETAIL CONTAINER, name, article no.,
                 net quantity, "MRP ₹ <per packet x packets>", batch / dates,
                 EAN-13, "PROCESSED & PACKED BY" and "MARKETED BY" blocks.
    trent_loose  Trent's loose articles (Ez / Ex … Loose): the same frame
                 without MRP and marketer, with origin and, where the article
                 has them, ingredients. One packet prints the unit-pack label.
    copack       Candor's carton label for a brand Candor packs (Natch, Alpino,
                 Bajo): the imported layout with a "Marketed By" block in place
                 of "Imported By".
    candor_own   The same label for Candor's own goods: no marketer, no EAN,
                 the complaints lines instead.
    bulk         Bulk pack: name, batch / dates / net quantity, licence,
                 complaints lines, Candor's address.
    compact      4 x 2 in, four lines: name x packets, packing date, use by,
                 batch.
    more_munchin 4 x 2 in More Munch In sticker: five lines, FSSAI licence and
                 the packed-by block.
    hoh_loose    Handful of Health's loose label, with their item code as a
                 Code 128 barcode.
    delmonte_wholesale / eatrite / noice
                 Three finished artworks (Del Monte Royal Arabian Fard Dates
                 wholesale pack, EatRite Fard Dates, Noice): only net quantity,
                 batch and dates change (Noice also the product name).

    ship_to / importer_text (migration 155)
                 A delivery-address label (consignee, phone, company and
                 address — no product on it) and an importer's all-text label
                 for goods sold on in their import carton (name, ingredients,
                 net weight, batch, production / expiry month, producer,
                 importer block and FSSAI licence).

Rows under the customer 'candor' are not tied to a customer: a job card whose
customer has no row for its article prints the article's 'candor' row (own
label, bulk).

The MRP is optional on every layout (migration 162, 22 Dec 2026). The two that
print it (dmart_brand, trent_mrp) used to refuse a row without one; such a row
now saves and its sticker leaves the MRP line off.

The service is HTTP-agnostic: functions return plain dicts, and a refusal is
{"error": code, "message": ..., "details": ...} for the router to map.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

import asyncpg

from app.core.helpers import normalise_key

# ── Customers ────────────────────────────────────────────────────────────────
# customer_key -> how job_card_v2.customer_name spells it. DMart appears on SOs
# as "Avenue Supermarts Limited (<DC>)" in a dozen spellings, and sometimes as
# "D-Mart" / "DMart"; the same rule as the frontend's box label (boxLabel.ts).
CUSTOMERS: dict[str, dict[str, Any]] = {
    "dmart": {
        "label": "DMart (Avenue Supermarts)",
        "pattern": re.compile(r"avenue\s*super\s*marts?|\bd\s*-?\s*mart\b", re.I),
        # The same rule for Postgres `~*`, whose word boundary is \y — in a
        # Postgres regex \b is a BACKSPACE, so the Python pattern would never
        # match "D-Mart" there.
        "sql_pattern": r"avenue\s*super\s*marts?|\yd\s*-?\s*mart\y",
        "formats": ("dmart_brand", "imported", "compact"),
    },
    # "DEL MONTE FOODS PRIVATE LIMITED" on SOs; articles spell it "Del monte" /
    # "Delmonte".
    "delmonte": {
        "label": "Del Monte Foods",
        "pattern": re.compile(r"\bdel\s*-?\s*monte\b", re.I),
        "sql_pattern": r"\ydel\s*-?\s*monte\y",
        "formats": ("delmonte", "delmonte_wholesale"),
    },
    # "APOLLO HEALTHCO LIMITED" on SOs; its article "Apollo Life Arabian Dates
    # 500g".
    "apollo": {
        "label": "Apollo Healthco",
        "pattern": re.compile(r"\bapollo\b", re.I),
        "sql_pattern": r"\yapollo\y",
        "formats": ("apollo",),
    },
    # "TRENT HYPERMARKET PRIVATE LIMITED" on SOs (Fabsta packs, Ez loose).
    "trent": {
        "label": "Trent Hypermarket",
        "pattern": re.compile(r"\btrent\b", re.I),
        "sql_pattern": r"\ytrent\y",
        "formats": ("trent_mrp", "trent_loose"),
    },
    # Brands Candor packs for their marketer: "NATCH PRODUCTS AND SERVICES
    # PRIVATE LIMITED", Alpino Health Foods, Bajo Foods.
    "copack": {
        "label": "Co-packed brands (Natch, Alpino, Bajo)",
        "pattern": re.compile(r"\b(?:natch|alpino|bajo)\b", re.I),
        "sql_pattern": r"\y(natch|alpino|bajo)\y",
        "formats": ("copack",),
    },
    # "More Retail Private Limited (Bangalore)"; formerly Aditya Birla Retail.
    "more": {
        "label": "More Retail",
        "pattern": re.compile(r"\bmore\s+retail\b|\baditya\s+birla\s+retail\b|\babrl\b", re.I),
        "sql_pattern": r"\ymore\s+retail\y|\yaditya\s+birla\s+retail\y|\yabrl\y",
        "formats": ("more_munchin", "compact"),
    },
    # "Handful of Health Private Limited (Maharashtra)".
    "handful": {
        "label": "Handful of Health",
        "pattern": re.compile(r"\bhandful\s+of\s+health\b", re.I),
        "sql_pattern": r"\yhandful\s+of\s+health\y",
        "formats": ("hoh_loose",),
    },
    # "M/S MEDPLUS HEALTH SERVICES LIMITED" (EatRite).
    "medplus": {
        "label": "MedPlus (EatRite)",
        "pattern": re.compile(r"\bmed\s*plus\b", re.I),
        "sql_pattern": r"\ymed\s*plus\y",
        "formats": ("eatrite",),
    },
    # "SCOOTSY LOGISTICS PRIVATE LIMITED, HYDERABAD" (Noice).
    "scootsy": {
        "label": "Scootsy (Noice)",
        "pattern": re.compile(r"\bscootsy\b", re.I),
        "sql_pattern": r"\yscootsy\y",
        "formats": ("noice",),
    },
    # Not a customer on job cards (no pattern): Candor's own label and bulk
    # packs, printed for whoever the card's customer is when that customer has
    # no row of its own for the article.
    "candor": {
        "label": "Candor own label / bulk (any customer)",
        "pattern": None,
        "sql_pattern": None,
        "formats": ("candor_own", "bulk", "compact", "importer_text", "ship_to"),
    },
}

# The customer whose rows any job card falls back to.
OWN_LABEL_KEY = "candor"

LABEL_FORMATS = ("dmart_brand", "imported", "delmonte", "apollo",
                 "trent_mrp", "trent_loose", "copack", "candor_own", "bulk",
                 "compact", "more_munchin", "hoh_loose",
                 "delmonte_wholesale", "eatrite", "noice",
                 "importer_text", "ship_to")

# What a layout of migration 152 cannot print without: column -> what to call
# it in a refusal. (The four older layouts keep their own rules in _check_row.)
_PACKER = (("packer_name", "who packs it"), ("packer_address", "the packing unit's address"),
           ("packer_fssai", "the packing unit's FSSAI licence no."))
_MARKETER = (("marketer_name", "who it is marketed by"), ("marketer_address", "the marketer's address"),
             ("marketer_fssai", "the marketer's FSSAI licence no."))
_EAN = (("ean_code", "the EAN-13"),)
FORMAT_NEEDS: dict[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "trent_mrp": ("A Trent MRP label", (("article_no", "Trent's article no."),
                                        *_EAN, *_PACKER, *_MARKETER)),
    "trent_loose": ("A Trent loose label", (("article_no", "Trent's article no."), *_EAN, *_PACKER)),
    "copack": ("A co-packed carton label", (*_EAN, *_PACKER, *_MARKETER)),
    "candor_own": ("Candor's own carton label", _PACKER),
    "bulk": ("A bulk pack label", _PACKER),
    "more_munchin": ("A More Munch In sticker", _PACKER),
    "hoh_loose": ("A Handful of Health loose label", (("article_no", "their item code (the barcode)"),
                                                     *_PACKER, *_MARKETER)),
    "compact": ("The four-line sticker", ()),
    "delmonte_wholesale": ("The Del Monte wholesale pack label", ()),
    "eatrite": ("The EatRite label", ()),
    "noice": ("The Noice label", ()),
    "importer_text": ("An importer's label", (("importer_name", "the importer's name"),
                                              ("importer_address", "the importer's address"),
                                              ("importer_fssai", "the importer's FSSAI licence no."))),
    "ship_to": ("A ship-to label", (("marketer_name", "the company it ships to"),
                                    ("marketer_address", "the delivery address"))),
}

# Code 128 set B, which the Handful of Health item code is printed in.
_CODE128_B = re.compile(r"[\x20-\x7e]{1,20}")

# A block's address, the title and the storage lines get two lines each on the
# Del Monte sticker (fixed positions); more would print over the next block.
MAX_LINES = 2

# Columns a caller may set. label_id / created_at / updated_* are the server's.
_WRITABLE = (
    "fg_sku_name", "label_format", "name_on_label", "pack_size_g",
    "packets_per_carton", "mrp", "shelf_life_months", "importer_name",
    "importer_address", "importer_fssai", "country_of_origin", "ean_code",
    "marketer_name", "marketer_address", "marketer_fssai",
    "packer_name", "packer_address", "packer_fssai", "storage_text",
    "article_no", "ingredients", "packer_caption",
    "is_active",
)

# Free-text columns: trimmed, inner newlines kept (address / title lines).
_TEXT_COLS = (
    "name_on_label", "importer_name", "importer_fssai", "country_of_origin",
    "importer_address", "marketer_name", "marketer_address", "marketer_fssai",
    "packer_name", "packer_address", "packer_fssai", "storage_text",
    "article_no", "ingredients", "packer_caption",
)

_COLUMNS = (
    "label_id, customer_key, fg_sku_name, label_format, name_on_label, "
    "pack_size_g, packets_per_carton, mrp, shelf_life_months, importer_name, "
    "importer_address, importer_fssai, country_of_origin, ean_code, "
    "marketer_name, marketer_address, marketer_fssai, packer_name, packer_address, "
    "packer_fssai, storage_text, article_no, ingredients, packer_caption, "
    "is_active, created_at, updated_at, updated_by"
)

# The same fold bom_write_service uses (_NORM_FG_SQL), for reading names off
# job_card_v2 / so_line, whose stored spellings carry NBSP and doubled spaces.
_NORM_SQL = "btrim(regexp_replace(replace(lower({col}), chr(160), ' '), '\\s+', ' ', 'g'))"


def _err(code: str, message: str, **details) -> dict:
    return {"error": code, "message": message, "details": details or None}


def customer_key_for(customer_name: Any) -> str | None:
    """'dmart' for any Avenue Supermarts / D-Mart spelling, 'delmonte' for Del
    Monte, 'apollo' for Apollo Healthco, else None."""
    name = normalise_key(customer_name)
    if not name:
        return None
    for key, c in CUSTOMERS.items():
        if c["pattern"] is not None and c["pattern"].search(name):
            return key
    return None


def ean13_valid(code: str) -> bool:
    """13 digits whose last is the GS1 check digit of the first 12."""
    if not re.fullmatch(r"\d{13}", code or ""):
        return False
    digits = [int(c) for c in code]
    total = sum(d * (3 if i % 2 else 1) for i, d in enumerate(digits[:12]))
    return (10 - total % 10) % 10 == digits[12]


def _serialise(row: Any) -> dict:
    d = dict(row)
    for k in ("pack_size_g", "mrp"):
        if isinstance(d.get(k), Decimal):
            d[k] = float(d[k])
    for k in ("created_at", "updated_at"):
        if d.get(k) is not None and hasattr(d[k], "isoformat"):
            d[k] = d[k].isoformat()
    return d


def _text(v: Any) -> str | None:
    """Trimmed text, '' -> None. Keeps inner newlines (importer address lines)."""
    if v is None:
        return None
    lines = [normalise_key(x) for x in str(v).replace("\r\n", "\n").split("\n")]
    out = "\n".join(x for x in lines if x)
    return out or None


def _number(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        n = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return n if n.is_finite() else None


def _clean(payload: dict, *, partial: bool) -> tuple[dict, dict | None]:
    """Normalise and validate the writable fields present in `payload`.

    Returns (row, error). For a create (partial=False) the required fields must
    all be there; for a PATCH only what was sent is checked here — the combined
    row is checked again by _check_row once merged with the stored one.
    """
    row: dict[str, Any] = {}
    for k in _WRITABLE:
        if k not in payload:
            continue
        v = payload[k]
        if k == "fg_sku_name":
            row[k] = normalise_key(v)
        elif k in _TEXT_COLS:
            row[k] = _text(v)
        elif k == "ean_code":
            row[k] = re.sub(r"\s+", "", str(v)) if v not in (None, "") else None
        elif k in ("pack_size_g", "mrp"):
            n = _number(v)
            if v not in (None, "") and n is None:
                return {}, _err("invalid_number", f"{k} must be a number", field=k)
            row[k] = n
        elif k in ("packets_per_carton", "shelf_life_months"):
            n = _number(v)
            if n is None or n != n.to_integral_value():
                return {}, _err("invalid_number", f"{k} must be a whole number", field=k)
            row[k] = int(n)
        elif k == "label_format":
            row[k] = (str(v).strip().lower() if v is not None else None)
        elif k == "is_active":
            row[k] = bool(v)
    if not partial:
        for k in ("fg_sku_name", "label_format", "name_on_label", "pack_size_g",
                  "packets_per_carton", "shelf_life_months"):
            if row.get(k) in (None, ""):
                return {}, _err("missing_field", f"{k} is required", field=k)
    return row, None


def _lines(v: Any) -> int:
    return len([x for x in str(v or "").split("\n") if x.strip()])


def _check_row(r: dict, customer_key: str) -> dict | None:
    """Rules on the whole row (create, or stored row + PATCH)."""
    if not r.get("fg_sku_name"):
        return _err("missing_field", "fg_sku_name is required", field="fg_sku_name")
    if not r.get("name_on_label"):
        return _err("missing_field", "name_on_label is required", field="name_on_label")
    if r.get("label_format") not in LABEL_FORMATS:
        return _err("invalid_format", f"label_format must be one of {', '.join(LABEL_FORMATS)}",
                    field="label_format")
    allowed = CUSTOMERS[customer_key]["formats"]
    if r["label_format"] not in allowed:
        return _err("invalid_format",
                    f"{CUSTOMERS[customer_key]['label']} stickers use the {', '.join(allowed)} layout",
                    field="label_format")
    pack = r.get("pack_size_g")
    if pack is None or Decimal(str(pack)) <= 0:
        return _err("invalid_number", "pack_size_g must be more than 0", field="pack_size_g")
    packets = r.get("packets_per_carton")
    if packets is None or not 1 <= int(packets) <= 1000:
        return _err("invalid_number", "packets_per_carton must be 1 to 1000", field="packets_per_carton")
    months = r.get("shelf_life_months")
    if months is None or not 1 <= int(months) <= 60:
        return _err("invalid_number", "shelf_life_months must be 1 to 60", field="shelf_life_months")
    # The MRP is optional on every layout (22 Dec 2026; DMart-brand and Trent
    # MRP rows used to need one). A row without it saves, and its sticker
    # prints without the MRP line. A figure that is given must still be > 0.
    mrp = r.get("mrp")
    if mrp is not None and Decimal(str(mrp)) <= 0:
        return _err("invalid_number", "mrp must be more than 0", field="mrp")
    ean = r.get("ean_code")
    if ean is not None and not ean13_valid(ean):
        return _err("invalid_ean", "EAN must be 13 digits with a correct check digit", field="ean_code")
    if r["label_format"] == "imported":
        for k, what in (("importer_name", "the importer's name"),
                        ("importer_address", "the importer's address"),
                        ("importer_fssai", "the importer's FSSAI licence no."),
                        ("ean_code", "the EAN-13")):
            if not r.get(k):
                return _err("missing_field", f"An imported-fruit sticker needs {what}", field=k)
    if r["label_format"] == "delmonte":
        for k, what in (("marketer_name", "who it is marketed by"),
                        ("marketer_address", "the marketer's address"),
                        ("marketer_fssai", "the marketer's FSSAI licence no."),
                        ("packer_name", "where it is packed"),
                        ("packer_address", "the packing unit's address"),
                        ("packer_fssai", "the packing unit's FSSAI licence no."),
                        ("ean_code", "the EAN-13")):
            if not r.get(k):
                return _err("missing_field", f"A Del Monte sticker needs {what}", field=k)
        # "Imported by" is optional (not every article is imported), but whole.
        given = [k for k in ("importer_name", "importer_address", "importer_fssai") if r.get(k)]
        if given and len(given) < 3:
            missing = next(k for k in ("importer_name", "importer_address", "importer_fssai") if not r.get(k))
            return _err("missing_field", "Fill the whole \"Imported by\" block or leave it empty", field=missing)
        for k, what in (("name_on_label", "The title"), ("marketer_address", "The marketer's address"),
                        ("packer_address", "The packing unit's address"),
                        ("importer_address", "The importer's address"), ("storage_text", "Storage")):
            if _lines(r.get(k)) > MAX_LINES:
                return _err("too_many_lines", f"{what} fits on {MAX_LINES} lines of the sticker", field=k)
    if r["label_format"] == "apollo" and _lines(r.get("name_on_label")) > 1:
        return _err("too_many_lines", "The name fits on one line of the Apollo sticker", field="name_on_label")
    if r["label_format"] in FORMAT_NEEDS:
        what, needs = FORMAT_NEEDS[r["label_format"]]
        for k, name in needs:
            if r.get(k) in (None, ""):
                return _err("missing_field", f"{what} needs {name}", field=k)
        if _lines(r.get("name_on_label")) > 1:
            return _err("too_many_lines", "The name fits on one line of this sticker", field="name_on_label")
        if r["label_format"] == "hoh_loose" and not _CODE128_B.fullmatch(str(r.get("article_no") or "")):
            return _err("invalid_code", "The item code is 1 to 20 plain letters, digits or signs",
                        field="article_no")
    return None


# ── Reads ────────────────────────────────────────────────────────────────────

async def list_labels(conn, customer_key: str, *, include_inactive: bool = False) -> dict:
    where = "customer_key = $1" + ("" if include_inactive else " AND is_active")
    rows = await conn.fetch(
        f"SELECT {_COLUMNS} FROM carton_label_master WHERE {where} "
        "ORDER BY lower(fg_sku_name)", customer_key)
    return {"customer_key": customer_key,
            "customer_label": CUSTOMERS[customer_key]["label"],
            "labels": [_serialise(r) for r in rows]}


async def missing_articles(conn, customer_key: str) -> list[str]:
    """Articles this customer's job cards or SO lines carried in the last 180
    days that have no ACTIVE master row — what to add next. Bulk / non-pack
    lines are left to the caller to skip; this is a prompt, not a rule."""
    pattern = CUSTOMERS[customer_key]["sql_pattern"]
    if pattern is None:      # 'candor': rows for any customer, nothing to prompt
        return []
    rows = await conn.fetch(
        f"""
        WITH seen AS (
            SELECT fg_sku_name AS name FROM job_card_v2
             WHERE customer_name ~* $1 AND created_at >= now() - interval '180 days'
            UNION
            SELECT l.sku_name FROM so_line l JOIN so_header h ON h.so_id = l.so_id
             WHERE h.customer_name ~* $1 AND h.so_date >= (now() - interval '180 days')::date
        )
        SELECT {_NORM_SQL.format(col='s.name')} AS norm, min(s.name) AS name
          FROM seen s
         WHERE s.name IS NOT NULL AND btrim(s.name) <> ''
           AND NOT EXISTS (
               SELECT 1 FROM carton_label_master m
                WHERE m.customer_key = $2 AND m.is_active
                  AND lower(m.fg_sku_name) = {_NORM_SQL.format(col='s.name')})
         GROUP BY 1
         ORDER BY 1
        """, pattern, customer_key)
    return [normalise_key(r["name"]) for r in rows]


async def _row_for(conn, customer_name: Any, fg_sku_name: Any) -> tuple[str | None, Any]:
    """(customer key, active master row) for a job card's customer + article.

    The customer's own row first; failing that the article's 'candor' row (own
    label / bulk, whoever buys it). The key is the row's when one is found, else
    the customer's (None when the customer has no sticker format)."""
    key = customer_key_for(customer_name)
    article = normalise_key(fg_sku_name)
    for k in ([key] if key else []) + [OWN_LABEL_KEY]:
        row = await conn.fetchrow(
            f"SELECT {_COLUMNS} FROM carton_label_master "
            "WHERE customer_key = $1 AND lower(fg_sku_name) = lower($2) AND is_active",
            k, article)
        if row is not None:
            return k, row
    return key, None


async def label_for_job_card(conn, job_card_id: int) -> dict | None:
    """What the packaging card's carton sticker needs: the card, its customer
    (resolved to a key) and the active master row for its article. None when
    the job card does not exist. `label` is None when the customer has no
    sticker format, the article has no row yet, or migration 143 has not been
    run on this database — `reason` says which."""
    jc = await conn.fetchrow(
        "SELECT job_card_id, fg_sku_name, customer_name, entity, output_kind "
        "FROM job_card_v2 WHERE job_card_id = $1", job_card_id)
    if jc is None:
        return None
    key = customer_key_for(jc["customer_name"])
    out = {
        "job_card_id": jc["job_card_id"],
        "fg_sku_name": jc["fg_sku_name"],
        "customer_name": jc["customer_name"],
        "entity": jc["entity"],
        "output_kind": jc["output_kind"],
        "customer_key": key,
        "customer_label": CUSTOMERS[key]["label"] if key else None,
        "label": None,
        "reason": None,
    }
    try:
        found_key, row = await _row_for(conn, jc["customer_name"], jc["fg_sku_name"])
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError):
        # Backend deployed before migration 143 (no table), 144 (no Del Monte
        # columns) or 152 (no article no. / ingredients): say so on the card
        # instead of a 500 the operator can do nothing with. A customer with no
        # sticker format stays hidden, as before.
        out["reason"] = "master_not_installed" if key else "no_format_for_customer"
        return out
    if row is None:
        out["reason"] = "article_not_set_up" if key else "no_format_for_customer"
    else:
        out["customer_key"] = found_key
        out["customer_label"] = CUSTOMERS[found_key]["label"]
        out["label"] = _serialise(row)
    return out


# ── Writes ───────────────────────────────────────────────────────────────────

async def create_label(conn, customer_key: str, payload: dict, *, actor: str) -> dict:
    row, err = _clean(payload, partial=False)
    if err:
        return err
    row.setdefault("is_active", True)
    err = _check_row(row, customer_key)
    if err:
        return err
    existing = await conn.fetchrow(
        "SELECT label_id FROM carton_label_master "
        "WHERE customer_key = $1 AND lower(fg_sku_name) = lower($2)",
        customer_key, row["fg_sku_name"])
    if existing is not None:
        return _err("already_exists",
                    f"{row['fg_sku_name']} already has a carton label — edit that one",
                    label_id=existing["label_id"])
    cols = ["customer_key", *row.keys(), "updated_by"]
    vals = [customer_key, *row.values(), actor]
    ph = ", ".join(f"${i}" for i in range(1, len(vals) + 1))
    try:
        created = await conn.fetchrow(
            f"INSERT INTO carton_label_master ({', '.join(cols)}) VALUES ({ph}) "
            f"RETURNING {_COLUMNS}", *vals)
    except asyncpg.UniqueViolationError:
        # Two saves raced past the probe above.
        return _err("already_exists",
                    f"{row['fg_sku_name']} already has a carton label — edit that one")
    return {"label": _serialise(created)}


async def update_label(conn, label_id: int, payload: dict, *, actor: str) -> dict | None:
    """PATCH: only the fields sent change. None when the row does not exist."""
    current = await conn.fetchrow(
        f"SELECT {_COLUMNS} FROM carton_label_master WHERE label_id = $1 FOR UPDATE",
        label_id)
    if current is None:
        return None
    changes, err = _clean(payload, partial=True)
    if err:
        return err
    if not changes:
        return {"label": _serialise(current)}
    merged = {**dict(current), **changes}
    err = _check_row(merged, current["customer_key"])
    if err:
        return err
    if "fg_sku_name" in changes and changes["fg_sku_name"].lower() != current["fg_sku_name"].lower():
        clash = await conn.fetchrow(
            "SELECT label_id FROM carton_label_master "
            "WHERE customer_key = $1 AND lower(fg_sku_name) = lower($2) AND label_id <> $3",
            current["customer_key"], changes["fg_sku_name"], label_id)
        if clash is not None:
            return _err("already_exists",
                        f"{changes['fg_sku_name']} already has a carton label",
                        label_id=clash["label_id"])
    sets = [f"{k} = ${i}" for i, k in enumerate(changes, start=2)]
    n = len(changes) + 2
    sets += [f"updated_by = ${n}", "updated_at = now()"]
    try:
        updated = await conn.fetchrow(
            f"UPDATE carton_label_master SET {', '.join(sets)} WHERE label_id = $1 "
            f"RETURNING {_COLUMNS}", label_id, *changes.values(), actor)
    except asyncpg.UniqueViolationError:
        return _err("already_exists", "Another row already has that article")
    return {"label": _serialise(updated)}


# ── Cartons: one box per printed sticker ─────────────────────────────────────
# Each carton sticker carries its own QR, so each carton is a box the ERP knows:
# an sfg_box row with item_type 'fg' (the kind migration 067 made room for),
# stage_bucket 'Packing', minted on the packing card from the same per-card
# counter and locks as the Raw Material tab's Manual print and the WIP boxes —
# so a Box # is never used twice on one card. Its QR is the bare carton id,
# which box identify / scan already resolve through sfg_box. FG boxes are not
# counted as SFG output anywhere (those readers filter item_type 'sfg').

MAX_CARTONS_PER_PRINT = 500
CARTON_STAGE_BUCKET = "Packing"

_INSERT_CARTON_SQL = """
    INSERT INTO sfg_box (carton_id, item_type, job_card_id, job_card_number, sfg_code, fg_sku_name,
                         entity, floor, stage_bucket, batch_code, net_weight, gross_weight, units,
                         status, created_by, packed_on)
    VALUES ($1, 'fg', $2, $3, $4, $4, $5, $6, $7, $8, $9, NULL, $10, 'PRINTED', $11, $12)
    RETURNING carton_id
"""

_CARTON_COLS = ("carton_id AS box_id, batch_code, units, net_weight, packed_on, status, "
                "created_at, created_by")


def _carton(row: Any) -> dict:
    d = dict(row)
    if isinstance(d.get("net_weight"), Decimal):
        d["net_weight"] = float(d["net_weight"])
    for k in ("packed_on", "created_at"):
        if d.get(k) is not None and hasattr(d[k], "isoformat"):
            d[k] = d[k].isoformat()
    _, dash, n = str(d["box_id"]).rpartition("-")
    d["carton_no"] = int(n) if dash and n.isascii() and n.isdigit() else None
    return d


async def list_cartons(conn, job_card_id: int, limit: int = 500) -> list[dict]:
    """The carton boxes printed on this card, newest first."""
    rows = await conn.fetch(
        f"SELECT {_CARTON_COLS} FROM sfg_box "
        "WHERE job_card_id = $1 AND item_type = 'fg' "
        "ORDER BY created_at DESC, carton_id DESC LIMIT $2", job_card_id, limit)
    return [_carton(r) for r in rows]


async def mint_cartons(conn, job_card_id: int, *, count: Any, packets: Any, batch_no: Any,
                       packed_on: Any, actor: str) -> dict | None:
    """Mint `count` carton boxes on a packing card for its customer sticker.

    None when the job card does not exist; a refusal dict when it cannot print
    (a process card, no sticker format, article not in the master, bad input).
    Must run inside the caller's transaction (insert_with_pk_retry uses
    savepoints; the counter lock is transaction-scoped).
    """
    from datetime import date

    from app.core.helpers import insert_with_pk_retry, new_short_time_id
    from app.modules.production.services import box_scan_service

    jc = await conn.fetchrow(
        "SELECT job_card_id, job_card_number, fg_sku_name, customer_name, entity, floor, "
        "output_kind FROM job_card_v2 WHERE job_card_id = $1 AND deleted_at IS NULL",
        job_card_id)
    if jc is None:
        return None
    if (jc["output_kind"] or "").upper() in ("SFG", "WIP"):
        return _err("not_packing_card",
                    "Carton stickers print on the packing card, not on a process card — its boxes are on Boxes printing.")
    key, row = await _row_for(conn, jc["customer_name"], jc["fg_sku_name"])
    if row is None and key is None:
        return _err("no_format_for_customer", f"No carton sticker format for {jc['customer_name'] or 'this customer'}.")
    if row is None:
        return _err("article_not_set_up",
                    f"{jc['fg_sku_name']} has no carton sticker in Production → Carton Labels yet.")

    n = _number(count)
    if n is None or n != n.to_integral_value() or not 1 <= n <= MAX_CARTONS_PER_PRINT:
        return _err("bad_count", f"Cartons to print must be a whole number from 1 to {MAX_CARTONS_PER_PRINT}.")
    p = _number(packets)
    if p is None or p != p.to_integral_value() or not 1 <= p <= 1000:
        return _err("bad_packets", "Packets per carton must be a whole number from 1 to 1000.")
    batch = re.sub(r"\s+", " ", str(batch_no or "")).strip()
    if not batch:
        return _err("batch_required", "Type the batch number to print on the stickers.")
    if len(batch) > 40:
        return _err("batch_too_long", "The batch number is over 40 characters.")
    if isinstance(packed_on, date):
        packed = packed_on
    else:
        try:
            packed = date.fromisoformat(str(packed_on or ""))
        except ValueError:
            return _err("bad_date", "Pick the packing date.")
    count_i, packets_i = int(n), int(p)
    net = (Decimal(packets_i) * Decimal(str(row["pack_size_g"])) / Decimal(1000)).quantize(Decimal("0.001"))

    await conn.execute(box_scan_service._PRINT_LOCK_SQL, job_card_id)
    await conn.execute(box_scan_service._COUNTER_LOCK_SQL, job_card_id)
    last = await conn.fetchval(box_scan_service._stores_print()._COUNTER_SQL, job_card_id) or 0
    if last + count_i > box_scan_service.MAX_BOX_NUMBER:
        return _err("bad_box_number", "This job card has run out of box numbers.")

    article = normalise_key(jc["fg_sku_name"])
    minted = []
    for i in range(1, count_i + 1):
        async def _insert(_n=last + i):
            return await conn.fetchval(
                _INSERT_CARTON_SQL, f"{new_short_time_id()}-{_n}", job_card_id,
                jc["job_card_number"], article, jc["entity"], jc["floor"], CARTON_STAGE_BUCKET,
                batch, net, packets_i, actor, packed)
        minted.append(await insert_with_pk_retry(conn, _insert))

    return {
        "job_card_id": job_card_id,
        "job_card_number": jc["job_card_number"],
        "label": _serialise(row),
        "batch_no": batch,
        "packed_on": packed.isoformat(),
        "packets": packets_i,
        "net_weight": float(net),
        "cartons": [{"box_id": b, "carton_no": _carton({"box_id": b})["carton_no"]} for b in minted],
    }
