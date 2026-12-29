"""/api/v1/stock-take/* — the console's view over the stock-take entries.

    GET /api/v1/stock-take/latest-stock    stock as counted on the most recent
                                           count date, plus that date
    GET /api/v1/stock-take/latest-stock/export
                                           current stock per warehouse + floor
                                           as .xlsx (cold stores included)
    GET /api/v1/stock-take/filter-options  distinct values for the filter controls
    GET /api/v1/stock-take/entries/export  every matching count row as .xlsx
    GET /api/v1/stock-take/floor-stock     everything on one warehouse + floor,
                                           netted (the job card's material tab)
    GET  /api/v1/stock-take/floor-checks   each floor's day: last entry, entries
                                           that day, its "no movement" check
    POST /api/v1/stock-take/floor-checks   a floor reports "checked, no movement"
    POST /api/v1/stock-take/floor-checks/{id}/decision
                                           an inventory manager approves / rejects
    POST /api/v1/stock-take/cold-report/preview
                                           a Savla / Rishi report, loaded and
                                           rolled back: what it would write
    POST /api/v1/stock-take/cold-report/apply
                                           load it, then send the stock summary mail
    POST /api/v1/stock-take/cold-report/{entry_id}/mail
                                           send that mail again
    GET  /api/v1/stock-take/cold-report/history
                                           the cold storage loads, newest first

Rows come from `new_stock_entries` (business_day.ENTRIES_TABLE), the canonical
copy of the `stocktake_entries` that the separate Stock Take app
(Stock_Take/backend_st) writes into the same RDS `warehouse_db`. Its floor names
are canonicalised to FLOORS_BY_WAREHOUSE and its timestamps are timestamptz.

The counting flow stays in that app: there is deliberately no POST/PATCH/DELETE
for counts here. The one write this console makes is the adjustment row folded in
by transactions_service.write_back_entry.

Counts keyed on the floor app AFTER the 2026-09-08 backfill land in
`stocktake_entries` and are not visible here until they are copied across.

GATED ON THE `stock_take` PERMISSION (app/db/102_stock_take_rbac.sql), so the
module is reachable by admins and by holders of the `stock_take` role, and by
nobody else. It previously ran on `get_current_user` alone -- any authenticated
user could read counted stock and post adjustments -- and leaned on the console
tile being admin-only. A hidden tile is a convention, not an authorisation
boundary: it removes the link, not the route.

Three actions rather than one: `view` for the reads, `create` for posting an
adjustment, `export` for the two spreadsheet downloads. An export takes the whole
stock position out of the building, which is worth being able to withhold from
someone who may otherwise look.

A NEW module rather than more routes on production/router.py: that file is past
7k lines and this screen shares no state with it — the same reasoning the BOM
module records.
"""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any, Optional

