import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg

import hmac as _hmac

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from mangum import Mangum
from pydantic import BaseModel

from app.config import Settings
from app.core.middleware import request_context
from app.core.openapi_tags import apply_module_feature_tags
from app.db.connection import create_pool, close_pool
from app.db.startup_migrations import run_startup_migrations
from app.modules.auth.router import router as auth_router
from app.modules.so.router import router as so_router
from app.modules.purchase.router import router as purchase_router
from app.modules.purchase.po_router import router as po_router
from app.modules.receipt.router import router as receipt_router
from app.modules.ncr.router import router as ncr_router
from app.modules.production.router import router as production_router
from app.modules.production.router_amendments import router as production_amendments_router
from app.modules.production.router_carton_labels import router as production_carton_labels_router
from app.modules.production.router_projection_orders import router as production_projection_orders_router
from app.modules.production.router_audit import router as production_audit_router
from app.modules.production.router_accounting_crud import router as production_accounting_crud_router
from app.modules.amendment_router import router as amendment_router
from app.modules.vendor.router import router as vendor_router
from app.modules.sample.router import router as sample_router
from app.modules.transfer.router import router as transfer_router
from app.modules.transfer.request_email_router import router as transfer_request_email_router
from app.modules.transfer.services import request_notify as transfer_request_notify
from app.modules.cold_storage.router import router as cold_storage_router
from app.modules.lookups_router import router as lookups_router
from app.modules.qc.router import router as qc_router
from app.modules.packing.router import router as packing_router
from app.modules.customer_returns.router import router as customer_returns_router
from app.modules.bom.router import router as bom_router
from app.modules.stock_take.router import router as stock_take_router
from app.modules.floor_requisition.router import router as floor_requisition_router
from app.modules.outward.router import router as outward_router
from app.modules.projections.router import router as projections_router
from app.modules.so.services.item_matcher import load_master_items
from app.modules.production.services import projection_orders
from app.modules.production.services.master_ingest import run_master_ingest

