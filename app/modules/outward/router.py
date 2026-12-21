"""/api/v1/outward/* — boxes sent out against an invoice.

    GET    /api/v1/outward                              list, newest first; ?search= (view)
    POST   /api/v1/outward                              open an outward (create)
    GET    /api/v1/outward/{outward_id}                 the outward, its boxes, totals (view)
    GET    /api/v1/outward/{outward_id}/box-lookup      ?code= a scanned box's details from sfg_box (create)
    POST   /api/v1/outward/{outward_id}/boxes           save a scanned box with its gross weight (create)
    DELETE /api/v1/outward/{outward_id}/boxes/{carton_id}  take a box off (create)
    PUT    /api/v1/outward/{outward_id}/dc              the customer and site its delivery challan prints (create)

An outward is opened with the invoice number, transport details and the empty
carton weight. Each scanned box is looked up in sfg_box, the operator types its
gross weight, and it is saved with net = gross - empty carton weight
(services/outward_service.py, app/db/156_outward.sql).

Gated on the `outward` permission module: view / create. Admins hold both
(migration 156) and so does the `outward` role (157_outward_role.sql). The actor
of each step is the access token's user; no body field can name one.

An outward prints a delivery challan and gate pass. The web app draws them from
GET /{outward_id}; PUT /{outward_id}/dc keeps the customer's name and address
and the site the goods leave from, which the outward is not opened with
(app/db/161_outward_dc.sql).

Until migration 156 has been run these routes answer 503 "not installed". Until
161 has been run only PUT …/dc does; GET /{outward_id} answers dc_ready false.
"""
from __future__ import annotations

from typing import Any, Optional, Union

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.modules.auth.middleware import AuthUser, require_permission
from app.modules.outward.services import outward_service as svc

router = APIRouter(prefix="/api/v1/outward", tags=["Outward"])


def _perm(action: str):
    return require_permission("outward", action=action)


class CreateOutwardBody(BaseModel):
    invoice_number: str = Field(..., min_length=1, max_length=100)
    vehicle_number: str = Field(..., min_length=1, max_length=50)
    transporter_name: Optional[str] = Field(None, max_length=200)
    driver_name: Optional[str] = Field(None, max_length=200)
    driver_phone: Optional[str] = Field(None, max_length=30)
    lr_number: Optional[str] = Field(None, max_length=100)
    # A number or its text, in kg.
    empty_carton_weight: Union[float, str]


class SaveBoxBody(BaseModel):
    # The raw QR: a carton sticker's box id, or a warehouse label's {"tx","bi"}.
    code: str = Field(..., min_length=1, max_length=2000)
    gross_weight: Union[float, str]


class DcDetailsBody(BaseModel):
    customer_name: str = Field(..., min_length=1, max_length=svc.MAX_CUSTOMER_NAME)
    # As typed: may be several lines.
    customer_address: str = Field(..., min_length=1, max_length=svc.MAX_CUSTOMER_ADDRESS)
    # One of our sites, by any spelling the site table knows.
    from_site: str = Field(..., min_length=1, max_length=100)


def _http(exc: svc.OutwardError) -> HTTPException:
    return HTTPException(exc.status, detail={
        "error": exc.error, "message": exc.message, "details": exc.details})


def _not_installed() -> HTTPException:
    return HTTPException(503, detail={
        "error": "outward_not_installed",
        "message": "Outward is not installed yet: run migration 156_outward.sql.", "details": {}})


@router.get("")
async def list_outwards(
    request: Request,
    search: Optional[str] = Query(None, max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=svc.MAX_PAGE_SIZE),
    user: AuthUser = Depends(_perm("view")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn:
            return await svc.list_outwards(conn, search=search, page=page, page_size=page_size)
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.post("", status_code=201)
async def create_outward(
    request: Request, body: CreateOutwardBody, user: AuthUser = Depends(_perm("create")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn, conn.transaction():
            return await svc.create_outward(
                conn, user, invoice_number=body.invoice_number, vehicle_number=body.vehicle_number,
                empty_carton_weight=body.empty_carton_weight, transporter_name=body.transporter_name,
                driver_name=body.driver_name, driver_phone=body.driver_phone, lr_number=body.lr_number)
    except svc.OutwardError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.get("/{outward_id}")
async def get_outward(
    request: Request, outward_id: int, user: AuthUser = Depends(_perm("view")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn:
            return await svc.get_outward(conn, outward_id)
    except svc.OutwardError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.get("/{outward_id}/box-lookup")
async def lookup_box(
    request: Request, outward_id: int,
    code: str = Query(..., min_length=1, max_length=2000),
    user: AuthUser = Depends(_perm("create")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn:
            return await svc.lookup_box(conn, outward_id, code)
    except svc.OutwardError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.post("/{outward_id}/boxes", status_code=201)
async def save_box(
    request: Request, outward_id: int, body: SaveBoxBody,
    user: AuthUser = Depends(_perm("create")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn, conn.transaction():
            return await svc.save_box(
                conn, user, outward_id, raw_code=body.code, gross_weight=body.gross_weight)
    except svc.OutwardError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.delete("/{outward_id}/boxes/{carton_id}")
async def remove_box(
    request: Request, outward_id: int, carton_id: str,
    user: AuthUser = Depends(_perm("create")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn, conn.transaction():
            return await svc.remove_box(conn, outward_id, carton_id)
    except svc.OutwardError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.put("/{outward_id}/dc")
async def save_dc_details(
    request: Request, outward_id: int, body: DcDetailsBody,
    user: AuthUser = Depends(_perm("create")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn, conn.transaction():
            return await svc.save_dc_details(
                conn, outward_id, customer_name=body.customer_name,
                customer_address=body.customer_address, from_site=body.from_site)
    except svc.OutwardError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedColumnError:
        raise HTTPException(503, detail={
            "error": "outward_dc_not_installed",
            "message": "Print DC is not installed yet: run migration 161_outward_dc.sql.",
            "details": {}}) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None