import asyncpg
from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.modules.auth.middleware import AuthUser, require_permission
from app.modules.stock_take import floors as _floors
from app.modules.stock_take import place_scope
from app.modules.stock_take.services import (
    cold_report_load, cold_report_upload, entries_export, export_xlsx,
    floor_check_notify, floor_check_service, floor_stock_service,
    latest_stock_service, transactions_service,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/stock-take", tags=["Stock Take"])


# SQLSTATEs this module can say something useful about. Anything not listed
# becomes a logged 500 with a reference, never a silent one.
#
# WHY THIS EXISTS AT ALL. The write path used to catch ValueError and nothing
# else, so every database-raised error -- a CHECK, a foreign key, a PL/pgSQL
# RAISE -- reached FastAPI unhandled and the operator was shown the four words
# "Internal server error", with nothing written to the log to say what happened.
# On 2026-09-13 that hid gen_stocktake_txn_code() running out of daily reference
# numbers at 22:00: every adjustment from then until midnight failed, the floor
# gave up for the night, and the only trace left in the database was seventeen
# gaps in a sequence. Diagnosing it afterwards took an afternoon of archaeology
# that one log line would have made unnecessary.
_DB_ERRORS: dict[str, tuple[int, str, str]] = {
    # (HTTP status, error code, message shown to the operator)
    "2200H": (409, "txn_code_exhausted",
              "This day's stock-take reference numbers are all used up, so no "
              "further adjustment can be posted today. Nothing you entered is "
              "wrong. Tell IT — the daily numbering needs widening; posting "
              "works again after midnight."),
    "23503": (400, "unknown_reference",
              "This article is no longer in the SKU catalogue. Reload the page "
              "and pick it again."),
    "23505": (409, "duplicate",
              "That adjustment has already been recorded. Reload the page "
              "before posting again."),
    "23514": (400, "rejected_by_database",
              "The database rejected these values. Check the units, quantity "
              "and reason, then try again."),
    "22001": (400, "value_too_long",
              "One of these values is too long to store. Shorten the article "
              "name or reason and try again."),
}


def _db_failure(exc: asyncpg.PostgresError, action: str, **context: Any) -> HTTPException:
    """Log a database error in full, and return what the operator should see.

    The log line is the point. `context` carries the article, place and operator,
    so a report of "it says internal server error" can be matched to a row in the
    log without reproducing anything.
    """
    sqlstate = getattr(exc, "sqlstate", None)
    status, code, message = _DB_ERRORS.get(
        sqlstate or "",
        (500, "database_error",
         "Something went wrong saving this. It has been logged — tell IT, and "
         "quote the time."),
    )
    log.error(
        "stock_take %s failed: sqlstate=%s constraint=%s table=%s context=%s :: %s",
        action, sqlstate, getattr(exc, "constraint_name", None),
        getattr(exc, "table_name", None), context, exc,
        exc_info=True,
    )
    return HTTPException(status, detail={
        "error": code,
        "message": message,
        # The database's own words. The RAISEs in app/db are written to be read
        # by whoever has to fix them, and dropping them here is what made the
        # 2026-09-13 outage opaque.
        "details": {"sqlstate": sqlstate, "db_message": str(exc)},
    })


def _actor(user: AuthUser) -> str:
    """Display name for created_by, from the token — never the request body."""
    return (getattr(user, "full_name", None)
            or getattr(user, "email", None)
            or getattr(user, "phone", None)
            or f"user:{getattr(user, 'user_id', '?')}")


class TransactionCreate(BaseModel):
    """Body for POST /transactions.

    txn_id, created_at, created_by, created_by_user_id and is_reversal are
    DELIBERATELY ABSENT — all are derived server-side. extra="forbid" so a client
    that sends one gets a 422 rather than having it silently dropped.
    warehouse and location are accepted only to CHOOSE among the values the
    caller was already granted; they are validated against the token's scope and
    never trusted as given.
    """

    model_config = ConfigDict(extra="forbid")

    item_name: str = Field(min_length=1, max_length=255)
    sku_id: Optional[int] = None
    is_new_article: bool = False
    # May be blank: the server then takes all three from the article master
    # (transactions_service.article_classification) and refuses with a 400 that
    # names the article when nothing knows them. A blank here used to be a bare
    # 422 "Request body failed validation" on the adjust screen.
    material_type: str = Field(max_length=100)
    item_category: str = Field(max_length=255)
    item_subcategory: str = Field(max_length=255)
    stock_type: str = "Fresh Stock"
    # Both operator-entered and stored as given; no derivation is enforced
    # between them (see the table comment in 098_stocktake_transactions.sql).
    units: Decimal = Field(gt=0)
    qty_kg: Decimal = Field(gt=0)
    operation: str = Field(pattern="^(ADDITION|SUBTRACTION)$")
    reason: str = Field(min_length=1)
    warehouse: Optional[str] = None
    location: Optional[str] = None
    reverses_txn_id: Optional[int] = None


@router.get("/latest-stock")
async def latest_stock(
    request: Request,
    warehouse: Optional[list[str]] = Query(None, description="Warehouse code(s); repeat or comma-separate"),
    floor_name: Optional[list[str]] = Query(None, alias="floorName", description="Floor name(s)"),
    item_type: Optional[list[str]] = Query(None, alias="itemType", description="PM / RM / FG"),
    category: Optional[list[str]] = Query(None, description="Item group(s)"),
    subcategory: Optional[list[str]] = Query(None, description="Item sub-group(s)"),
    stock_type: Optional[list[str]] = Query(None, alias="stockType", description="Fresh Stock / Off Grade/Rejection"),
    entered_by: Optional[str] = Query(None, alias="enteredBy", description="Counter name, substring match"),
    search: Optional[str] = Query(None, description="Free text across item, group, warehouse, floor, counter"),
    verified: Optional[bool] = Query(None, description="Filter on the manager verification flag"),
    adjusted_only: bool = Query(False, alias="adjustedOnly",
                                description="Only lines with at least one adjustment posted"),
    include_drafts: bool = Query(False, alias="includeDrafts", description="Include unsubmitted draft rows"),
    as_of: Optional[str] = Query(None, alias="asOf", description="Latest count on or before this YYYY-MM-DD"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=1000, alias="pageSize"),
    sort_by: str = Query(latest_stock_service.DEFAULT_SORT, alias="sortBy"),
    sort_order: str = Query("desc", alias="sortOrder", pattern="^(asc|desc)$"),
    user: AuthUser = Depends(require_permission("stock_take", action="view")),
) -> dict[str, Any]:
    """Aggregated stock for the most recent count date matching the filters.

    The date is resolved under the filters, so `?warehouse=W202` reports W202's
    own last count rather than an empty page for a day it was not counted on.
    """
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        places = await latest_stock_service.fetch_places(conn)
        warehouse, floor_name, place_scope = _clamp_to_read_scope(user, places, warehouse, floor_name)

        try:
            return await latest_stock_service.fetch_latest_stock(
                conn,
                warehouse=warehouse,
                floor_name=floor_name,
                place_scope=place_scope,
                item_type=item_type,
                category=category,
                subcategory=subcategory,
                stock_type=stock_type,
                entered_by=entered_by,
                search=search,
                verified=verified,
                adjusted_only=adjusted_only,
                include_drafts=include_drafts,
                as_of=as_of,
                page=page,
                page_size=page_size,
                sort_by=sort_by,
                sort_order=sort_order,
            )
        except ValueError as exc:
            # Only raised for a malformed asOf — see the service. Rejected rather
            # than dropped, so a back-dated request never silently returns today.
            raise HTTPException(
                400,
                detail={
                    "error": "invalid_as_of",
                    "message": str(exc),
                    "details": {"asOf": as_of},
                },
            ) from exc


def _clamp_to_read_scope(
    user: AuthUser, places: dict[str, list[str]],
    warehouse: Optional[list[str]], floor_name: Optional[list[str]],
) -> tuple[Optional[list[str]], Optional[list[str]], Optional[dict[str, list[str]]]]:
    """The (warehouse, floor, place scope) a stock read may run with for this caller.

    Shared by the page (/latest-stock) and its download (/latest-stock/export),
    so a file can never show more than the screen it was taken from.

    The place scope is None for a caller with no floor grants. Otherwise it is
    {"whole": warehouses seen in full, "pairs": ["W202|FIRST FLOOR", ...]}, and a
    row is readable when its warehouse is whole or its warehouse|floor is a pair
    (latest_stock_service._place_scope_sql).
    """
    whs, by_wh, whole = _read_scope_detail(user, places)

    # A filter the caller may not use is refused, never silently widened:
    # dropping an out-of-scope value would leave NO warehouse predicate,
    # which reads as "everything" -- the opposite of what was asked for.
    if warehouse:
        bad = [w for w in warehouse
               if transactions_service._normalise_warehouse(w) not in whs]
        if bad:
            raise HTTPException(403, detail={
                "error": "warehouse_not_allowed",
                "message": f"You are not assigned to warehouse {bad[0]!r}.",
                "details": {"requested": bad, "allowed_warehouses": whs}})
    else:
        # "all" means all of YOURS. Only applied when the profile actually
        # restricts; an unrestricted caller keeps an unfiltered query rather
        # than one pinned to whatever happens to be in the table today.
        if [w for w in (user.allowed_warehouses or []) if str(w).strip()]:
            warehouse = list(whs)

    # Floors are clamped ONLY when the caller holds floor grants. Defaulting
    # an ungranted caller to the scoped floor list would hide every row on a
    # floor the profile never declared -- 301 W202 rows sit on STORE -- and
    # "I can see the warehouse" has to mean all of it.
    #
    # PLACE BY PLACE, not one floor list for every warehouse. The single list
    # ANDed with the warehouse list could not say "these W202 floors, and all of
    # Savla D-39": a caller granted D-39 plus W202 floors saw no cold stock at
    # all, because Savla is not one of their floor names -- and the admin screen
    # cannot grant it, since it offers floors for W202 and A185 only.
    place_scope = None
    if [f for f in (user.allowed_floors or []) if str(f).strip()]:
        allowed_f = {f.strip().upper() for fl in by_wh.values() for f in fl}
        if floor_name:
            bad_f = [f for f in floor_name if f.strip().upper() not in allowed_f]
            if bad_f:
                raise HTTPException(403, detail={
                    "error": "floor_not_allowed",
                    "message": f"You are not assigned to floor {bad_f[0]!r}.",
                    "details": {"requested": bad_f, "allowed_floors": sorted(allowed_f)}})
        place_scope = {
            "whole": sorted(whole),
            "pairs": sorted({f"{wh}|{f.strip().upper()}"
                             for wh in whs if wh not in whole for f in by_wh[wh]}),
        }
    return warehouse, floor_name, place_scope


@router.get("/latest-stock/export")
async def export_latest_stock(
    request: Request,
    warehouse: Optional[list[str]] = Query(None, description="Warehouse code(s); repeat the param"),
    floor_name: Optional[list[str]] = Query(None, alias="floorName", description="Floor name(s)"),
    item_type: Optional[list[str]] = Query(None, alias="itemType", description="PM / RM / FG"),
    category: Optional[list[str]] = Query(None, description="Item group(s)"),
    subcategory: Optional[list[str]] = Query(None, description="Item sub-group(s)"),
    stock_type: Optional[list[str]] = Query(None, alias="stockType", description="Fresh Stock / Off Grade/Rejection"),
    search: Optional[str] = Query(None, description="Free text across item, group, warehouse, floor, counter"),
    as_of: Optional[str] = Query(None, alias="asOf", description="Latest count on or before this YYYY-MM-DD"),
    user: AuthUser = Depends(require_permission("stock_take", action="export")),
) -> StreamingResponse:
    """Current stock by warehouse and floor as .xlsx: what the page shows, kept
    apart per place, for every warehouse the caller may see (cold stores included).

    Same filters and the same scope rules as /latest-stock. Unpaginated.
    Sheet 1 totals each warehouse and floor; sheet 2 lists every article there.
    """
    asked_wh, asked_fl = warehouse, floor_name
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        places = await latest_stock_service.fetch_places(conn)
        warehouse, floor_name, place_scope = _clamp_to_read_scope(user, places, warehouse, floor_name)
        try:
            rows, applied = await latest_stock_service.fetch_stock_by_place(
                conn, warehouse=warehouse, floor_name=floor_name, place_scope=place_scope,
                item_type=item_type,
                category=category, subcategory=subcategory, stock_type=stock_type,
                search=search, as_of=as_of)
        except ValueError as exc:
            raise HTTPException(400, detail={
                "error": "invalid_as_of", "message": str(exc),
                "details": {"asOf": as_of}}) from exc
    # The sheet header says "Warehouse: all" when the person picked all, not the
    # ten codes their profile expanded that to.
    if not asked_wh:
        applied.pop("warehouse", None)
    if not asked_fl:
        applied.pop("floorName", None)

    stream = export_xlsx.build_stock_workbook(rows, applied, _actor(user))
    stamp = (as_of or date.today().isoformat()).replace("-", "")
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="Current_Stock_{stamp}.xlsx"',
            "X-Total-Rows": str(len(rows)),
        },
    )


