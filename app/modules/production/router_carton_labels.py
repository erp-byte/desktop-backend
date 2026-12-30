"""Carton label master — /api/v1/production/carton-labels (migrations 143, 144, 151, 152).

    GET   /carton-labels                     list + articles still to set up   carton_labels view
    POST  /carton-labels                     add an article                     carton_labels create
    PATCH /carton-labels/{label_id}          edit (only the fields sent)        carton_labels update
    GET   /carton-labels/job-card/{id}       the sticker data for one job card  job_cards view
    GET   /carton-labels/job-card/{id}/cartons   cartons printed on it          box_printing view
    POST  /carton-labels/job-card/{id}/cartons   mint + print N cartons         box_printing create

The job-card read is gated on job_cards view, not carton_labels view: whoever
can open the packaging card prints its stickers, without being able to see or
edit the master. Printing writes nothing. Logic lives in
services/carton_label_service.py.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Optional

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.modules.auth.middleware import AuthUser, require_permission
from app.modules.production.services import carton_label_service as svc
from app.modules.production.services import projection_orders

router = APIRouter(prefix="/api/v1/production/carton-labels", tags=["Carton Labels"])

_CONFLICT_CODES = {"already_exists"}


def _actor(user: AuthUser) -> str:
    """Display name for updated_by, from the token — never the request body."""
    return (getattr(user, "full_name", None)
            or getattr(user, "email", None)
            or getattr(user, "phone", None)
            or f"user:{getattr(user, 'user_id', '?')}")


def _customer(customer_key: str) -> str:
    key = (customer_key or "").strip().lower()
    if key not in svc.CUSTOMERS:
        raise HTTPException(400, detail={
            "error": "unknown_customer",
            "message": f"No carton sticker format for customer '{customer_key}'",
            "details": {"known": sorted(svc.CUSTOMERS)}})
    return key


@asynccontextmanager
async def _master_installed():
    """A database without migration 143, with an early copy of it (no
    sfg_box.packed_on), or without 144 (no Del Monte columns) answers 503 saying
    what to run, not a 500 (a 500 also loses the CORS headers, so the browser
    reports it as CORS)."""
    try:
        yield
    except asyncpg.UndefinedTableError:
        raise HTTPException(503, detail={
            "error": "master_not_installed",
            "message": "The carton label master is not installed on this database yet "
                       "(migration 143_carton_label_master.sql).",
        }) from None
    except asyncpg.UndefinedColumnError:
        raise HTTPException(503, detail={
            "error": "master_not_installed",
            "message": "This database is missing carton label columns — run "
                       "143_carton_label_master.sql, 144_carton_label_delmonte.sql and "
                       "152_carton_label_more_formats.sql (all safe to re-run).",
        }) from None
    except asyncpg.CheckViolationError as e:
        # The MRP became optional on 22 Dec 2026; a database still carrying
        # 143's check refuses a DMart-brand row without one until 162 is run.
        if getattr(e, "constraint_name", None) == "ck_carton_label_mrp_brand":
            raise HTTPException(503, detail={
                "error": "master_not_installed",
                "message": "This database still needs an MRP on a DMart-brand label — run "
                           "162_carton_label_mrp_optional.sql (safe to re-run), then save again.",
            }) from None
        # A row for a customer or layout this database's CHECKs do not name
        # yet: Apollo needs migration 151, the label files of 20 Dec 2026 need 152.
        if getattr(e, "constraint_name", None) not in ("ck_carton_label_customer", "ck_carton_label_format"):
            raise
        raise HTTPException(503, detail={
            "error": "master_not_installed",
            "message": "This database's carton label master doesn't take this customer's stickers yet — "
                       "run 151_carton_label_apollo.sql, 152_carton_label_more_formats.sql and "
                       "155_carton_label_ship_to_importer.sql (all safe to re-run).",
        }) from None


def _raise_if_error(result: dict) -> None:
    err = result.get("error")
    if err:
        raise HTTPException(409 if err in _CONFLICT_CODES else 400, detail=result)


class CartonLabelCreate(BaseModel):
    fg_sku_name: str = Field(..., max_length=300)
    label_format: str
    name_on_label: str = Field(..., max_length=200)
    pack_size_g: float
    packets_per_carton: int
    mrp: Optional[float] = None
    shelf_life_months: int
    importer_name: Optional[str] = Field(None, max_length=200)
    importer_address: Optional[str] = Field(None, max_length=500)
    importer_fssai: Optional[str] = Field(None, max_length=40)
    country_of_origin: Optional[str] = Field(None, max_length=80)
    ean_code: Optional[str] = Field(None, max_length=20)
    marketer_name: Optional[str] = Field(None, max_length=200)
    marketer_address: Optional[str] = Field(None, max_length=500)
    marketer_fssai: Optional[str] = Field(None, max_length=40)
    packer_name: Optional[str] = Field(None, max_length=200)
    packer_address: Optional[str] = Field(None, max_length=500)
    packer_fssai: Optional[str] = Field(None, max_length=40)
    storage_text: Optional[str] = Field(None, max_length=300)
    article_no: Optional[str] = Field(None, max_length=40)
    ingredients: Optional[str] = Field(None, max_length=300)
    packer_caption: Optional[str] = Field(None, max_length=80)
    is_active: bool = True


class CartonLabelPatch(BaseModel):
    fg_sku_name: Optional[str] = Field(None, max_length=300)
    label_format: Optional[str] = None
    name_on_label: Optional[str] = Field(None, max_length=200)
    pack_size_g: Optional[float] = None
    packets_per_carton: Optional[int] = None
    mrp: Optional[float] = None
    shelf_life_months: Optional[int] = None
    importer_name: Optional[str] = Field(None, max_length=200)
    importer_address: Optional[str] = Field(None, max_length=500)
    importer_fssai: Optional[str] = Field(None, max_length=40)
    country_of_origin: Optional[str] = Field(None, max_length=80)
    ean_code: Optional[str] = Field(None, max_length=20)
    marketer_name: Optional[str] = Field(None, max_length=200)
    marketer_address: Optional[str] = Field(None, max_length=500)
    marketer_fssai: Optional[str] = Field(None, max_length=40)
    packer_name: Optional[str] = Field(None, max_length=200)
    packer_address: Optional[str] = Field(None, max_length=500)
    packer_fssai: Optional[str] = Field(None, max_length=40)
    storage_text: Optional[str] = Field(None, max_length=300)
    article_no: Optional[str] = Field(None, max_length=40)
    ingredients: Optional[str] = Field(None, max_length=300)
    packer_caption: Optional[str] = Field(None, max_length=80)
    is_active: Optional[bool] = None


# Literal segment declared before /{label_id} routes.
@router.get("/job-card/{job_card_id}")
async def carton_label_for_job_card(
    request: Request,
    job_card_id: int,
    user: AuthUser = Depends(require_permission("production", "job_cards", action="view")),
):
    """The carton sticker data for one job card: its customer (resolved to a
    sticker format) and the active master row for its article. `label` is null
    with a `reason` (no_format_for_customer / article_not_set_up) otherwise."""
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        result = await svc.label_for_job_card(conn, job_card_id)
    if result is None:
        raise HTTPException(404, detail={"error": "not_found",
                                         "message": f"Job card {job_card_id} not found"})
    return result


@router.get("")
async def list_carton_labels(
    request: Request,
    customer_key: str = Query("dmart"),
    include_inactive: bool = Query(False),
    user: AuthUser = Depends(require_permission("production", "carton_labels", action="view")),
):
    key = _customer(customer_key)
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _master_installed():
        result = await svc.list_labels(conn, key, include_inactive=include_inactive)
        result["missing_articles"] = await svc.missing_articles(conn, key)
    return result


@router.post("", status_code=201)
async def create_carton_label(
    request: Request,
    body: CartonLabelCreate,
    customer_key: str = Query("dmart"),
    user: AuthUser = Depends(require_permission("production", "carton_labels", action="create")),
):
    key = _customer(customer_key)
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _master_installed():
        async with conn.transaction():
            result = await svc.create_label(conn, key, body.model_dump(), actor=_actor(user))
            _raise_if_error(result)
    return result


@router.patch("/{label_id}")
async def update_carton_label(
    request: Request,
    label_id: int,
    body: CartonLabelPatch,
    user: AuthUser = Depends(require_permission("production", "carton_labels", action="update")),
):
    # exclude_unset: a field left out is untouched; a field sent as null is
    # cleared (and refused by the row check where the column is required).
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _master_installed():
        async with conn.transaction():
            result = await svc.update_label(
                conn, label_id, body.model_dump(exclude_unset=True), actor=_actor(user))
            if result is None:
                raise HTTPException(404, detail={"error": "not_found",
                                                 "message": f"Carton label {label_id} not found"})
            _raise_if_error(result)
    return result


class CartonPrintRequest(BaseModel):
    count: int
    packets: int
    batch_no: str = Field(..., max_length=60)
    packed_on: str = Field(..., description="Packing date, YYYY-MM-DD")


@router.get("/job-card/{job_card_id}/cartons")
async def list_job_card_cartons(
    request: Request,
    job_card_id: int,
    user: AuthUser = Depends(require_permission("production", "job_cards", "box_printing", action="view")),
):
    """Carton boxes printed on this card (newest first), for reprinting."""
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _master_installed():
        return {"job_card_id": job_card_id, "cartons": await svc.list_cartons(conn, job_card_id)}


@router.post("/job-card/{job_card_id}/cartons", status_code=201)
async def print_job_card_cartons(
    request: Request,
    job_card_id: int,
    body: CartonPrintRequest,
    user: AuthUser = Depends(require_permission("production", "job_cards", "box_printing", action="create")),
):
    """Mint one carton box per sticker on a packing card; the browser prints a
    sticker per returned box id, each with its own QR. Same permission as the
    other box printing on the card."""
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _master_installed():
        async with conn.transaction():
            # A process order made against a projection prints no sticker
            # until an SO is linked to it (design 4.5).
            held = await projection_orders.waiting_refusal_for_card(conn, job_card_id)
            if held:
                raise HTTPException(409, detail=held)
            result = await svc.mint_cartons(
                conn, job_card_id, count=body.count, packets=body.packets,
                batch_no=body.batch_no, packed_on=body.packed_on, actor=_actor(user))
            if result is None:
                raise HTTPException(404, detail={"error": "not_found",
                                                 "message": f"Job card {job_card_id} not found"})
            _raise_if_error(result)
    return result
