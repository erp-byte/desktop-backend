"""/api/v1/projections/* — what a customer is expected to buy.

    GET    /api/v1/projections                    list, newest first; ?search= ?page= ?page_size= (view)
    GET    /api/v1/projections/articles           ?q= articles to pick from the master, best first (view)
    POST   /api/v1/projections                    save a new projection (create)
    GET    /api/v1/projections/{projection_id}    one projection (view)
    PUT    /api/v1/projections/{projection_id}    change its customer, article, quantity, value (edit)
    DELETE /api/v1/projections/{projection_id}    delete it (soft) (delete)

A projection is an 8-digit id, a customer name, an article from the article
master (sent as its all_sku sku_id), a quantity in kg and a value in INR
(services/projection_service.py, app/db/166_projections.sql).

Gated on the `projections` permission module: view / create / edit / delete.
Admins hold all four and so does the `projections` role (166). Who made or
changed a projection is the access token's user; no body field can name one.

Until migration 166 has been applied these routes answer 503 "not installed".
The server applies it by itself at start (app/db/startup_migrations.py).
"""
from __future__ import annotations

from typing import Any, Optional, Union

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.modules.auth.middleware import AuthUser, require_permission
from app.modules.projections.services import projection_service as svc

router = APIRouter(prefix="/api/v1/projections", tags=["Projections"])


def _perm(action: str):
    return require_permission("projections", action=action)


class ProjectionBody(BaseModel):
    customer_name: str = Field(..., min_length=1, max_length=svc.MAX_CUSTOMER_NAME * 2)
    # The article's all_sku sku_id, from GET /articles.
    sku_id: int
    # A number or its text.
    quantity_kg: Union[float, str]
    value_inr: Union[float, str]


def _http(exc: svc.ProjectionError) -> HTTPException:
    return HTTPException(exc.status, detail={
        "error": exc.error, "message": exc.message, "details": exc.details})


def _not_installed() -> HTTPException:
    return HTTPException(503, detail={
        "error": "projections_not_installed",
        "message": "Projections is not installed yet: migration 166_projections.sql has not been "
                   "applied. Restart the server to apply it.",
        "details": {}})


@router.get("")
async def list_projections(
    request: Request,
    search: Optional[str] = Query(None, max_length=200),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=svc.MAX_PAGE_SIZE),
    user: AuthUser = Depends(_perm("view")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn:
            return await svc.list_projections(conn, search=search, page=page, page_size=page_size)
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


# Declared before /{projection_id} so "articles" is never read as an id.
@router.get("/articles")
async def search_articles(
    request: Request,
    q: str = Query("", max_length=200),
    limit: int = Query(svc.ARTICLE_LIMIT, ge=1, le=svc.ARTICLE_LIMIT),
    user: AuthUser = Depends(_perm("view")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    async with pool.acquire() as conn:
        return {"results": await svc.search_articles(conn, q, limit=limit)}


@router.post("", status_code=201)
async def create_projection(
    request: Request, body: ProjectionBody, user: AuthUser = Depends(_perm("create")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn, conn.transaction():
            return await svc.create_projection(
                conn, user, customer_name=body.customer_name, sku_id=body.sku_id,
                quantity_kg=body.quantity_kg, value_inr=body.value_inr)
    except svc.ProjectionError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.get("/{projection_id}")
async def get_projection(
    request: Request, projection_id: int, user: AuthUser = Depends(_perm("view")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn:
            return await svc.get_projection(conn, projection_id)
    except svc.ProjectionError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.put("/{projection_id}")
async def update_projection(
    request: Request, projection_id: int, body: ProjectionBody,
    user: AuthUser = Depends(_perm("edit")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn, conn.transaction():
            return await svc.update_projection(
                conn, user, projection_id, customer_name=body.customer_name, sku_id=body.sku_id,
                quantity_kg=body.quantity_kg, value_inr=body.value_inr)
    except svc.ProjectionError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None


@router.delete("/{projection_id}")
async def delete_projection(
    request: Request, projection_id: int, user: AuthUser = Depends(_perm("delete")),
) -> dict[str, Any]:
    pool = request.app.state.db_pool
    try:
        async with pool.acquire() as conn, conn.transaction():
            return await svc.delete_projection(conn, user, projection_id)
    except svc.ProjectionError as exc:
        raise _http(exc) from None
    except asyncpg.UndefinedTableError:
        raise _not_installed() from None