@router.get("/filter-options")
async def filter_options(
    request: Request,
    user: AuthUser = Depends(require_permission("stock_take", action="view")),
    # dict[str, Any], NOT dict[str, list[str]]: FastAPI turns the return
    # annotation into a response model and VALIDATES against it, so the nested
    # floors_by_warehouse map made every call fail with 500 -- and the browser
    # swallows a failed filter-options, so the only symptom was four empty
    # dropdowns with nothing in the console.
) -> dict[str, Any]:
    """Distinct warehouses / floors / item types / stock types the caller may see.

    The place dimensions are scoped to the caller's profile; item type and stock
    type are not, because neither is a scope the profile expresses.
    """
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        opts = await latest_stock_service.fetch_filter_options(conn)
        places = await latest_stock_service.fetch_places(conn)

    whs, by_wh = _read_scope(user, places)
    # Floors merged into others are not offered. Only the dropdowns lose them:
    # _read_scope itself is shared with Floor Requisition and stays as it was.
    by_wh = {wh: _floors.visible_floors(wh, fl) for wh, fl in by_wh.items()}
    floors: list[str] = []
    for wh in whs:
        for f in by_wh[wh]:
            if f not in floors:
                floors.append(f)
    return {
        **opts,
        "warehouses": whs,
        "floors": sorted(floors),
        # So the browser can narrow Floor once a Warehouse is picked instead of
        # listing another building's floors, same as the Adjust form.
        "floors_by_warehouse": by_wh,
        # "Savla D-39" rather than "D39" in the dropdown; the value stays the code.
        "warehouse_labels": {w: _floors.warehouse_label(w) for w in whs},
        # "Packing Area" for "Dmart Packing Area"; the value stays the stored name.
        "floor_labels": _floors.floor_labels(),
        "cold_warehouses": [w for w in whs if w in _floors.COLD_WAREHOUSES],
    }


