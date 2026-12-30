"""Process orders against projections, for SO Creation (migration 167).

    GET  /api/v1/production/projection-orders                   plans view
         live projections, what is ordered, each order's linked / unlinked kg
    GET  /api/v1/production/projection-orders/{id}/bom          plans view
         the article's active BOM, for the plan builder card
    GET  /api/v1/production/plans-v2/lines/{id}/so-candidates   plans view
         the SO rows a projection order can be linked to
    POST /api/v1/production/plans-v2/lines/{id}/link-so         plans create
         move the order's kg onto the ticked SO rows

A projection order itself is made by POST /plans-v2 with a line carrying
projection_id (plan_v2.create_plan). Logic: services/projection_orders.py;
design: docs/superpowers/specs/2026-12-30-projection-process-orders-design.md.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.modules.auth.middleware import AuthUser, require_permission
from app.modules.production.services import projection_orders as svc

router = APIRouter(prefix="/api/v1/production", tags=["Projection orders"])


@asynccontextmanager
async def _installed():
    """Before migration 167 (no plan_line_so_link / projection_id) the routes
    answer 503 saying so, not a 500. ProjectionRefusal becomes its own status."""
    try:
        yield
    except (asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError):
        raise HTTPException(503, detail={
            "error": "migration_167_missing",
            "message": ("Projection process orders are not set up on this server yet: migration "
                        "167 is applied when the backend restarts."),
        })
    except svc.ProjectionRefusal as refusal:
        raise HTTPException(refusal.status, detail=refusal.as_detail())


class LinkSoRequest(BaseModel):
    so_fulfillment_ids: list[int]


@router.get("/projection-orders")
async def list_projection_orders(
    request: Request,
    user: AuthUser = Depends(require_permission("production", "plans", action="view")),
):
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _installed():
        return await svc.list_projection_orders(conn)


@router.get("/projection-orders/{projection_id}/bom")
async def projection_bom(
    request: Request,
    projection_id: int,
    user: AuthUser = Depends(require_permission("production", "plans", action="view")),
):
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _installed():
        return await svc.projection_bom(conn, projection_id)


@router.get("/plans-v2/lines/{plan_line_id}/so-candidates")
async def so_candidates(
    request: Request,
    plan_line_id: int,
    user: AuthUser = Depends(require_permission("production", "plans", action="view")),
):
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _installed():
        return await svc.so_candidates(conn, plan_line_id)


@router.post("/plans-v2/lines/{plan_line_id}/link-so")
async def link_so(
    request: Request,
    plan_line_id: int,
    body: LinkSoRequest,
    user: AuthUser = Depends(require_permission("production", "plans", action="create")),
):
    """Move a projection order's unlinked kg onto the ticked SO rows, in the
    order ticked, each up to its pending kg; the rest stays to link later. The
    order's plan must be in the user's factories."""
    from app.modules.production.router import _LINE_FACTORY_SQL, _refuse_outside_warehouse
    pool = request.app.state.db_pool
    async with pool.acquire() as conn, _installed():
        async with conn.transaction():
            _refuse_outside_warehouse(user, await conn.fetchval(_LINE_FACTORY_SQL, plan_line_id),
                                      what="process order")
            return await svc.link_so(
                conn, plan_line_id, body.so_fulfillment_ids,
                actor=(getattr(user, "full_name", None) or getattr(user, "phone", None)),
                actor_user_id=getattr(user, "user_id", None),
            )