from app.webhooks.event_bus import event_bus, Event
from app.webhooks.dispatcher import dispatcher_loop
from app.webhooks.broadcaster import broadcaster_loop
from app.modules.sample.services.whatsapp_service import promote_reminder_loop
from app.webhooks.router import router as webhook_router
from app.webhooks.ws_router import router as ws_router

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def _wait_for_db(pool: asyncpg.Pool, *, attempts: int = 10, delay: float = 3.0) -> None:
    """Tolerate a transient DNS/network blip at startup. The pool is lazy
    (min_size=0), so the first real connect happens here — retry a lightweight
    `SELECT 1` a few times before giving up, instead of crashing the whole boot
    on a single failed DNS lookup (gaierror) or refused connection."""
    for i in range(1, attempts + 1):
        try:
            async with pool.acquire() as conn:
                await conn.execute("SELECT 1")
            return
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as e:
            if i == attempts:
                raise
            logger.warning("DB unreachable at startup (attempt %d/%d): %s; retrying in %.0fs",
                           i, attempts, e, delay)
            await asyncio.sleep(delay)


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    # pydantic-settings hydrates every field from the environment / .env at
    # runtime, so no constructor args are needed — but pyright models the
    # required fields (e.g. DATABASE_URL) as missing call arguments. Suppress
    # that single false-positive; the value is fully populated at runtime.
    settings = Settings()  # pyright: ignore[reportCallIssue]
    fastapi_app.state.settings = settings

    # otp_service / whatsapp_service read the WhatsApp creds via os.environ at call
    # time (so an ops flip takes effect without code changes), but pydantic-settings
    # loads .env into the Settings OBJECT only — NOT into os.environ. Hydrate the creds
    # here so .env-based deploys actually enable sending. A value already present in
    # os.environ (real shell export / `uvicorn --env-file`) always wins.
    for _k in ("WHATSAPP_ENABLED", "WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID",
               "WHATSAPP_GRAPH_BASE", "WHATSAPP_APP_SECRET", "VISITOR_APPROVAL_FORWARD_URL",
               "MAINTENANCE_FORWARD_URL", "MAINTENANCE_FORWARD_SECRET"):
        _v = getattr(settings, _k, None)
        if _v is not None and str(_v) != "" and not os.environ.get(_k, "").strip():
            os.environ[_k] = str(_v)

    # This shared-WABA forward is silently env-gated: unset, every Visitor Management
    # approve/reject tap falls through to the NPD review flow and the approver is told
    # "this number isn't recognised as an NPD reviewer". Say so at boot — it went
    # unnoticed for weeks otherwise.
    _fwd = os.environ.get("VISITOR_APPROVAL_FORWARD_URL", "").strip()
    logger.info("Visitor-approval forwarding %s", f"ENABLED -> {_fwd}" if _fwd else
                "DISABLED (VISITOR_APPROVAL_FORWARD_URL unset; visitor taps will hit the NPD flow)")
    _mnt = os.environ.get("MAINTENANCE_FORWARD_URL", "").strip()
    logger.info("Maintenance forwarding %s [X-Forward-Secret %s]",
                f"ENABLED -> {_mnt}" if _mnt else "DISABLED (MAINTENANCE_FORWARD_URL unset)",
                "set" if os.environ.get("MAINTENANCE_FORWARD_SECRET", "").strip() else "UNSET")
    # Same silent-gate problem, higher stakes: with no app secret the inbound signature
    # check passes everything, so a spoofed body is accepted AND relayed to both tenants.
    logger.warning("WhatsApp inbound signature check %s", "ENFORCED"
                   if os.environ.get("WHATSAPP_APP_SECRET", "").strip() else
                   "OPEN (WHATSAPP_APP_SECRET unset — any caller can post to the webhook)")

    pool = await create_pool(settings)
    fastapi_app.state.db_pool = pool
    # Transfer request notices are sent after the action commits, as a background task
    # that reads and records on this pool (services/request_notify.py).
    transfer_request_notify.bind_pool(pool)

    await _wait_for_db(pool)
    # Before anything reads the schema. Never raises: a failure is logged and the
    # server starts anyway (see the module docstring).
    fastapi_app.state.startup_migrations = (await run_startup_migrations(
        pool, enabled=settings.RUN_STARTUP_MIGRATIONS)).as_dict()
    # Without migration 167 production runs on its pre-167 SQL and only
    # projection orders are off (projection_orders.probe_schema).
    try:
        async with pool.acquire() as conn:
            await projection_orders.probe_schema(conn)
    except Exception:
        logger.exception("Could not check for migration 167")
    master_items = await load_master_items(pool)
    fastapi_app.state.master_items = master_items
    # Uploads refresh this list via item_matcher.current_master_items (TTL).
    fastapi_app.state.master_items_loaded_at = time.monotonic()

    data_dir = Path(__file__).parent / "data"
    if not data_dir.exists():
        data_dir = Path(__file__).parent.parent / "data"
    await run_master_ingest(pool, data_dir, master_items)

    # Start webhook dispatcher and WebSocket broadcaster as background tasks
    bg_tasks = []
    bg_tasks.append(asyncio.create_task(dispatcher_loop(pool)))
    bg_tasks.append(asyncio.create_task(broadcaster_loop()))
    # Resend unanswered promote-approval WhatsApp gates past the timeout. Like the
    # loops above, this only ticks under a persistent server (uvicorn/ECS), not Lambda.
    bg_tasks.append(asyncio.create_task(promote_reminder_loop(pool)))

    # Warn on sample requisitions due for dispatch tomorrow, and chase the ones past
    # their date. Same persistent-server caveat as the loops above.
    from app.modules.sample.services.dispatch_reminder_service import dispatch_reminder_loop
    bg_tasks.append(asyncio.create_task(dispatch_reminder_loop(pool)))
    fastapi_app.state._webhook_tasks = bg_tasks

    yield

    # Cancel background tasks
    for t in bg_tasks:
        t.cancel()
    await asyncio.gather(*bg_tasks, return_exceptions=True)

    await close_pool(pool)
    logger.info("Shutdown complete")