async def _available(conn) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Every warehouse and floor stock is actually recorded at.

    The fallback set for an UNRESTRICTED user. Empty allowed_floors means "no
    restriction" (auth_schema.sql:35), not "no access", so such a user — every
    admin included — is offered everything rather than being locked out.
    """
    opts = await latest_stock_service.fetch_filter_options(conn)
    places = await latest_stock_service.fetch_places(conn)
    return opts.get("warehouses", []), opts.get("floors", []), places


def _read_scope(user: AuthUser, places: dict[str, list[str]]) -> tuple[list[str], dict[str, list[str]]]:
    """(warehouses, floors-per-warehouse) this caller may LOOK at. See _read_scope_detail."""
    whs, by_wh, _whole = _read_scope_detail(user, places)
    return whs, by_wh


#: Every floor the admin screen can offer (it lists W202's and A185's only).
_DECLARED_FLOORS = frozenset(f.strip().upper()
                             for fl in _floors.FLOORS_BY_WAREHOUSE.values() for f in fl)


def _floor_grants_narrow(wh: str, keep: set[str], warehouse_granted: bool) -> bool:
    """Whether the caller's floor grants limit what they see of warehouse `wh`.

    Decided from the GRANTS ALONE, never from which floors hold rows today: a
    rule that read the data would open a whole cold store, or close one, the
    moment a count was deleted or a floor renamed, with no admin involved.

    Floor grants are warehouse-blind names, and the admin screen offers them
    for W202 and A185 only ("filtered by warehouses"): it has no floors to offer
    for a cold store or a godown. So:
      * a warehouse that declares floors is narrowed by the grants, as always;
      * a profile whose grants name only those declared floors said nothing
        about any other warehouse, so a cold store or godown it grants by name
        is the caller's in full. Before, it came back empty: someone granted
        D-39 plus a few W202 floors saw none of Savla's 312,067 kg;
      * a profile that names floors the screen cannot offer (Savla, Savla
        Bond -- set directly in auth_user) was written with those warehouses in
        mind, so every warehouse is narrowed to exactly what it names, and a
        misspelt name shows nothing rather than everything.

    Without a warehouse grant nothing was granted by name, so the floor grants
    narrow every warehouse, as before.
    """
    if not keep:
        return False
    if not warehouse_granted or wh in _floors.FLOORS_BY_WAREHOUSE:
        return True
    return bool(keep - _DECLARED_FLOORS)


def _read_scope_detail(
    user: AuthUser, places: dict[str, list[str]],
) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """(warehouses, floors-per-warehouse, warehouses seen whole) this caller may LOOK at.

    Built from `places` -- the floors stock is actually recorded at -- PLUS the
    floors each warehouse declares. `places` alone is not enough in either
    direction:
      * a floor nobody declared can still hold counted stock (STORE), and a read
        filter that cannot name it makes that stock unreachable;
      * a declared floor can hold nothing at all (A185 / Dmart Production Area
        after the 13 Sep restart). `places` does not know it exists, so it
        dropped out of by_wh and /latest-stock refused a GRANTED floor with
        "You are not assigned to floor" -- on the Adjust screen, which offers
        that floor via /scope and lets the same person post to it.

    Empty grants mean "no restriction", the same rule as everywhere else:
    auth_schema.sql:35, and the admin screen renders an empty list as "All".
    """
    granted_w = [w for w in (user.allowed_warehouses or []) if str(w).strip()]
    granted_f = [f for f in (user.allowed_floors or []) if str(f).strip()]

    whs = (sorted({transactions_service._normalise_warehouse(w) for w in granted_w})
           if granted_w else sorted(places))
    keep = {str(f).strip().upper() for f in granted_f}
    by_wh: dict[str, list[str]] = {}
    whole: list[str] = []
    for wh in whs:
        floors = list(places.get(wh, []))
        # Declared floors go AFTER the data's own spellings, and only when no
        # spelling of them is there already, so STORE is not listed twice as
        # "STORE" and "Store".
        seen = {f.strip().upper() for f in floors}
        for f in _floors.FLOORS_BY_WAREHOUSE.get(wh, ()):
            if f.strip().upper() not in seen:
                floors.append(f)
                seen.add(f.strip().upper())
        if _floor_grants_narrow(wh, keep, bool(granted_w)):
            floors = [f for f in floors if f.strip().upper() in keep]
        else:
            whole.append(wh)
        by_wh[wh] = floors
    return whs, by_wh, whole


@router.get("/scope")
async def my_scope(
    request: Request,
    user: AuthUser = Depends(require_permission("stock_take", action="view")),
) -> dict[str, Any]:
    """The warehouses and floors this user may post transactions against.

    The form calls this to decide whether to pin a single value, offer a choice,
    or explain why it cannot open — so that policy lives here rather than being
    re-derived in the browser from /me.
    """
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        avail_w, avail_f, places = await _available(conn)

    scope = transactions_service.effective_scope(
        user, available_warehouses=avail_w, available_floors=avail_f, places=places)
    warehouses, floors = scope["warehouses"], scope["floors"]
    return {
        **scope,
        "warehouse_labels": {w: _floors.warehouse_label(w) for w in warehouses},
        "floor_labels": _floors.floor_labels(),
        "can_post": bool(warehouses and floors),
        # Named so the UI renders the ACTUAL cause. "unrestricted but nothing
        # available" is a server/database misconfiguration, not a permissions
        # problem, and must not be reported as one — see resolve_scope.
        "blocked_reason": (
            None if warehouses and floors
            else "no_stock_data" if (scope["floors_unrestricted"] and not floors)
            else "no_floor_access" if not floors
            else "no_warehouse_access"
        ),
    }


@router.post("/transactions", status_code=201)
async def create_transaction(
    request: Request,
    body: TransactionCreate = Body(...),
    user: AuthUser = Depends(require_permission("stock_take", action="create")),
) -> dict[str, Any]:
    """Post one stock adjustment. The row is FINAL once created.

    Corrections are new rows carrying `reverses_txn_id`; the table blocks UPDATE
    and DELETE at the database level, so there is no edit path by design.

    A SUBTRACTION larger than the available balance is ALLOWED and reported back
    with `overdrawn: true` — floors routinely run ahead of the count, and refusing
    would make a real movement unrecordable. The caller is expected to surface the
    warning, not to be prevented.
    """
    payload = body.model_dump()
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        # Resolved with a connection in hand: an unrestricted user's choices come
        # from the data, not from their (empty) grant list.
        avail_w, avail_f, places = await _available(conn)
        try:
            warehouse, location = transactions_service.resolve_scope(
                user, warehouse=body.warehouse, location=body.location,
                available_warehouses=avail_w, available_floors=avail_f, places=places)
        except transactions_service.ScopeError as exc:
            # 403 for "not yours", 400 when the caller simply has to pick one.
            status = 400 if exc.code in ("floor_required", "warehouse_required") else 403
            raise HTTPException(status, detail={
                "error": exc.code, "message": exc.message, "details": exc.details}) from exc
        # One transaction so the balance reported back and the row inserted see
        # the same snapshot.
        async with conn.transaction():
            try:
                return await transactions_service.create_transaction(
                    conn, payload,
                    warehouse=warehouse, location=location,
                    created_by=_actor(user), created_by_user_id=getattr(user, "user_id", None),
                    require_classified=True,
                )
            except ValueError as exc:
                raise HTTPException(400, detail={
                    "error": "invalid_transaction", "message": str(exc)}) from exc
            except asyncpg.PostgresError as exc:
                # Both statements in create_transaction can fail in the database
                # rather than in Python -- the ledger INSERT through its CHECKs,
                # its foreign keys and the txn_code trigger's RAISE, and the
                # write-back through the entries table's own constraints. None of
                # those are ValueError, so without this they were 500s.
                raise _db_failure(
                    exc, "create_transaction",
                    item=payload.get("item_name"), warehouse=warehouse,
                    floor=location, stock_type=payload.get("stock_type"),
                    operation=payload.get("operation"), actor=_actor(user),
                ) from exc


# The two ledger reads share one filter set on purpose (see _ledger_filters):
#   GET /transactions         paged, 200 per page  -> the on-screen view
#   GET /transactions/export  UNPAGED xlsx         -> the download
# An export that filtered differently from the screen it was launched from would
# quietly hand someone a spreadsheet that disagrees with what they were reading.
_LEDGER_QUERY = {
    "warehouse": Query(None, description="Warehouse code; W-202 and W202 both match"),
    "location": Query(None, description="Floor, as granted"),
    # Exact vs substring, deliberately separate parameters — see _ledger_filters.
    # itemName identifies ONE article (the adjust screen's row breakdown depends
    # on it); itemSearch is the screen's Article box.
    "item_name": Query(None, alias="itemName", description="Exact article name"),
    "item_search": Query(None, alias="itemSearch",
                         description="Article name contains (case-insensitive)"),
    "stock_type": Query(None, alias="stockType",
                        description="Fresh Stock or Off Grade/Rejection"),
    "operation": Query(None, description="ADDITION or SUBTRACTION"),
    "on_date": Query(None, alias="date", description="Exact day, YYYY-MM-DD; overrides the range"),
    "date_from": Query(None, alias="dateFrom", description="Range start, YYYY-MM-DD (inclusive)"),
    "date_to": Query(None, alias="dateTo", description="Range end, YYYY-MM-DD (inclusive)"),
}


def _bad_filter(exc: ValueError) -> HTTPException:
    return HTTPException(400, detail={"error": "invalid_filter", "message": str(exc)})


@router.get("/transactions")
async def list_transactions(
    request: Request,
    warehouse: Optional[str] = _LEDGER_QUERY["warehouse"],
    location: Optional[str] = _LEDGER_QUERY["location"],
    item_name: Optional[str] = _LEDGER_QUERY["item_name"],
    item_search: Optional[str] = _LEDGER_QUERY["item_search"],
    stock_type: Optional[str] = _LEDGER_QUERY["stock_type"],
    operation: Optional[str] = _LEDGER_QUERY["operation"],
    on_date: Optional[str] = _LEDGER_QUERY["on_date"],
    date_from: Optional[str] = _LEDGER_QUERY["date_from"],
    date_to: Optional[str] = _LEDGER_QUERY["date_to"],
    page: int = Query(1, ge=1),
    page_size: int = Query(200, ge=1, le=500, alias="pageSize"),
    user: AuthUser = Depends(require_permission("stock_take", action="view")),
) -> dict[str, Any]:
    """A page of ledger rows, newest first. 200 per page by default."""
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        try:
            return await transactions_service.list_transactions(
                conn, page=page, page_size=page_size,
                warehouse=warehouse, location=location, item_name=item_name,
                item_search=item_search, stock_type=stock_type,
                operation=operation, on_date=on_date, date_from=date_from, date_to=date_to)
        except ValueError as exc:
            raise _bad_filter(exc) from exc


class VerifyBody(BaseModel):
    """Either an explicit set of adjustment rows, or a day (plus optional place).

    Both shapes exist because both are real: a reviewer working down the screen
    signs off one article at a time, and the end-of-day flow signs off everything
    at once. Sending neither means "today, everywhere I am scoped to", which is
    the common case and the one worth being the default.
    """

    model_config = ConfigDict(populate_by_name=True)

    entry_ids: Optional[list[int]] = Field(default=None, alias="entryIds")
    day: Optional[str] = Field(default=None, description="IST day, YYYY-MM-DD")
    warehouse: Optional[str] = None
    location: Optional[str] = Field(default=None, alias="floorName")
    item_name: Optional[str] = Field(default=None, alias="itemName")
    stock_type: Optional[str] = Field(default=None, alias="stockType")
    # Defaults TRUE so every existing caller keeps its meaning; FALSE withdraws
    # the sign-off, which is now possible on both halves.
    verified: bool = True


class VerifyTransactionsBody(BaseModel):
    """The postings to sign off, by txn_id.

    EXPLICIT IDS ONLY -- no day/place shape like VerifyBody has. A per-posting
    sign-off is a person looking at a specific line and saying yes to it, so
    there is no bulk form to get wrong; the bulk form is verifying the LINE,
    which cascades here anyway.
    """

    model_config = ConfigDict(populate_by_name=True)

    txn_ids: list[int] = Field(alias="txnIds", min_length=1, max_length=500)
    verified: bool = True


@router.post("/adjustments/verify")
async def verify_stock_lines(
    request: Request,
    body: VerifyBody = Body(default_factory=VerifyBody),
    user: AuthUser = Depends(require_permission("stock_take", action="verify")),
) -> dict[str, Any]:
    """Sign off stock lines: mark their new_stock_entries rows verified.

    Gated on `verify`, which the stock_take role deliberately does NOT hold --
    the point of a sign-off is that someone other than the person who posted the
    adjustment gives it. See app/db/108_stock_take_verification_role.sql.

    The verification is recorded on the ADJUSTMENT row in new_stock_entries.
    stocktake_transactions is append-only, so it could never carry a mutable
    flag; a transaction's state is read back from the row it rolls into, joined
    on the key uq_nse_adjustment_day already enforces. One sign-off therefore
    covers every posting made against that article and place on that day.

    Adjusting the same article again clears the sign-off — write_back_entry's
    upsert resets verified/verified_by/verified_at, so a figure that moved after
    being checked goes back to needing a check with nothing to remember.

    The line's tick also lasts only the IST day it was given. That is read from
    the signatures rather than reset by a job; see `verif` in latest_stock_service.
    """
    day = None
    if body.day:
        day = latest_stock_service.normalise_date(body.day)
        if day is None:
            raise HTTPException(400, detail={
                "error": "invalid_day",
                "message": f"Invalid day {body.day!r}; expected YYYY-MM-DD",
                "details": {"day": body.day}})

    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        # Scope-check the place the caller is signing off, so a verifier cannot
        # sign for a warehouse they are not assigned to.
        places = await latest_stock_service.fetch_places(conn)
        whs, _ = _read_scope(user, places)
        if body.warehouse:
            if transactions_service._normalise_warehouse(body.warehouse) not in whs:
                raise HTTPException(403, detail={
                    "error": "warehouse_not_allowed",
                    "message": f"You are not assigned to warehouse {body.warehouse!r}.",
                    "details": {"allowed_warehouses": whs}})

        async with conn.transaction():
            try:
                result = await transactions_service.verify_entries(
                    conn,
                    actor=_actor(user),
                    day=day,
                    warehouse=body.warehouse,
                    location=body.location,
                    item_name=body.item_name,
                    stock_type=body.stock_type,
                    entry_ids=body.entry_ids,
                    verified=body.verified,
                )
            except asyncpg.PostgresError as exc:
                # The other write in this module, and it had no database-error
                # handling either. A sign-off that fails silently is worse than a
                # posting that does: the figure stays unverified and the person
                # who tried has no reason to think it did not work.
                raise _db_failure(
                    exc, "verify_entries", day=body.day, warehouse=body.warehouse,
                    floor=body.location, item=body.item_name, actor=_actor(user),
                ) from exc
    return result


@router.post("/transactions/verify")
async def verify_transactions(
    request: Request,
    body: VerifyTransactionsBody = Body(...),
    user: AuthUser = Depends(require_permission("stock_take", action="verify")),
) -> dict[str, Any]:
    """Sign off individual postings, by txn_id. The other half of the sign-off.

    Gated on `verify` exactly as the line-level endpoint is, and for the same
    reason: the stock_take role deliberately does not hold it, because the point
    of a sign-off is that someone other than the poster gives it
    (app/db/108_stock_take_verification_role.sql).

    WHAT ELSE MOVES. Every posting this touches drags its line with it -- when
    the last unsigned posting for an article, place, stock type and IST day is
    signed, that day's adjustment row in new_stock_entries is signed too; when
    one is un-signed, the row's signature comes off. The response says how many
    rows moved, so the caller can refresh what it needs rather than guessing.

    SCOPE IS CHECKED ON THE ROWS THEMSELVES, not on the request: txn_ids name
    postings, and a poster's warehouse is a property of those rows. Naming a
    posting outside the caller's scope is a 403 rather than a silent skip -- a
    verifier who thinks they signed twenty rows and signed eighteen has been
    told something untrue.
    """
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        places = await latest_stock_service.fetch_places(conn)
        whs, _ = _read_scope(user, places)

        rows = await conn.fetch(
            "SELECT txn_id, warehouse FROM stocktake_transactions "
            "WHERE txn_id = ANY($1::bigint[])", body.txn_ids)
        found = {r["txn_id"] for r in rows}
        if missing := [t for t in body.txn_ids if t not in found]:
            raise HTTPException(404, detail={
                "error": "unknown_transaction",
                "message": f"{len(missing)} transaction(s) do not exist.",
                "details": {"txn_ids": missing[:20]}})

        outside = sorted({
            r["warehouse"] for r in rows
            if transactions_service._normalise_warehouse(r["warehouse"]) not in whs})
        if outside:
            raise HTTPException(403, detail={
                "error": "warehouse_not_allowed",
                "message": "You are not assigned to "
                           + ", ".join(repr(w) for w in outside) + ".",
                "details": {"allowed_warehouses": whs}})

        async with conn.transaction():
            try:
                return await transactions_service.verify_transactions(
                    conn, actor=_actor(user), txn_ids=body.txn_ids,
                    verified=body.verified)
            except asyncpg.PostgresError as exc:
                raise _db_failure(
                    exc, "verify_transactions", txn_ids=body.txn_ids[:20],
                    verified=body.verified, actor=_actor(user),
                ) from exc


@router.get("/transactions/export")
async def export_transactions(
    request: Request,
    warehouse: Optional[str] = _LEDGER_QUERY["warehouse"],
    location: Optional[str] = _LEDGER_QUERY["location"],
    item_name: Optional[str] = _LEDGER_QUERY["item_name"],
    item_search: Optional[str] = _LEDGER_QUERY["item_search"],
    stock_type: Optional[str] = _LEDGER_QUERY["stock_type"],
    operation: Optional[str] = _LEDGER_QUERY["operation"],
    on_date: Optional[str] = _LEDGER_QUERY["on_date"],
    date_from: Optional[str] = _LEDGER_QUERY["date_from"],
    date_to: Optional[str] = _LEDGER_QUERY["date_to"],
    user: AuthUser = Depends(require_permission("stock_take", action="export")),
) -> StreamingResponse:
    """Every matching ledger row as .xlsx — deliberately UNPAGINATED.

    No page/pageSize is accepted at all. A truncated export is worse than a slow
    one: the recipient cannot tell it is partial, and the active filters are
    stamped into the sheet header so the numbers stay attributable once the file
    leaves this screen.
    """
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        try:
            rows, applied = await transactions_service.export_transactions(
                conn, warehouse=warehouse, location=location, item_name=item_name,
                item_search=item_search, stock_type=stock_type,
                operation=operation, on_date=on_date, date_from=date_from, date_to=date_to)
        except ValueError as exc:
            raise _bad_filter(exc) from exc

    stream = export_xlsx.build_ledger_workbook(rows, applied, _actor(user))
    stamp = (on_date or date_from or "all").replace("-", "")
    filename = f"stock-transactions-{stamp}.xlsx"
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            # The browser fetch reads this to size a progress hint, and it makes a
            # truncated download detectable rather than silent.
            "X-Total-Rows": str(len(rows)),
        },
    )


def _floor_stock_place(user: AuthUser, warehouse: Optional[str], floor: Optional[str]) -> tuple[str, str]:
    """The (warehouse, floor) this caller may read the floor stock of, or an HTTP error.

    Read straight off the caller's GRANTS, not off `places`: a job card's floor can
    hold no counts yet, and refusing it would report a permissions problem where
    the truth is "nothing recorded here". Empty grants mean "no restriction"
    (auth_schema.sql:35), the same rule as _read_scope.
    """
    wh = transactions_service._normalise_warehouse(warehouse)
    fl = (floor or "").strip()
    if not wh or not fl:
        raise HTTPException(400, detail={
            "error": "place_required",
            "message": "Pick a warehouse and a floor to see its stock.",
            "details": {"warehouse": warehouse, "floorName": floor}})
    place_scope.assert_place_allowed(user, wh, fl)
    return wh, fl


@router.get("/floor-stock")
async def floor_stock(
    request: Request,
    warehouse: Optional[str] = Query(None, description="Warehouse code; W-202 and W202 both work"),
    floor_name: Optional[str] = Query(None, alias="floorName", description="Floor name"),
    user: AuthUser = Depends(require_permission("stock_take", action="view")),
) -> dict[str, Any]:
    """Every article recorded at one warehouse + floor: latest count there, plus
    adjustments posted there since, largest first. Read-only.

    The job card's "Material allocation and requisition" tab reads this for the
    job card's own plant and floor.
    """
    wh, fl = _floor_stock_place(user, warehouse, floor_name)
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        return await floor_stock_service.fetch_floor_stock(conn, warehouse=wh, floor=fl)


@router.get("/balance")
async def balance(
    request: Request,
    item_name: str = Query(..., alias="itemName"),
    stock_type: str = Query("Fresh Stock", alias="stockType"),
    warehouse: Optional[str] = Query(None),
    location: Optional[str] = Query(None),
    user: AuthUser = Depends(require_permission("stock_take", action="view")),
) -> dict[str, Any]:
    """Counted + netted balance for one article at the caller's scope.

    The form reads this as the operator picks an article, so the overdraw warning
    appears before submit rather than after.
    """
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        avail_w, avail_f, places = await _available(conn)
        try:
            wh, loc = transactions_service.resolve_scope(
                user, warehouse=warehouse, location=location,
                available_warehouses=avail_w, available_floors=avail_f, places=places)
        except transactions_service.ScopeError as exc:
            status = 400 if exc.code in ("floor_required", "warehouse_required") else 403
            raise HTTPException(status, detail={
                "error": exc.code, "message": exc.message, "details": exc.details}) from exc
        return await transactions_service.current_balance(
            conn, item_name=item_name, stock_type=stock_type, warehouse=wh, location=loc)


# ── Floor count export ─────────────────────────────────────────────────────
# The third read, and the only one that returns rows as counted rather than
# aggregated:
#   GET /latest-stock         netted, one row per article+place
#   GET /transactions/export  the adjustment ledger
#   GET /entries/export       THIS — every individual weighing
# The filter vocabulary is /latest-stock's, so the download matches the screen
# it is launched from; dateFrom/dateTo are added because a raw-row export is
# read by period where the aggregate is read as-of a day.
_ENTRY_QUERY = {
    "warehouse": Query(None, description="Warehouse code(s); repeat the param"),
    "floor_name": Query(None, alias="floorName", description="Floor name(s)"),
    "item_type": Query(None, alias="itemType", description="PM / RM / FG"),
    "category": Query(None, description="Item group(s)"),
    "subcategory": Query(None, description="Item sub-group(s)"),
    "stock_type": Query(None, alias="stockType", description="Fresh Stock / Off Grade/Rejection"),
    "entered_by": Query(None, alias="enteredBy", description="Counter name, substring match"),
    "search": Query(None, description="Free text across item, group, warehouse, floor, counter"),
    "verified": Query(None, description="Filter on the manager verification flag"),
    "date_from": Query(None, alias="dateFrom", description="IST day, YYYY-MM-DD (inclusive)"),
    "date_to": Query(None, alias="dateTo", description="IST day, YYYY-MM-DD (inclusive)"),
}


def _slug(value: Optional[list[str]]) -> str:
    """First selected value, squashed for a filename — the floor app's rule."""
    if not value:
        return ""
    return "_" + "".join(str(value[0]).split())


