"""Aggregate response schemas for SO endpoints."""

from pydantic import BaseModel

from app.modules.so.schemas.header import SODetail


class UploadSummary(BaseModel):
    total_sos: int
    skipped_duplicates: int = 0
    # Existing SOs that were reconciled in-place rather than skipped: a
    # re-upload now refreshes header metadata, adds any new articles, and
    # bumps qty for lines whose incoming total is larger than what's on
    # file. The DB stores qty as ordered-total (not net-of-consumption),
    # so a *positive* delta means a real extension of the order; a
    # *non-positive* delta with production already in flight is flagged as
    # a warning rather than silently reducing the line.
    reconciled_sos: int = 0
    added_lines: int = 0          # new SKU rows attached to an existing SO
    qty_bumped_lines: int = 0     # existing rows whose qty was increased
    qty_warning_lines: int = 0    # incoming qty < existing — left unchanged
    total_lines: int
    matched_lines: int
    unmatched_lines: int
    gst_ok: int
    gst_mismatch: int
    gst_warning: int
    so_ok: int = 0
    so_mismatch: int = 0
    so_warning: int = 0
    # Saved invoices that this upload's SOs picked up (link_saved_invoices).
    invoices_linked: int = 0
    # Fulfillment-availability counters — back the "Pending SO" / "Fulfilled SO"
    # listing chips. so_pending = SOs with at least one so_fulfillment_v2 line
    # whose pending_qty_kg > 0; so_fulfilled = SOs that have fulfillment rows
    # but none still pending. Un-synced SOs (no fulfillment rows) count toward
    # neither. Defaulted so the upload endpoint (same model) stays valid.
    so_pending: int = 0
    so_fulfilled: int = 0


class SOUploadResponse(BaseModel):
    summary: UploadSummary
    sales_orders: list[SODetail]


class FilterOptions(BaseModel):
    # SO header level
    companies: list[str]
    voucher_types: list[str]
    customer_names: list[str]
    common_customer_names: list[str]
    # Distinct SO numbers — backs the "All SOs" multi-select on the listing
    # toolbar (planning parity). Defaulted for safety, always populated by /view.
    so_numbers: list[str] = []
    # SO line level
    item_categories: list[str]
    sub_categories: list[str]
    uoms: list[str]
    grp_codes: list[str]
    rate_types: list[str]
    item_types: list[str]
    sales_groups: list[str]
    match_sources: list[str]
    statuses: list[str]
    # Distinct SO-line article names (sku_name) — backs the "All Articles"
    # multi-select on the listing toolbar. Defaulted so any other caller that
    # builds FilterOptions without it stays valid.
    articles: list[str] = []


class SOViewResponse(BaseModel):
    page: int
    page_size: int
    total: int
    total_pages: int
    summary: UploadSummary
    filter_options: FilterOptions
    sales_orders: list[SODetail]


class SOExportResponse(BaseModel):
    total: int
    sales_orders: list[SODetail]
