"""Projections: what a customer is expected to buy, by article, kg and value.

One row per projection (app/db/166_projections.sql): an 8-digit id, the
customer name as typed, the article picked from the article master (all_sku),
the quantity in kg and the value in INR. They are listed, searched, created,
edited and deleted from the Projections module (router.py).

The article is sent as its all_sku sku_id, never as free text. The name saved
is the master's own spelling at that moment, so the same article is not
projected under two spellings. SFG articles (internal work in progress) are
neither offered nor accepted.

Delete is soft: the row keeps deleted_at and deleted_by and drops out of every
read, so a mistaken delete can be put back from the database.

Process orders can be made against a projection (projection_orders, migration
167). While any of them is live (its plan isn't cancelled) the projection can't
be deleted, its article can't change and its quantity can't go below the kg
already ordered. The row is locked first, as making an order locks it, so an
edit and a new order can't pass each other.

Refusals are raised as ProjectionError (the router turns them into HTTP
errors). Every write must run inside the caller's transaction.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

from app.core.helpers import insert_with_pk_retry, new_short_time_id

MAX_PAGE_SIZE = 200
MAX_CUSTOMER_NAME = 200
ARTICLE_LIMIT = 25

_KG = Decimal("0.001")
_INR = Decimal("0.01")
# numeric(15,3) holds twelve digits before the point, numeric(15,2) thirteen.
_MAX_KG = Decimal("999999999999.999")
_MAX_INR = Decimal("9999999999999.99")

COLS = """projection_id, customer_name, sku_id, article_name, item_type, quantity_kg,
          value_inr, created_by, created_at, updated_by, updated_at"""

_ARTICLE_SQL = "SELECT sku_id, particulars, item_type FROM all_sku WHERE sku_id = $1"

# Every token of the search, in order ("almond 500" -> "%almond%500%"), the way
# the SO and BOM pickers match. FG first (a projection is a sale), then names
# that start with what was typed, then shorter names. The typed text only ever
# travels as a bind parameter.
_ARTICLES_SQL = """
SELECT sku_id, particulars, item_type, item_group, sub_group
  FROM all_sku
 WHERE particulars IS NOT NULL
   AND BTRIM(particulars) <> ''
   AND lower(COALESCE(item_type, '')) <> 'sfg'
   AND lower(regexp_replace(particulars, '\\s+', ' ', 'g')) LIKE $1
 ORDER BY (lower(COALESCE(item_type, '')) = 'fg') DESC,
          (lower(regexp_replace(particulars, '\\s+', ' ', 'g')) LIKE $2) DESC,
          length(particulars) ASC,
          particulars ASC
 LIMIT $3
"""

_LOCK_SQL = ("SELECT sku_id, quantity_kg FROM projection "
             "WHERE projection_id = $1 AND deleted_at IS NULL FOR UPDATE")

# The live process orders made against a projection: their plans and kg.
_LIVE_ORDERS_SQL = """
SELECT COALESCE(array_agg(DISTINCT l.plan_id ORDER BY l.plan_id), '{}') AS plan_ids,
       COALESCE(SUM(l.planned_qty_kg), 0) AS ordered_kg
  FROM production_plan_line_v2 l
  JOIN production_plan_v2 p ON p.plan_id = l.plan_id
 WHERE l.projection_id = $1
   AND p.status <> 'cancelled'
"""

_NUMBERS = ("quantity_kg", "value_inr")
_TIMES = ("created_at", "updated_at")


class ProjectionError(Exception):
    """A refusal: the router answers HTTP `status` with {error, message, details}."""

    def __init__(self, http_status: int, error: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status = http_status
        self.error = error
        self.message = message
        self.details = details


# ── The id ──────────────────────────────────────────────────────────────────

def new_projection_id() -> int:
    """An 8-digit id. The shared short id is the last 8 digits of the epoch-ms
    clock, which has fewer digits when it starts with 0; such an id is moved up
    into the 8-digit range. A clash with an existing id is retried like any
    other (insert_with_pk_retry)."""
    n = new_short_time_id()
    return n if n >= 10_000_000 else n + 10_000_000


# ── Reading what was sent ───────────────────────────────────────────────────

def read_customer(value: Any) -> str:
    """The customer name, trimmed, with runs of spaces folded to one."""
    name = " ".join(str(value).split()) if value is not None else ""
    if not name:
        raise ProjectionError(422, "customer_required", "Enter the customer name.")
    if len(name) > MAX_CUSTOMER_NAME:
        raise ProjectionError(422, "customer_too_long",
                              f"Customer name can be at most {MAX_CUSTOMER_NAME} characters.")
    return name


def _number(value: Any) -> Optional[Decimal]:
    """A finite number from a number or its text, else None. True/False are not numbers."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        n = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return n if n.is_finite() else None