@router.get("/entries/export")
async def export_entries(
    request: Request,
    warehouse: Optional[list[str]] = _ENTRY_QUERY["warehouse"],
    floor_name: Optional[list[str]] = _ENTRY_QUERY["floor_name"],
    item_type: Optional[list[str]] = _ENTRY_QUERY["item_type"],
    category: Optional[list[str]] = _ENTRY_QUERY["category"],
    subcategory: Optional[list[str]] = _ENTRY_QUERY["subcategory"],
    stock_type: Optional[list[str]] = _ENTRY_QUERY["stock_type"],
    entered_by: Optional[str] = _ENTRY_QUERY["entered_by"],
    search: Optional[str] = _ENTRY_QUERY["search"],
    verified: Optional[bool] = _ENTRY_QUERY["verified"],
    date_from: Optional[str] = _ENTRY_QUERY["date_from"],
    date_to: Optional[str] = _ENTRY_QUERY["date_to"],
    user: AuthUser = Depends(require_permission("stock_take", action="export")),
) -> StreamingResponse:
    """Every matching floor count row as .xlsx — UNPAGINATED, drafts excluded.

    Drafts are not a filter here. A draft is a count the operator has not
    submitted, so exporting one would put an unowned figure in a signed sheet;
    the floor app excludes them too, and both say how many were left out.

    An empty match returns a one-sheet workbook that says so, rather than the
    404 the Express endpoint returns. A download that 404s is indistinguishable
    from a broken endpoint at the browser, and the filters are stamped into the
    sheet, so the file itself explains why it is empty.

    SCOPE: like the other reads in this module, this is gated on authentication
    alone and returns every floor's rows regardless of the caller's
    allowed_floors. That is the module-wide gap, not one this endpoint invents —
    it must be closed here at the same time as /latest-stock, GET /transactions
    and /transactions/export, or it just moves.
    """
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        try:
            rows, applied, drafts = await entries_export.fetch_entries(
                conn,
                warehouse=warehouse, floor_name=floor_name, item_type=item_type,
                category=category, subcategory=subcategory, stock_type=stock_type,
                entered_by=entered_by, search=search, verified=verified,
                date_from=date_from, date_to=date_to,
            )
        except ValueError as exc:
            raise HTTPException(400, detail={
                "error": "invalid_filter", "message": str(exc),
                "details": {"dateFrom": date_from, "dateTo": date_to}}) from exc

    stream = export_xlsx.build_entries_workbook(rows, applied, drafts, _actor(user))
    stamp = (date_to or date_from or date.today().isoformat())
    filename = (f"StockTakeEntries_{stamp}"
                f"{_slug(warehouse)}"
                f"{_slug([_floors.floor_display_any(f, warehouse) for f in floor_name or []])}"
                f"{('_' + ''.join(entered_by.split())) if entered_by else ''}.xlsx")
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            # Lets the caller show a real count and makes a truncated download
            # detectable rather than silent; X-Draft-Rows is what was left out.
            # Both are listed in the CORS expose_headers in main.py — without
            # that a cross-origin fetch reads them back as null, not as an error.
            "X-Total-Rows": str(len(rows)),
            "X-Draft-Rows": str(drafts),
        },
    )