app = FastAPI(title="Candor Foods — Consumption Backend", version="0.4.0", lifespan=lifespan)

# Middleware order matters: Starlette runs the LAST-added middleware OUTERMOST.
# We want RequestContext to wrap CORS so that:
#   • CORS preflight (OPTIONS) responses also carry X-Request-ID
#   • the structured error envelope wraps any failure CORS can produce
# Therefore: add CORS FIRST, then request_context.install LAST.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    # The download headers too: a cross-origin fetch reads an unlisted header as
    # null, so an export's row count and file name silently fell back to defaults.
    expose_headers=["X-Request-ID", "X-Total-Rows", "X-Draft-Rows", "Content-Disposition"],
)
request_context.install(app)

app.include_router(auth_router)
app.include_router(so_router)
app.include_router(purchase_router)
app.include_router(po_router)
app.include_router(receipt_router)
app.include_router(ncr_router)
app.include_router(production_router)
app.include_router(production_amendments_router)
app.include_router(production_carton_labels_router)
app.include_router(production_projection_orders_router)
app.include_router(production_audit_router)
app.include_router(production_accounting_crud_router)
app.include_router(amendment_router)
app.include_router(vendor_router)
app.include_router(sample_router)
app.include_router(transfer_router)
app.include_router(transfer_request_email_router)
app.include_router(cold_storage_router)
app.include_router(lookups_router)
app.include_router(qc_router)
app.include_router(packing_router)
app.include_router(customer_returns_router)
app.include_router(bom_router)
app.include_router(stock_take_router)
app.include_router(floor_requisition_router)
app.include_router(outward_router)
app.include_router(projections_router)
app.include_router(webhook_router)
app.include_router(ws_router)


# ── Static web frontend ──
# Serves the browser port of the Vendor Onboarding module (ported from the
# Electron renderer). Mounted AFTER the API routers so it never shadows an
# /api/* route. `html=True` serves app/web/index.html at /app/ and resolves
# directory paths to their index.html. Reachable at /app/vendor-new.html.
_web_dir = Path(__file__).parent / "web"
if _web_dir.exists():
    app.mount("/app", StaticFiles(directory=str(_web_dir), html=True), name="web")


@app.get("/health")
async def health():
    return {"status": "ok"}


# ── Internal events endpoint (for MCP servers) ──

class InternalEventBody(BaseModel):
    event_type: str
    entity: str
    payload: dict
    actor: str = "mcp"
    target_roles: list[str] = []


@app.post("/internal/events")
async def receive_internal_event(body: InternalEventBody, request: Request):
    """MCP servers on remote Render instances POST here to inject events."""
    settings = request.app.state.settings
    token = settings.INTERNAL_WEBHOOK_TOKEN
    if not token:
        raise HTTPException(503, "Internal events not configured")

    auth = request.headers.get("Authorization", "")
    if not _hmac.compare_digest(auth, f"Bearer {token}"):
        raise HTTPException(401, "Invalid internal token")

    await event_bus.publish(Event(
        event_type=body.event_type,
        entity=body.entity,
        payload=body.payload,
        actor=body.actor,
        target_roles=body.target_roles,
    ))
    return {"accepted": True}


# ── Swagger UI grouping ──
# Retag every operation as "<Module> - <Feature>" and set the group order. Deliberately
# the LAST thing in this file: it walks app.routes, so it must see every include_router
# AND the @app.get/@app.post routes declared above (/health, /internal/events). It must
# also run before the schema is first generated — FastAPI caches it on app.openapi_schema.
app.openapi_tags = apply_module_feature_tags(app)


# AWS Lambda entry point
handler = Mangum(app, lifespan="on")