def read_quantity(value: Any) -> Decimal:
    """Quantity in kg, rounded to the gram. Must be more than 0."""
    n = _number(value)
    if n is None:
        raise ProjectionError(422, "invalid_quantity", "Quantity must be a number of kg.")
    if n > _MAX_KG:
        raise ProjectionError(422, "invalid_quantity", "Quantity is too large.")
    kg = n.quantize(_KG, rounding=ROUND_HALF_UP) if n > 0 else n
    if kg <= 0:
        raise ProjectionError(422, "invalid_quantity", "Quantity must be more than 0 kg.")
    return kg


def read_value(value: Any) -> Decimal:
    """Value in INR, rounded to the paisa. 0 is allowed; a negative is not."""
    n = _number(value)
    if n is None:
        raise ProjectionError(422, "invalid_value", "Value must be a number of rupees.")
    if n < 0:
        raise ProjectionError(422, "invalid_value", "Value must be 0 or more.")
    if n > _MAX_INR:
        raise ProjectionError(422, "invalid_value", "Value is too large.")
    return n.quantize(_INR, rounding=ROUND_HALF_UP)


def _check_sku_id(sku_id: Any) -> None:
    if not isinstance(sku_id, int) or isinstance(sku_id, bool) or sku_id <= 0:
        raise ProjectionError(422, "article_required", "Pick the article from the list.")


async def _article(conn, sku_id: int):
    """The all_sku row picked. Refused when it names no article or an SFG one."""
    row = await conn.fetchrow(_ARTICLE_SQL, sku_id)
    if (row is None or not (row["particulars"] or "").strip()
            or (row["item_type"] or "").strip().lower() == "sfg"):
        raise ProjectionError(422, "article_not_found",
                              "That article is not in the article master. Pick it from the list.",
                              sku_id=sku_id)
    return row


def _actor(user) -> str:
    return (getattr(user, "full_name", "") or getattr(user, "phone", "") or "unknown").strip()


def _shape(row) -> dict[str, Any]:
    """A row for JSON: amounts as numbers, times as ISO text."""
    out = dict(row)
    for key in _NUMBERS:
        if out.get(key) is not None:
            out[key] = float(out[key])
    for key in _TIMES:
        if out.get(key) is not None:
            out[key] = out[key].isoformat()
    return out


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _token_pattern(q: str) -> str:
    return "%" + "%".join(_escape_like(t.lower()) for t in q.split()) + "%"


# ── The article picker ──────────────────────────────────────────────────────

async def search_articles(conn, q: Optional[str], *, limit: int = ARTICLE_LIMIT) -> list[dict]:
    """Articles whose name holds every word of `q`, best first. A blank `q`
    returns nothing: the picker is a type-ahead over ~4,000 articles."""
    text = " ".join((q or "").split())
    if not text:
        return []
    limit = max(1, min(int(limit), ARTICLE_LIMIT))
    rows = await conn.fetch(_ARTICLES_SQL, _token_pattern(text),
                            _escape_like(text.lower()) + "%", limit)
    return [{"sku_id": r["sku_id"], "particulars": r["particulars"], "item_type": r["item_type"],
             "item_group": r["item_group"], "sub_group": r["sub_group"]} for r in rows]


# ── Projections ─────────────────────────────────────────────────────────────

async def _read_fields(conn, *, customer_name: Any, sku_id: Any, quantity_kg: Any,
                       value_inr: Any) -> tuple:
    """The four fields checked in the form's order, so the first refusal names
    the first field that is wrong."""
    customer = read_customer(customer_name)
    _check_sku_id(sku_id)
    quantity = read_quantity(quantity_kg)
    value = read_value(value_inr)
    article = await _article(conn, sku_id)
    return customer, article, quantity, value


async def create_projection(conn, user, *, customer_name: Any, sku_id: Any, quantity_kg: Any,
                            value_inr: Any) -> dict[str, Any]:
    customer, article, quantity, value = await _read_fields(
        conn, customer_name=customer_name, sku_id=sku_id, quantity_kg=quantity_kg,
        value_inr=value_inr)

    async def _insert():
        return await conn.fetchrow(
            f"""INSERT INTO projection (projection_id, customer_name, sku_id, article_name,
                                        item_type, quantity_kg, value_inr, created_by,
                                        created_by_user_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                RETURNING {COLS}""",
            new_projection_id(), customer, article["sku_id"], article["particulars"].strip(),
            article["item_type"], quantity, value, _actor(user), getattr(user, "user_id", None))

    row = await insert_with_pk_retry(conn, _insert)
    return _shape(row)