# ── Daily floor checks (migration 142) ─────────────────────────────────────
# A floor where nothing moved has nothing to post, so its last entry date goes
# stale; management wants every floor stock-taken every day. The floor reports
# "checked, no movement" for today and an inventory manager approves or rejects
# it, here or from the WhatsApp notice (floor_check_notify). No stock changes.
# The rules live in floor_check_service so both ways in apply the same ones.

class FloorCheckCreate(BaseModel):
    """Body for POST /floor-checks. warehouse and floor only CHOOSE among the
    places the caller may post to; they are resolved against the token."""

    model_config = ConfigDict(extra="forbid")

    warehouse: Optional[str] = None
    floor: Optional[str] = None
    note: Optional[str] = Field(None, max_length=500)


class FloorCheckDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: str = Field(pattern="^(approve|reject)$")
    reason: Optional[str] = Field(None, max_length=500)


def _check_failure(exc: floor_check_service.FloorCheckError) -> HTTPException:
    return HTTPException(exc.status, detail={
        "error": exc.code, "message": exc.message, "details": exc.details})


def _check_floors(user: AuthUser, places: dict[str, list[str]],
                  warehouse: Optional[str]) -> dict[str, list[str]]:
    """The floors this caller may look at, per warehouse, for the day's list:
    the declared floors (W202, A185) less the merged ones, in walking order."""
    whs, by_wh = _read_scope(user, places)
    if warehouse:
        code = transactions_service._normalise_warehouse(warehouse)
        if code not in whs:
            raise HTTPException(403, detail={
                "error": "warehouse_not_allowed",
                "message": f"You are not assigned to warehouse {warehouse!r}.",
                "details": {"allowed_warehouses": whs}})
        whs = [code]
    out: dict[str, list[str]] = {}
    for wh, declared in _floors.FLOORS_BY_WAREHOUSE.items():
        if wh not in whs:
            continue
        mine = {f.strip().upper() for f in by_wh.get(wh, [])}
        floors = [f for f in _floors.visible_floors(wh, declared) if f.strip().upper() in mine]
        if floors:
            out[wh] = floors
    return out


