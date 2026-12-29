"""The cold storage report upload on the Stock Take page, step by step.

    preview  the file is read, mapped and loaded in a transaction that is rolled
             back, so the uploader sees exactly what would be written (per store,
             against the last load) before anything is. The file is kept under a
             one-day token.
    apply    the same load, committed; then Stock Take is read back per store;
             THEN the stock summary mail goes out. A mail that fails does not undo
             the stock: it is reported, and can be sent again.
    resend   the mail again, for a day already loaded through the upload.
    history  the cold storage loads in Stock Take, newest first, with who
             uploaded each and whether its mail went.

Uploaded files are kept in UPLOAD_DIR (backend/uploads/cold_reports, git-ignored):
the mail's cold storage images come from the report itself (rates and values are
not in Stock Take), so a resend needs the file. Each kept file has a .json beside
it recording the upload and its mail.

Who may do any of this: stock_take / upload, inventory_manager and admin
(migration 164). The router enforces it.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import secrets
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.modules.stock_take.services import cold_report_load as L
from app.modules.stock_take.services import stock_summary_mail as M
from app.modules.stock_take.services.latest_stock_service import fetch_stock_by_place

log = logging.getLogger(__name__)

UPLOAD_DIR = Path(__file__).resolve().parents[4] / "uploads" / "cold_reports"
MAX_BYTES = 15 * 1024 * 1024
PENDING_TTL_S = 24 * 3600
_TOKEN = re.compile(r"^[0-9a-f]{32}$")
_ENTRY = re.compile(r"^COLD\d{4}$")


def _now() -> datetime:
    return datetime.now(M.IST)


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(_jsonable(data), indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _pending_dir() -> Path:
    d = UPLOAD_DIR / "pending"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sweep_pending() -> None:
    """Forget previews nobody applied within a day."""
    cutoff = time.time() - PENDING_TTL_S
    for p in _pending_dir().iterdir():
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def _stored(entry_id: str) -> tuple[Path, Path] | None:
    """The kept report and its record for a load, newest first if there are two."""
    hits = sorted(UPLOAD_DIR.glob(f"*_{entry_id}.xlsx"), reverse=True) if UPLOAD_DIR.exists() else []
    return (hits[0], hits[0].with_suffix(".json")) if hits else None


def _places(summary: dict, previous: dict | None, postings: list[dict]) -> list[dict]:
    """Per store: what the report loads, what the last load had, postings since."""
    prev = {L.place_key(p["warehouse"], p["floor_name"]): p for p in (previous or {}).get("places", [])}
    post = {(p["wh"], p["fl"]): p for p in postings}
    out = []
    for (w, f), (n, kg) in sorted(summary["places"].items()):
        k = L.place_key(w, f)
        p, t = prev.get(k), post.get(k)
        out.append({"warehouse": w, "floor": f, "lines": n, "kg": float(kg),
                    "previous_lines": p["lines"] if p else None,
                    "previous_kg": float(p["kg"]) if p else None,
                    "postings_since": t["postings"] if t else 0,
                    "postings_net_kg": float(t["net_kg"]) if t else 0.0})
    return out


def _summary_out(summary: dict) -> dict:
    return {
        "entry_id": summary["entry_id"], "day": summary["day"], "as_on": summary["as_on"],
        "sheet": summary["sheet"], "source": summary["source"],
        "report_kg": round(summary["all_kg"], 2), "lines": summary["lines"], "kg": float(summary["kg"]),
        "a185_cold": {"lines": summary["skipped"], "kg": round(summary["skipped_kg"], 2)},
        "zero_kg_lines": summary["zero"], "off_grade": summary["off_grade"],
        "not_loaded_stores": summary["unknown_places"],
    }


async def preview(pool, data: bytes, filename: str, *, uploaded_by: str, user_id: int | None) -> dict:
    if not data:
        raise L.ColdReportError("empty_file", "The file is empty.")
    if len(data) > MAX_BYTES:
        raise L.ColdReportError("file_too_large", f"The file is over {MAX_BYTES // (1024 * 1024)} MB.", status=413)
    name = Path(filename or "report.xlsx").name[:200]
    report = L.read_report(io.BytesIO(data), name=name)
    async with pool.acquire() as conn:
        sku, earlier = await L.read_catalogue(conn)
        sql, summary = L.build(report, sku, earlier, entered_by=uploaded_by)
        checks = await L.run(conn, sql, dry_run=True)
        previous = await L.previous_load(conn, report.day)
        postings = await L.postings_since(conn, report.day)
        people = await M.recipients(conn)

    _sweep_pending()
    token = secrets.token_hex(16)
    pending = _pending_dir()
    (pending / f"{token}.xlsx").write_bytes(data)
    _write_json(pending / f"{token}.json", {
        "source": name, "uploaded_by": uploaded_by, "user_id": user_id,
        "previewed_at": _now(), "entry_id": summary["entry_id"], "day": summary["day"]})
    return _jsonable({
        "token": token,
        **_summary_out(summary),
        "places": _places(summary, previous, postings),
        "previous_load": {"entry_id": previous["entry_id"], "day": previous["day"]} if previous else None,
        "zeroed": checks["zeroed"],
        "unknown_articles": [r["item_name"] for r in checks["unknown_articles"]],
        "mail_to": M.everyone(people),
    })


async def apply(pool, settings, token: str, *, uploaded_by: str, user_id: int | None) -> dict:
    if not _TOKEN.match(token or ""):
        raise L.ColdReportError("bad_token", "That upload is not recognised. Upload the file again.", status=404)
    src = UPLOAD_DIR / "pending" / f"{token}.xlsx"
    meta_path = src.with_suffix(".json")
    if not src.exists():
        raise L.ColdReportError("upload_expired", "That upload has expired or was already applied. "
                                "Upload the file again.", status=404)
    meta = _read_json(meta_path)
    report = L.read_report(src, name=meta.get("source") or src.name)

    async with pool.acquire() as conn:
        sku, earlier = await L.read_catalogue(conn)
        sql, summary = L.build(report, sku, earlier, entered_by=uploaded_by)
        checks = await L.run(conn, sql, dry_run=False)
    loaded_at = _now()
    log.info("cold storage report %s loaded by %s: %d lines, %s kg, %d zeroed",
             summary["entry_id"], uploaded_by, summary["lines"], summary["kg"], len(checks["zeroed"]))

    # Keep the file: a resend of the mail needs it. The stock is in whatever happens here.
    dest = UPLOAD_DIR / f"{summary['day']:%Y-%m-%d}_{summary['entry_id']}.xlsx"
    record = {"source": report.source, "entry_id": summary["entry_id"], "day": summary["day"],
              "uploaded_by": uploaded_by, "user_id": user_id, "loaded_at": loaded_at,
              "lines": summary["lines"], "kg": summary["kg"], "zeroed": len(checks["zeroed"]),
              "not_loaded_stores": summary["unknown_places"], "mails": []}
    try:
        os.replace(src, dest)
        _write_json(dest.with_suffix(".json"), record)
        meta_path.unlink(missing_ok=True)
    except OSError:
        log.exception("cold storage report %s: loaded, but the file could not be kept", summary["entry_id"])
        dest = None

    # Stock Take read back, per store: what the screen will show now.
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            stock, _ = await fetch_stock_by_place(conn)
            postings = await L.postings_since(conn, report.day)
    now_by_place = L.stock_by_place(stock)
    places = _places(summary, None, postings)
    for p in places:
        p["stock_take_kg"] = round(now_by_place.get((p["warehouse"], p["floor"]), 0.0), 2)

    mail = await M.send_summary(pool, report, settings, uploaded_by=uploaded_by)
    if dest is not None:
        record["mails"].append({"at": _now(), "by": uploaded_by, **_mail_log(mail)})
        try:
            _write_json(dest.with_suffix(".json"), record)
        except OSError:
            log.exception("cold storage report %s: could not record the mail", summary["entry_id"])

    return _jsonable({
        **_summary_out(summary), "loaded_at": loaded_at, "uploaded_by": uploaded_by,
        "places": places, "zeroed": checks["zeroed"],
        "unknown_articles": [r["item_name"] for r in checks["unknown_articles"]],
        "file_kept": dest is not None, "mail": mail,
    })


def _mail_log(mail: dict) -> dict:
    return {k: mail.get(k) for k in ("status", "error", "subject", "sent_at")} | {"to": len(mail.get("to") or [])}


async def resend(pool, settings, entry_id: str, *, by: str) -> dict:
    entry_id = (entry_id or "").upper()
    if not _ENTRY.match(entry_id):
        raise L.ColdReportError("bad_entry", f"{entry_id!r} is not a cold storage load.", status=404)
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT COUNT(*) FROM new_stock_entries WHERE entry_id = $1", entry_id)
    if not n:
        raise L.ColdReportError("not_loaded", f"{entry_id} is not in Stock Take.", status=404)
    kept = _stored(entry_id)
    if kept is None:
        raise L.ColdReportError(
            "file_not_kept", f"The report behind {entry_id} was not uploaded here (it was loaded by "
            "script), so its cold storage images cannot be drawn again. Use the latest upload.", status=404)
    xlsx, rec_path = kept
    record = _read_json(rec_path)
    report = L.read_report(xlsx, name=record.get("source") or xlsx.name)
    mail = await M.send_summary(pool, report, settings, uploaded_by=record.get("uploaded_by"))
    record.setdefault("mails", []).append({"at": _now(), "by": by, "resend": True, **_mail_log(mail)})
    try:
        _write_json(rec_path, record)
    except OSError:
        log.exception("cold storage report %s: could not record the resend", entry_id)
    return _jsonable({"entry_id": entry_id, "mail": mail})


async def history(pool, limit: int = 30) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT entry_id,
                      (MIN(created_at) AT TIME ZONE 'Asia/Kolkata')::date AS day,
                      MIN(entered_by) AS entered_by,
                      COUNT(*) FILTER (WHERE total_weight <> 0) AS lines,
                      COUNT(*) FILTER (WHERE total_weight = 0)  AS zeroed,
                      SUM(total_weight) AS kg
                 FROM new_stock_entries
                WHERE entry_id LIKE 'COLD%'
                GROUP BY entry_id
                ORDER BY 2 DESC
                LIMIT $1""", limit)
    out = []
    for r in rows:
        kept = _stored(r["entry_id"])
        rec = _read_json(kept[1]) if kept else {}
        mails = rec.get("mails") or []
        out.append({**dict(r), "uploaded": kept is not None, "source": rec.get("source"),
                    "uploaded_by": rec.get("uploaded_by"), "loaded_at": rec.get("loaded_at"),
                    "last_mail": mails[-1] if mails else None})
    return _jsonable(out)