async def list_projections(conn, *, search: Optional[str] = None, page: int = 1,
                           page_size: int = 50) -> dict[str, Any]:
    """Projections, newest first, and the kg and INR totals of everything that
    matches (not only this page). `search` matches the id, the customer or the
    article, word by word."""
    page_size = max(1, min(page_size, MAX_PAGE_SIZE))
    page = max(1, page)
    text = " ".join((search or "").split())
    where, args = "WHERE deleted_at IS NULL", []
    if text:
        args.append(_token_pattern(text))
        where += """ AND (projection_id::text LIKE $1 OR customer_name ILIKE $1
                          OR article_name ILIKE $1)"""
    summary = await conn.fetchrow(
        f"""SELECT COUNT(*) AS total,
                   COALESCE(SUM(quantity_kg), 0) AS quantity_kg,
                   COALESCE(SUM(value_inr), 0)   AS value_inr
              FROM projection {where}""", *args)
    rows = await conn.fetch(
        f"""SELECT {COLS} FROM projection {where}
             ORDER BY created_at DESC, projection_id DESC
             LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}""",
        *args, page_size, (page - 1) * page_size)
    return {
        "projections": [_shape(r) for r in rows],
        "total": int(summary["total"] or 0),
        "totals": {"quantity_kg": float(summary["quantity_kg"] or 0),
                   "value_inr": float(summary["value_inr"] or 0)},
        "page": page,
        "page_size": page_size,
    }


def _not_found(projection_id: int) -> ProjectionError:
    return ProjectionError(404, "projection_not_found",
                           f"Projection {projection_id} was not found. It may have been deleted.",
                           projection_id=projection_id)


async def get_projection(conn, projection_id: int) -> dict[str, Any]:
    row = await conn.fetchrow(
        f"SELECT {COLS} FROM projection WHERE projection_id = $1 AND deleted_at IS NULL",
        projection_id)
    if row is None:
        raise _not_found(projection_id)
    return _shape(row)


async def _locked_with_orders(conn, projection_id: int) -> tuple[Any, list[int], Decimal]:
    """The projection row, locked, with its live orders' plan ids and kg."""
    current = await conn.fetchrow(_LOCK_SQL, projection_id)
    if current is None:
        raise _not_found(projection_id)
    from app.modules.production.services import projection_orders
    if not projection_orders.schema_ready():
        # Before migration 167 no process order can be made against it.
        return current, [], Decimal(0)
    orders = await conn.fetchrow(_LIVE_ORDERS_SQL, projection_id)
    plan_ids = [int(x) for x in (orders["plan_ids"] or [])]
    return current, plan_ids, Decimal(str(orders["ordered_kg"] or 0))


def _kg_text(kg: Decimal) -> str:
    """300.000 -> "300", 299.500 -> "299.5"."""
    return format(kg.normalize(), "f")


async def update_projection(conn, user, projection_id: int, *, customer_name: Any, sku_id: Any,
                            quantity_kg: Any, value_inr: Any) -> dict[str, Any]:
    """Replace the customer, article, quantity and value. The id and who made
    it stay; who changed it and when are recorded. With live process orders the
    article stays and the quantity can't go below the kg ordered."""
    customer, article, quantity, value = await _read_fields(
        conn, customer_name=customer_name, sku_id=sku_id, quantity_kg=quantity_kg,
        value_inr=value_inr)
    current, plan_ids, ordered = await _locked_with_orders(conn, projection_id)
    if plan_ids and article["sku_id"] != current["sku_id"]:
        raise ProjectionError(409, "article_has_orders",
                              "This projection has live process orders, so its article can't change.",
                              plan_ids=plan_ids)
    if quantity < ordered:
        raise ProjectionError(409, "below_ordered",
                              f"{_kg_text(ordered)} kg of this projection is already in process "
                              "orders, so its quantity can't go below that.",
                              ordered_kg=float(ordered), plan_ids=plan_ids)
    row = await conn.fetchrow(
        f"""UPDATE projection SET customer_name = $2, sku_id = $3, article_name = $4,
                   item_type = $5, quantity_kg = $6, value_inr = $7,
                   updated_by = $8, updated_by_user_id = $9, updated_at = now()
             WHERE projection_id = $1 AND deleted_at IS NULL
         RETURNING {COLS}""",
        projection_id, customer, article["sku_id"], article["particulars"].strip(),
        article["item_type"], quantity, value, _actor(user), getattr(user, "user_id", None))
    if row is None:
        raise _not_found(projection_id)
    return _shape(row)


async def delete_projection(conn, user, projection_id: int) -> dict[str, Any]:
    """Soft delete: the row stays, marked with who deleted it and when.
    Refused while process orders made against it are live."""
    _, plan_ids, _ = await _locked_with_orders(conn, projection_id)
    if plan_ids:
        raise ProjectionError(409, "projection_has_orders",
                              f"Projection {projection_id} has live process orders "
                              f"({', '.join(str(i) for i in plan_ids)}). Cancel them before deleting it.",
                              plan_ids=plan_ids)
    row = await conn.fetchrow(
        """UPDATE projection SET deleted_at = now(), deleted_by = $2, deleted_by_user_id = $3
            WHERE projection_id = $1 AND deleted_at IS NULL
        RETURNING projection_id""",
        projection_id, _actor(user), getattr(user, "user_id", None))
    if row is None:
        raise _not_found(projection_id)
    return {"deleted": projection_id}