@router.get("/floor-checks")
async def floor_checks(
    request: Request,
    day: Optional[str] = Query(None, description="YYYY-MM-DD; today (IST) when omitted"),
    warehouse: Optional[str] = Query(None, description="One warehouse; all of yours when omitted"),
    user: AuthUser = Depends(require_permission("stock_take", action="view")),
) -> dict[str, Any]:
    """Every floor you may see, for one day: its last entry up to that day, how
    many entries that day, its "no movement" check and what those add up to."""
    today = floor_check_service.ist_today()
    the_day = latest_stock_service.normalise_date(day) if day else today
    if the_day is None:
        raise HTTPException(400, detail={"error": "invalid_day",
                                         "message": f"Invalid day {day!r}; expected YYYY-MM-DD"})
    if the_day > today:
        raise HTTPException(400, detail={"error": "future_day",
                                         "message": "That day has not happened yet."})
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        places = await latest_stock_service.fetch_places(conn)
        floors = _check_floors(user, places, warehouse)
        return await floor_check_service.floor_status(conn, day=the_day, floors_by_warehouse=floors)


@router.post("/floor-checks", status_code=201)
async def report_floor_check(
    request: Request,
    background: BackgroundTasks,
    body: FloorCheckCreate = Body(...),
    user: AuthUser = Depends(require_permission("stock_take", action="create")),
) -> dict[str, Any]:
    """Report "checked, no movement" for one of your floors, for today. Needs
    `create`, the right to post adjustments on that floor: the same people who
    would have posted had anything moved. The inventory managers are told on
    WhatsApp once the check is saved."""
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        avail_w, avail_f, places = await _available(conn)
        try:
            warehouse, floor = transactions_service.resolve_scope(
                user, warehouse=body.warehouse, location=body.floor,
                available_warehouses=avail_w, available_floors=avail_f, places=places)
        except transactions_service.ScopeError as exc:
            status = 400 if exc.code in ("floor_required", "warehouse_required") else 403
            raise HTTPException(status, detail={
                "error": exc.code, "message": exc.message, "details": exc.details}) from exc
        if warehouse not in _floors.FLOORS_BY_WAREHOUSE:
            raise HTTPException(400, detail={
                "error": "not_a_factory_floor",
                "message": "Daily floor checks are for the floors of "
                           + " and ".join(_floors.FLOORS_BY_WAREHOUSE) + "."})
        async with conn.transaction():
            try:
                check = await floor_check_service.submit_check(
                    conn, warehouse=warehouse, floor=floor, note=body.note,
                    actor=_actor(user), user_id=getattr(user, "user_id", None))
            except floor_check_service.FloorCheckError as exc:
                raise _check_failure(exc) from exc
            except asyncpg.PostgresError as exc:
                raise _db_failure(exc, "report_floor_check", warehouse=warehouse,
                                  floor=floor, actor=_actor(user)) from exc
    # After the commit: the notice must never hold up, or undo, the check.
    background.add_task(floor_check_notify.notify_approvers, pool, check["check_id"])
    return check


