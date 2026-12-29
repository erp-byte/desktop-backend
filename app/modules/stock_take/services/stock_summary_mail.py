"""The stock summary mail: images of cold storage and warehouse stock, to every
inventory_manager and admin plus EXTRA_RECIPIENTS.

Sent by the cold storage report upload once the report is in Stock Take, and by
scripts/send_stock_summary.py (now a wrapper round this module).

COLD STORAGE: one image per category (Dates, Other than Dates), every store in
the report except A-185 Cold (an A185 floor, shown in the A185 warehouse image),
in the layout of the cold storage team's summary sheet. Built from the report
itself, because only the report carries the group / sub group and the purchase
rates behind Avg Rate and Value.

WAREHOUSES: one image per warehouse, from Stock Take's current stock (the same
figures as the Stock Take page), by floor > category. Kg only: Stock Take holds
no rates, so there is no value to show.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import smtplib
import ssl
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import make_msgid
from html import escape
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from app.core.mail_identity import Module, SubjectPolicy, stamp
from app.modules.production.services.wa_notify import role_holders
from app.modules.stock_take import floors as F
from app.modules.stock_take.services.cold_report_load import (
    SKIP_UNITS, ColdReportError, Report, resolve_place)
from app.modules.stock_take.services.latest_stock_service import fetch_stock_by_place

log = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
ROLES = ("inventory_manager", "admin")
#: Always sent the summary as well, whatever their ERP roles (added 2026-10-26).
EXTRA_RECIPIENTS = (
    "rakesh@candorfoods.in",
    "prashant.pal@candorfoods.in",
    "rmpatil@candorfoods.in",
    "satyendra@candorfoods.in",
)
#: The report's stores in the order its own summary sheet lists them.
COLD_ORDER = ["Rishi", "Savla", "Savla Bond", "Eskimo"]
#: In the report but not part of the cold storage summary: A-185 Cold is a floor
#: of A185, counted on the floor app, and already in the A185 warehouse image.
COLD_SKIP = {"A-185 Cold"}
CATEGORIES = [("Dates", "Dates"), ("Other than dates", "Other than Dates")]


def _category(group: str) -> str:
    """Dates for a dates group (Premium Dates, Date Paste, OFF-GRADE DATES, ...), else Other than
    dates. Not the report's own Dates/OTD column: it is hand-filled, and the 12 and 16 Nov reports
    tagged two California Pista lots (20,950 kg) and a Pecan line as Dates."""
    return "Dates" if "date" in group.lower() else "Other than dates"


# ── numbers ──────────────────────────────────────────────────────────────────

def inr(v: float, dec: int = 0) -> str:
    """Indian grouping, as the summary sheet shows it: 30536890 -> 3,05,36,890; 0 -> '-'."""
    if round(v, dec) == 0:
        return "-"
    whole, _, frac = f"{abs(v):.{dec}f}".partition(".")
    if len(whole) > 3:
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", whole[:-3])
        whole = f"{head},{whole[-3:]}"
    return ("-" if v < 0 else "") + whole + (f".{frac}" if frac else "")


# ── drawing ──────────────────────────────────────────────────────────────────

SCALE = 2                       # rendered at 2x so the text stays sharp on a phone
ROW_H = 24
PAD = 6
WIDTHS = [190, 215, 260, 140, 130, 175]
COLD_ALIGN = ["l", "l", "l", "r", "c", "r"]       # rates centred, as the sheet has them
WAREHOUSE_ALIGN = ["l", "l", "c", "r", "r", "r"]
PEACH, GREEN, BLUE = (248, 203, 173), (226, 239, 218), (217, 225, 242)
WHITE, INK, GRID = (255, 255, 255), (0, 0, 0), (110, 110, 110)
#: Calibri on a Windows desk; on the Linux server the first of these that is
#: installed (dnf install dejavu-sans-fonts / liberation-sans-fonts), else
#: Pillow's own font, which reads fine but has no bold.
FONT_FILES = {
    False: ["C:/Windows/Fonts/calibri.ttf", "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/liberation-sans/LiberationSans-Regular.ttf",
            "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
            "/usr/share/fonts/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"],
    True: ["C:/Windows/Fonts/calibrib.ttf", "C:/Windows/Fonts/arialbd.ttf",
           "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf",
           "/usr/share/fonts/liberation/LiberationSans-Bold.ttf",
           "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
           "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
           "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
           "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
}
_fonts: dict[tuple[bool, int], Any] = {}


def _font(bold: bool, size: int = 15):
    key = (bold, size)
    if key not in _fonts:
        for path in FONT_FILES[bold]:
            if Path(path).exists():
                _fonts[key] = ImageFont.truetype(path, size * SCALE)
                break
        else:
            _fonts[key] = ImageFont.load_default(size=size * SCALE)
    return _fonts[key]


def _fit(draw, text: str, font, width: int) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text + "…"


def render(rows: list[tuple[str, list[str]]], align: list[str]) -> bytes:
    """One table as PNG bytes. rows: (kind, six cells); kind is title | summary | head | data | total."""
    W = sum(WIDTHS) * SCALE
    img = Image.new("RGB", (W + SCALE, len(rows) * ROW_H * SCALE + SCALE), WHITE)
    d = ImageDraw.Draw(img)
    xs = [sum(WIDTHS[:i]) * SCALE for i in range(len(WIDTHS) + 1)]
    for r, (kind, cells) in enumerate(rows):
        y0, y1 = r * ROW_H * SCALE, (r + 1) * ROW_H * SCALE
        for c, text in enumerate(cells):
            fill = {"summary": GREEN, "head": BLUE, "total": BLUE}.get(kind, WHITE)
            if kind == "title" and 2 <= c <= 4:
                fill = PEACH
            d.rectangle([xs[c], y0, xs[c + 1], y1], fill=fill)
            bold = kind != "data" or c < 2
            font = _font(bold, 18 if kind == "title" and c == 2 else 15)
            text = _fit(d, str(text or ""), font, xs[c + 1] - xs[c] - 2 * PAD * SCALE)
            side = "c" if kind in ("title", "head") or (kind == "summary" and c < 3) else align[c]
            tw = d.textlength(text, font=font)
            x = {"l": xs[c] + PAD * SCALE, "r": xs[c + 1] - PAD * SCALE - tw,
                 "c": (xs[c] + xs[c + 1] - tw) / 2}[side]
            d.text((x, (y0 + y1) / 2), text, font=font, fill=INK, anchor="lm")
        d.line([0, y1, W, y1], fill=GRID, width=1)
    d.line([0, 0, W, 0], fill=GRID, width=1)
    for x in xs:
        d.line([x, 0, x, len(rows) * ROW_H * SCALE], fill=GRID, width=1)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ── cold storage, from the report ────────────────────────────────────────────

COLD_COLUMNS = ("Unit", "Total Inventory Kgs", "Value", "Group Name*", "Sub Group Name*", "Storage Location",
                "Dates/OTD")


def cold_tables(report: Report) -> tuple[str, list[tuple], list[str]]:
    """(the report day as the sheet writes it, the two tables, the stores in them)."""
    missing = [n for n in COLD_COLUMNS if n not in report.columns]
    if missing:
        raise ColdReportError("missing_columns",
                              f"Sheet '{report.sheet}' is missing these columns: {', '.join(missing)}.",
                              {"sheet": report.sheet, "missing": missing})
    col = {name: report.columns.index(name) for name in COLD_COLUMNS}
    day = report.day.strftime("%d-%b-%y")

    def num(v) -> float:
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    agg = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))))
    for r in report.rows[report.header + 1:]:
        if not r or len(r) <= max(col.values()):
            continue
        unit = str(r[col["Unit"]] or "").strip()
        loc = str(r[col["Storage Location"]] or "").strip()
        if not loc:
            # A blank location is the Unit's only store, as the load reads it
            # (11 Dec 2026: Eskimo's lines came with none, and used to drop out here).
            place = resolve_place(unit, "")
            loc = place[1] if place else (unit or "(no location)")
        else:
            # The store as Stock Take spells it: the 28 Dec 2026 sheet wrote
            # "SHEETAl COLD" for Sheetal Cold. A store not in PLACES keeps the
            # sheet's own spelling.
            place = resolve_place(unit, loc)
            loc = place[1] if place else loc
        if unit in SKIP_UNITS or loc in COLD_SKIP or not (unit or r[col["Total Inventory Kgs"]]):
            continue
        group = str(r[col["Group Name*"]]).strip()
        sub, kg = str(r[col["Sub Group Name*"]]).strip(), num(r[col["Total Inventory Kgs"]])
        cell = agg[_category(group)][loc][group][sub]
        cell[0] += kg
        cell[1] += num(r[col["Value"]])

    tables, stores = [], []
    for key, title in CATEGORIES:
        locs = agg.get(key, {})
        body, kg_all, val_all = [], 0.0, 0.0
        for loc in [*[l for l in COLD_ORDER if l in locs], *sorted(set(locs) - set(COLD_ORDER))]:
            first, kg_loc, val_loc = True, 0.0, 0.0
            for group in sorted(locs[loc], key=str.lower):
                first_g = True
                for sub in sorted(locs[loc][group], key=str.lower):
                    kg, val = locs[loc][group][sub]
                    if round(kg) == 0:
                        continue
                    body.append(("data", [loc if first else "", group if first_g else "", sub,
                                          inr(kg), inr(val / kg), inr(val)]))
                    first = first_g = False
                    kg_loc += kg
                    val_loc += val
            if kg_loc:
                body.append(("total", [f"{loc} Total", "", "", inr(kg_loc), inr(val_loc / kg_loc), inr(val_loc)]))
                kg_all += kg_loc
                val_all += val_loc
                if loc not in stores:
                    stores.append(loc)
        tables.append((f"cold_{title.lower().replace(' ', '_')}", COLD_ALIGN, [
            ("title", ["All Cold Warehouses", "Category --- >", title, "In Kgs", "Value/KG", ""]),
            ("summary", [day, "CDPL+CFPL", "Summary", inr(kg_all),
                         inr(val_all / kg_all, 2) if kg_all else "-", inr(val_all)]),
            ("head", ["Storage Location", "Group Name*", "Sub Group Name*", "Total in Kgs",
                      "Avg Rate/Kg", "Approximate Value"]),
            *body,
        ], (kg_all, val_all)))
    tail = ["PM Cold", "Sheetal Cold"]
    order = [s for s in [*COLD_ORDER, *tail] if s in stores] + sorted(set(stores) - {*COLD_ORDER, *tail})
    return day, tables, order


# ── warehouses, from Stock Take ──────────────────────────────────────────────

def _group_label(category: str | None) -> str:
    """'MISCELLANEOUS - RM' / 'seeds' -> 'Miscellaneous - RM' / 'Seeds'. The
    catalogue spells one category in both cases, so the key is upper-cased and
    the label is built from it; two-letter words (RM, PM, FG) stay capitals."""
    words = (category or "Uncategorised").strip().upper().split(" ")
    return " ".join(w if len(w) <= 2 else w.capitalize() for w in words)


def warehouse_tables(stock: list[dict], day: str) -> list[tuple[str, list, list, tuple]]:
    """One table per warehouse: floor > category, Fresh / Off Grade / Total kg.

    By category, not sub category: floor x sub category runs to ~250 rows for
    W202, too tall to read as one image on a phone."""
    agg = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0.0, 0.0, set()])))
    labels: dict[tuple[str, str], str] = {}
    for r in stock:
        if r["warehouse"] in F.COLD_WAREHOUSES:
            continue
        fl = r["floor_key"] or ""
        labels.setdefault((r["warehouse"], fl), F.floor_display(r["warehouse"], r["floor"]) or "(no floor)")
        cell = agg[r["warehouse"]][fl][_group_label(r["item_category"])]
        cell[0 if r["stock_type"] == "Fresh Stock" else 1] += r["total_weight"]
        if round(r["total_weight"]):
            cell[2].add(r["item_key"])

    tables = []
    for wh in sorted(agg):
        declared = [f.upper() for f in F.FLOORS_BY_WAREHOUSE.get(wh, [])]
        floors = sorted(agg[wh], key=lambda k: (declared.index(k) if k in declared else len(declared), k))
        body, tot, items_all = [], [0.0, 0.0], set()
        for fl in floors:
            first, fl_tot, items_fl = True, [0.0, 0.0], set()
            for group in sorted(agg[wh][fl]):
                fresh, off, items = agg[wh][fl][group]
                if round(fresh) == 0 and round(off) == 0:
                    continue
                body.append(("data", [labels[(wh, fl)] if first else "", group, str(len(items)),
                                      inr(fresh), inr(off), inr(fresh + off)]))
                first = False
                fl_tot[0] += fresh
                fl_tot[1] += off
                items_fl |= items
            if not first:
                body.append(("total", [f"{labels[(wh, fl)]} Total", "", str(len(items_fl)),
                                       inr(fl_tot[0]), inr(fl_tot[1]), inr(sum(fl_tot))]))
                tot[0] += fl_tot[0]
                tot[1] += fl_tot[1]
                items_all |= items_fl
        if not body:
            continue
        tables.append((f"warehouse_{re.sub(r'[^a-z0-9]+', '_', wh.lower())}", WAREHOUSE_ALIGN, [
            ("title", [f"Warehouse {F.warehouse_label(wh)}", "Source --- >", "Stock Take", "In Kgs", "In Kgs", "In Kgs"]),
            ("summary", [day, "All floors", f"{len(items_all)} articles", inr(tot[0]), inr(tot[1]), inr(sum(tot))]),
            ("head", ["Storage Location", "Group Name*", "Articles", "Fresh Stock", "Off Grade", "Total in Kgs"]),
            *body,
        ], (sum(tot), None)))
    return tables


# ── who, and the mail ────────────────────────────────────────────────────────

async def recipients(conn) -> list[dict]:
    people: dict[int, dict] = {}
    for role in ROLES:
        for h in await role_holders(conn, [role]):
            people.setdefault(h["user_id"], {**h, "roles": []})["roles"].append(role)
    return list(people.values())


def everyone(people: list[dict]) -> list[str]:
    """Role holders first, then the standing extras; one copy per address."""
    return list({e.lower(): e for e in [*(p["email"] for p in people if p["email"]), *EXTRA_RECIPIENTS]}.values())


def build_message(sender: str, to: list[str], subject: str, plain: str, html: str,
                  images: list[tuple[str, bytes]]) -> EmailMessage:
    """Plain + HTML, each image inline in the HTML (cid) in the order given.

    `subject` is "<what> - <detail>"; stamp() composes the final line from
    those two parts (an EVENT subject ignores the Subject header it is given)."""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain="candorfoods.in")
    msg.set_content(plain)
    cids = {name: make_msgid(domain="candorfoods.in")[1:-1] for name, _ in images}
    for name, cid in cids.items():
        html = html.replace(f"__CID_{name}__", cid)
    msg.add_alternative(html, subtype="html")
    html_part = msg.get_payload()[1]
    for name, png in images:
        html_part.add_related(png, "image", "png", cid=f"<{cids[name]}>", filename=f"{name}.png")
    what, _, detail = subject.partition(" - ")
    stamp(msg, module=Module.REPORTS, policy=SubjectPolicy.EVENT, entity_type="StockSummary",
          entity_id=what, event_label=detail or None, sender=sender)
    return msg


def send(settings, to: list[str], subject: str, plain: str, html: str,
         images: list[tuple[str, bytes]]) -> None:
    sender = settings.SMTP_EMAIL.strip()
    msg = build_message(sender, to, subject, plain, html, images)
    with smtplib.SMTP(settings.SMTP_HOST.strip(), settings.SMTP_PORT, timeout=60) as srv:
        srv.starttls(context=ssl.create_default_context())
        srv.login(sender, settings.SMTP_APP_PASSWORD.strip())
        srv.send_message(msg, from_addr=sender, to_addrs=to)


@dataclass
class Summary:
    subject: str
    plain: str
    html: str
    images: list[tuple[str, bytes]]
    people: list[dict]
    to: list[str]
    tables: list[dict] = field(default_factory=list)       # name, rows, kg, value: for the screen / log


def compose(report: Report, stock: list[dict], people: list[dict], *,
            now: datetime | None = None, uploaded_by: str | None = None) -> Summary:
    """Everything the mail holds. CPU-bound (draws the images): run it off the event loop."""
    now = now or datetime.now(IST)
    cold_day, cold, stores = cold_tables(report)
    wh_day = now.strftime("%d-%b-%y")
    tables = [*cold, *warehouse_tables(stock, wh_day)]
    images = [(name, render(rows, align)) for name, align, rows, _ in tables]

    cold_kg = sum(t[3][0] for t in cold)
    cold_val = sum(t[3][1] for t in cold)
    subject = f"Stock summary - cold storage {cold_day}, warehouses {wh_day}"
    store_list = ", ".join(stores) or "none"
    if "A-185 Cold" in COLD_SKIP:
        store_list += "; A-185 Cold is in the A185 warehouse image"
    by = f" (uploaded by {uploaded_by})" if uploaded_by else ""
    plain = (f"Stock Take updated with the cold storage opening stock of {cold_day}{by}.\n"
             f"Cold storage ({store_list}): {inr(cold_kg)} kg, approx. Rs {inr(cold_val)}.\n"
             f"Warehouses: current Stock Take figures as on {now:%d-%b-%y %H:%M} IST, kg only.\n"
             f"Images attached: {', '.join(f'{n}.png' for n, _ in images)}\n")
    blocks = "".join(
        f'<p style="margin:18px 0 6px"><b>{escape(n.replace("_", " ").title())}</b></p>'
        f'<img src="cid:__CID_{n}__" style="max-width:100%;border:1px solid #ccc">' for n, _ in images)
    html = ("<div style=\"font-family:Calibri,Arial,sans-serif;font-size:14px\">"
            f"<p>Stock Take updated with the cold storage opening stock of {escape(cold_day)}{escape(by)}.</p>"
            f"<p><b>Cold storage</b> ({escape(store_list)}): "
            f"{inr(cold_kg)} kg, approx. Rs {inr(cold_val)}.<br>"
            f"<b>Warehouses</b>: current Stock Take figures as on {now:%d-%b-%y %H:%M} IST, in kg "
            "(Stock Take holds no rates, so no value).</p>" + blocks + "</div>")
    return Summary(subject=subject, plain=plain, html=html, images=images, people=people,
                   to=everyone(people),
                   tables=[{"name": n, "rows": len(rows) - 3, "kg": round(kg, 2),
                            "value": round(val, 2) if val else None}
                           for n, _, rows, (kg, val) in tables])


async def send_summary(pool, report: Report, settings, *, uploaded_by: str | None = None,
                       dry_run: bool = False) -> dict[str, Any]:
    """Read Stock Take now, draw, and send. Never raises for a mail problem: the
    stock is already in, so a failed mail is reported back, not thrown.

    status: sent | not_configured (no SMTP_HOST) | no_recipients | dry_run | failed."""
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                stock, _ = await fetch_stock_by_place(conn)
                people = await recipients(conn)
        summary = await asyncio.to_thread(compose, report, stock, people, uploaded_by=uploaded_by)
    except ColdReportError as exc:
        return {"status": "failed", "error": exc.message, "to": []}
    except Exception as exc:        # noqa: BLE001 -- reported back, and logged in full
        log.exception("stock summary mail: could not build it")
        return {"status": "failed", "error": f"Could not build the mail: {exc}", "to": []}

    out = {"subject": summary.subject, "to": summary.to, "images": summary.tables}
    if not summary.to:
        return {**out, "status": "no_recipients", "error": "Nobody with the roles has an email address."}
    if dry_run:
        return {**out, "status": "dry_run"}
    if not (settings.SMTP_HOST or "").strip():
        return {**out, "status": "not_configured", "error": "Mail is not set up on this server (SMTP_HOST)."}
    try:
        await asyncio.to_thread(send, settings, summary.to, summary.subject, summary.plain,
                                summary.html, summary.images)
    except Exception as exc:        # noqa: BLE001
        log.exception("stock summary mail: send failed")
        return {**out, "status": "failed", "error": f"The mail server refused it: {exc}"}
    log.info("stock summary mail sent to %d: %s", len(summary.to), summary.subject)
    return {**out, "status": "sent", "sent_at": datetime.now(IST).isoformat(timespec="seconds")}