@router.post("/floor-checks/{check_id}/decision")
async def decide_floor_check(
    request: Request,
    check_id: int,
    body: FloorCheckDecision = Body(...),
    user: AuthUser = Depends(require_permission("stock_take", action="approve")),
) -> dict[str, Any]:
    """Approve or reject a floor's pending check. Gated on `approve`
    (inventory_manager, migration 142). Nobody decides their own check."""
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        places = await latest_stock_service.fetch_places(conn)
        whs, _ = _read_scope(user, places)
        async with conn.transaction():
            try:
                check = await floor_check_service.get_check(conn, check_id)
                if check is None:
                    raise floor_check_service.FloorCheckError(
                        "not_found", f"There is no floor check #{check_id}.", status=404)
                if check["warehouse"] not in whs:
                    raise floor_check_service.FloorCheckError(
                        "warehouse_not_allowed",
                        f"You are not assigned to warehouse {check['warehouse']}.", status=403)
                return await floor_check_service.decide(
                    conn, check_id=check_id, approve=body.decision == "approve",
                    reason=body.reason, actor=_actor(user),
                    user_id=getattr(user, "user_id", None), via="erp")
            except floor_check_service.FloorCheckError as exc:
                raise _check_failure(exc) from exc
            except asyncpg.PostgresError as exc:
                raise _db_failure(exc, "decide_floor_check", check_id=check_id,
                                  decision=body.decision, actor=_actor(user)) from exc


# ── Cold storage report upload ──────────────────────────────────────────────
# The Savla / Rishi report, uploaded on the Stock Take page instead of being run
# through scripts/gen_cold_storage_load.py by hand. Preview first (loaded and
# rolled back), then apply: the stock goes in, Stock Take is read back, and only
# then does the stock summary mail go out. A failed mail leaves the stock in and
# can be sent again.
#
# GATED ON stock_take / upload (migration 164): inventory_manager and admin. Not
# `create`: the stock_take role posts adjustments on its own floors, whereas this
# replaces the whole cold storage position in one go.

def _cold_failure(exc: cold_report_load.ColdReportError) -> HTTPException:
    return HTTPException(exc.status, detail={
        "error": exc.code, "message": exc.message, "details": exc.details})


class ColdReportApply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=32, max_length=32)


@router.post("/cold-report/preview")
async def cold_report_preview(
    request: Request,
    file: UploadFile = File(...),
    user: AuthUser = Depends(require_permission("stock_take", action="upload")),
) -> dict[str, Any]:
    """Read the report and load it in a transaction that is rolled back: what
    would be written, per store against the last load, and what is left out.
    Writes nothing. Returns a token for /cold-report/apply."""
    data = await file.read(cold_report_upload.MAX_BYTES + 1)
    try:
        return await cold_report_upload.preview(
            request.app.state.db_pool, data, file.filename or "report.xlsx",
            uploaded_by=_actor(user), user_id=getattr(user, "user_id", None))
    except cold_report_load.ColdReportError as exc:
        raise _cold_failure(exc) from exc
    except asyncpg.PostgresError as exc:
        raise _db_failure(exc, "cold_report_preview", file=file.filename, actor=_actor(user)) from exc


@router.post("/cold-report/apply")
async def cold_report_apply(
    request: Request,
    body: ColdReportApply = Body(...),
    user: AuthUser = Depends(require_permission("stock_take", action="upload")),
) -> dict[str, Any]:
    """Load a previewed report into Stock Take, then send the stock summary mail.
    The mail's outcome is in `mail`; the stock is in either way."""
    try:
        return await cold_report_upload.apply(
            request.app.state.db_pool, request.app.state.settings, body.token,
            uploaded_by=_actor(user), user_id=getattr(user, "user_id", None))
    except cold_report_load.ColdReportError as exc:
        raise _cold_failure(exc) from exc
    except asyncpg.PostgresError as exc:
        raise _db_failure(exc, "cold_report_apply", token=body.token, actor=_actor(user)) from exc


@router.post("/cold-report/{entry_id}/mail")
async def cold_report_resend_mail(
    request: Request,
    entry_id: str,
    user: AuthUser = Depends(require_permission("stock_take", action="upload")),
) -> dict[str, Any]:
    """Send the stock summary mail again for a day loaded through the upload."""
    try:
        return await cold_report_upload.resend(
            request.app.state.db_pool, request.app.state.settings, entry_id, by=_actor(user))
    except cold_report_load.ColdReportError as exc:
        raise _cold_failure(exc) from exc


@router.get("/cold-report/history")
async def cold_report_history(
    request: Request,
    limit: int = Query(30, ge=1, le=200),
    user: AuthUser = Depends(require_permission("stock_take", action="upload")),
) -> dict[str, Any]:
    """The cold storage loads in Stock Take, newest first: who uploaded each and
    whether its mail went (loads made by script show as not uploaded)."""
    return {"loads": await cold_report_upload.history(request.app.state.db_pool, limit)}
