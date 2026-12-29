"""The Savla / Rishi cold storage report -> Stock Take.

Used by the "Cold storage report" upload on the Stock Take page (router:
/api/v1/stock-take/cold-report/*) and by scripts/gen_cold_storage_load.py, which
is now a thin wrapper round build(). One copy of the mapping, so an alias added
for the upload is an alias the script knows too.

THE MAPPING (unchanged since the first load, COLD0913):
  * the count day is the report's "Report Date" (its opening stock); entry_id is
    COLD<mmdd> of that day;
  * item_name = the Tally Name as its all_sku article, spelled exactly as earlier
    loads spelled it, so each day's count replaces the last one line for line;
    category / sub category / type come from all_sku; a few Tally Names with no
    article of their own are aliased (ALIASES);
  * warehouse = Unit, floor_name = Storage Location (trimmed); quantity = cartons,
    unit_uom = kg per box, total_weight = kg;
  * Off Grade/Rejection only for OFF-GRADE DATES and -Rej / Burned / Off-grade
    sub groups; everything else Fresh Stock;
  * A-185 Cold is left out (counted on the floor app as A185 / A185 Cold), and so
    are 0 kg lines: the load's step 2 zeroes any article still showing stock
    that the report no longer holds.

WHAT STOPS A LOAD, and what does not:
  * a Tally Name that matches no article, or an article the catalogue holds twice
    with different categories, STOPS it: map it in ALIASES first. Loading it
    under a guessed name would leave the real article's old count standing;
  * a blank Storage Location stops it only where the Unit has more than one
    store (D-514: Savla and Savla Bond). Rishi / Eskimo / PM Cold / Sheetal Cold /
    D-39 have one store each, so a blank one means that store;
  * a store Stock Take does not have does NOT stop it. Its lines are left out
    and listed as "not loaded" on the preview, the same as A-185 Cold, and are
    still in the mail's cold storage images (those are built from the report).
    Add the store to PLACES, and to sites.json / floors.py, to have it counted
    (SHEETAl COLD, first seen in the 28 Dec 2026 report, was added so on 29 Dec).

The load itself is the SQL build() writes, run in one transaction by run(). It
refuses to load a day twice (counts on the same day are summed, so a second load
would double the stock).
"""
from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import IO, Any, Union

import asyncpg
import openpyxl

DEFAULT_ENTERED_BY = 'Kaushal'
SKIP_UNITS = {'A-185'}
PLACES = [('D-39', 'Savla'), ('D-514', 'Savla'), ('D-514', 'Savla Bond'), ('Rishi', 'Rishi'), ('Eskimo', 'Eskimo'),
          # First in the 7 Nov 2026 report; the user confirmed it is a cold store of its own.
          ('PM Cold', 'PM Cold'),
          # First in the 28 Dec 2026 report as Unit / Storage Location "SHEETAl COLD"
          # (case does not matter here); added as a cold store on 29 Dec.
          ('Sheetal Cold', 'Sheetal Cold')]
# Tally Names with no all_sku row of their own (precedent: COLD0913 / COLD1019).
ALIASES = {
    'AL BARAKAH FARD DATES PREMIUM A 10KG': 'AL BARAKAH FARD DATES PREMIUM - 10KG',
    'BLUEBERRY - APPLE INFUSED 9.07 KG': 'DRIED BLUEBERRY APPLE INFUSED',
    'FARD DATES SEEDLESS B GRADE': 'AL BARAKAH FARD DATES SEEDLESS',
    'WET DATES SEEDLESS KHALAS(TAJIR RTV)': 'WET DATES SEEDLESS KHALAS',
    'AL BARAKAH CHOPPED DATES 10KG': 'AL BARAKAH CHOPPED DATES',
    'ANJEER FIGS': 'ANJEER (FIGS)',
    # 5 kg boxes, so not AL BARAKAH BARHI DATES 10KG; the user chose this on 2026-11-12.
    'BARHI': 'BARHI DATES',
}
OFF_GRADE = re.compile(r'rej|burn|off-?grade', re.I)
CHECK_MARK = '-- ── Check'
#: pg_advisory_xact_lock key: two uploads of the same day must not both pass the
#: "already loaded" guard before either commits.
LOAD_LOCK_KEY = 0x434F4C44          # 'COLD'
#: The columns build() reads. All within the first 26, which is all it looks at.
REQUIRED_COLUMNS = ('Inward Dt', 'Unit', 'Lot No', 'Net Qty On Cartons', 'Total Inventory Kgs',
                    'Weight KG/Box', 'Group Name*', 'Sub Group Name*', 'Tally Name', 'Company Name',
                    'Storage Location')


class ColdReportError(Exception):
    """Something the uploader can act on. `code` is stable; `message` is for people."""

    def __init__(self, code: str, message: str, details: Any = None, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.details, self.status = code, message, details, status


def norm(s):
    return ' '.join(str(s or '').replace('\xa0', ' ').upper().split())


def q(v, places):
    return Decimal(str(v)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def lit(s):
    return "'" + str(s).replace("'", "''") + "'"


def _comment(s) -> str:
    """Text safe inside a `--` comment line: a line break in a file name, sheet name
    or sub group would otherwise end the comment and leave the rest as SQL."""
    return re.sub(r'[\x00-\x1f\x7f\u2028\u2029]+', ' ', str(s))


def place_key(warehouse: str, floor: str) -> tuple[str, str]:
    """How Stock Take keys a place: upper case, warehouse without its hyphen."""
    return warehouse.replace('-', '').upper(), floor.upper()


_PLACE_BY_KEY = {place_key(w, f): (w, f) for w, f in PLACES}
_FLOORS_OF_UNIT: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
for _w, _f in PLACES:
    _FLOORS_OF_UNIT[_w.replace('-', '').upper()].append((_w, _f))


def resolve_place(unit: str, location: str) -> tuple[str, str] | None:
    """(Unit, Storage Location) as PLACES spells it, or None for a store Stock Take
    does not have. Case and the hyphen in D-39 do not matter. A blank location
    means the Unit's only store; for a Unit with two (D-514) it stays None."""
    if location:
        return _PLACE_BY_KEY.get(place_key(unit, location))
    floors = _FLOORS_OF_UNIT.get(unit.replace('-', '').upper(), [])
    return floors[0] if len(floors) == 1 else None


# ── reading the workbook ─────────────────────────────────────────────────────

@dataclass
class Report:
    """The report's lot sheet, read once: both the load and the mail use it."""
    source: str                     # the file name, for the SQL header and the mail
    sheet: str
    rows: list[tuple]
    header: int                     # index of the 'Inward Dt' row
    day: date                       # "Report Date": the day this stock opens
    as_on: datetime                 # "As On Date": the stock position it shows
    columns: list[str] = field(default_factory=list)


def read_report(source: Union[str, Path, IO[bytes]], name: str | None = None) -> Report:
    """Open a Savla / Rishi report: the first sheet with an 'Inward Dt' header row
    in its first 10 rows (the lot sheet; the workbook also carries pivots and an
    older day's copy, which come after it)."""
    if name is None:
        name = Path(source).name if isinstance(source, (str, Path)) else 'report.xlsx'
    try:
        wb = openpyxl.load_workbook(source, read_only=True, data_only=True)
    except Exception as exc:        # zipfile.BadZipFile, KeyError, InvalidFileException, ...
        raise ColdReportError(
            'not_an_xlsx', 'This file could not be opened as an Excel workbook (.xlsx). '
            'Upload the report as Savla / Rishi send it.', {'error': str(exc)[:200]}) from exc
    try:
        ws = next((w for w in wb.worksheets
                   if any(r and r[0] == 'Inward Dt' for r in w.iter_rows(max_row=10, values_only=True))), None)
        if ws is None:
            raise ColdReportError(
                'not_a_cold_report', "No sheet in this workbook has the report's lot table "
                "(a header row starting 'Inward Dt'). Is this the Savla / Rishi stock report?",
                {'sheets': wb.sheetnames})
        title = ws.title
        rows = list(ws.iter_rows(values_only=True))
    finally:
        wb.close()
    h = next(i for i, r in enumerate(rows) if r and r[0] == 'Inward Dt')
    report_day = rows[1][1] if len(rows) > 1 and len(rows[1]) > 1 else None
    as_on = rows[2][1] if len(rows) > 2 and len(rows[2]) > 1 else None
    if not isinstance(report_day, datetime) or not isinstance(as_on, datetime):
        raise ColdReportError(
            'no_report_date', f"Sheet '{title}' does not have its 'Report Date :' and 'As On Date :' "
            "dates in B2 and B3, so the day this stock opens is unknown.",
            {'sheet': title, 'B2': str(report_day), 'B3': str(as_on)})
    columns = [str(x).strip() if x is not None else '' for x in rows[h]]
    missing = [c for c in REQUIRED_COLUMNS if c not in rows[h][:26]]
    if missing:
        raise ColdReportError(
            'missing_columns', f"Sheet '{title}' is missing these columns: {', '.join(missing)}.",
            {'sheet': title, 'missing': missing})
    return Report(source=name, sheet=title, rows=rows, header=h, day=report_day.date(),
                  as_on=as_on, columns=columns)


# ── the catalogue ────────────────────────────────────────────────────────────

async def read_catalogue(conn: asyncpg.Connection) -> tuple[list[dict], dict[str, str]]:
    """all_sku, and earlier loads' article names keyed by their normalised form."""
    sku = [dict(r) for r in await conn.fetch(
        'SELECT particulars, item_type, item_group, sub_group FROM all_sku')]
    names = await conn.fetch(
        "SELECT DISTINCT item_name FROM new_stock_entries "
        "WHERE entry_id LIKE 'COLD%' AND total_weight <> 0")
    return sku, {norm(r['item_name']): r['item_name'] for r in names}


# ── the load script ──────────────────────────────────────────────────────────

def build(report: Report, sku: list[dict], earlier: dict[str, str], *,
          entered_by: str = DEFAULT_ENTERED_BY) -> tuple[str, dict]:
    """The load as one SQL script, and a summary of what it holds.

    Raises ColdReportError('unmapped_lines') listing every report line it cannot
    place, rather than stopping at the first."""
    by_sku = collections.defaultdict(list)
    for s in sku:
        by_sku[norm(s['particulars'])].append(s)

    rows, h = report.rows, report.header
    DAY = report.day
    ENTRY_ID = f'COLD{DAY:%m%d}'
    CREATED_AT = f'{DAY:%Y-%m-%d} 09:00:00+05:30'
    AS_ON = f'{report.as_on:%d-%m-%Y}'
    AUTHORITY = f'Cold storage report (Savla / Rishi / Eskimo) as on {AS_ON} - opening stock {DAY:%d-%m-%Y}'
    SRC = _comment(report.source)
    ENTERED_BY = lit(entered_by)

    hdr = rows[h][:26]
    lines, skipped, skipped_zero, problems, all_kg = [], [], [], [], 0.0
    unknown = collections.defaultdict(lambda: {'lines': 0, 'kg': 0.0, 'rows': []})
    for i, r in enumerate(rows[h + 1:], start=h + 2):
        if not any(r[:26]):
            continue
        d = dict(zip(hdr, r[:26]))
        unit = str(d['Unit']).strip()
        loc = '' if d['Storage Location'] is None else str(d['Storage Location']).strip()
        try:
            kg = float(d['Total Inventory Kgs'])
            float(d['Net Qty On Cartons']), float(d['Weight KG/Box'])
        except (TypeError, ValueError):
            problems.append((i, f"non-numeric kg/cartons/kg-per-box: {d['Tally Name']}"))
            continue
        all_kg += kg
        if unit in SKIP_UNITS:
            skipped.append((i, kg))
            continue
        if kg == 0:
            skipped_zero.append(i)
            continue
        place = resolve_place(unit, loc)
        if place is None:
            if not loc and unit.replace('-', '').upper() in _FLOORS_OF_UNIT:
                problems.append((i, f"no Storage Location, and {unit} has more than one store: {d['Tally Name']}"))
            else:
                u = unknown[(unit, loc)]
                u['lines'] += 1
                u['kg'] += kg
                u['rows'].append(i)
            continue
        key = ALIASES.get(norm(d['Tally Name']), norm(d['Tally Name']))
        hits = by_sku.get(key)
        if not hits:
            problems.append((i, d['Tally Name']))
            continue
        s0 = hits[0]
        if len({(x['item_type'], x['item_group'], x['sub_group']) for x in hits}) > 1:
            problems.append((i, 'ambiguous ' + d['Tally Name']))
        item = earlier.get(key) or ' '.join(str(s0['particulars']).upper().split())
        sub = str(d['Sub Group Name*'] or '')
        off = item == 'OFF-GRADE DATES' or OFF_GRADE.search(sub)
        remark = (f"lot {d['Lot No']} | inward {d['Inward Dt']} | {d['Company Name']} | "
                  f"{d['Group Name*']} / {sub} | {unit} @ {loc}")
        lines.append(dict(
            row=i, item_name=item, item_type=str(s0['item_type']).upper(),
            item_category=str(s0['item_group']).upper(), item_subcategory=str(s0['sub_group']).upper(),
            warehouse=place[0], floor_name=place[1],
            total_quantity=q(d['Net Qty On Cartons'], 2), unit_uom=q(d['Weight KG/Box'], 3),
            total_weight=q(kg, 2), stock_type='Off Grade/Rejection' if off else 'Fresh Stock',
            remark=remark[:255]))

    if problems:
        raise ColdReportError(
            'unmapped_lines',
            f'{len(problems)} line(s) of the report cannot be matched to an article or store, so '
            'nothing was loaded. Ask IT to map them (an alias, or the article in the SKU master), '
            'then upload again.',
            {'lines': [{'row': r, 'problem': str(t)} for r, t in problems]}, status=422)
    if not lines:
        raise ColdReportError(
            'nothing_to_load', f"Sheet '{report.sheet}' has no stock at the cold stores Stock Take "
            'counts, so there is nothing to load.', {'sheet': report.sheet}, status=422)

    tot = collections.defaultdict(lambda: [0, Decimal(0)])
    for l in lines:
        t = tot[(l['warehouse'], l['floor_name'])]
        t[0] += 1
        t[1] += l['total_weight']
    grand = sum(t[1] for t in tot.values())
    skipped_kg = sum(k for _, k in skipped)
    values = ',\n'.join(
        '    (' + ', '.join([
            str(l['row']), lit(l['item_name']), lit(l['item_type']), lit(l['item_category']),
            lit(l['item_subcategory']), lit(l['warehouse']), lit(l['floor_name']),
            str(l['total_quantity']), str(l['unit_uom']), str(l['total_weight']),
            lit(l['stock_type']), lit(l['remark'])]) + ')'
        for l in lines)
    expected = '\n'.join(f"--   {w:<7} {f:<11} {n:>4} lines  {kg:>12,.2f} kg" for (w, f), (n, kg) in sorted(tot.items()))
    place_values = ', '.join(f"({lit(w.replace('-', '').upper())}, {lit(f.upper())})" for w, f in PLACES)
    place_map = ', '.join(f"({lit(w.replace('-', '').upper())}, {lit(f.upper())}, {lit(w)}, {lit(f)})" for w, f in PLACES)
    off_desc = _comment('; '.join(sorted({f"{l['item_name']} ({l['remark'].split(' | ')[3]})"
                                          for l in lines if l['stock_type'] != 'Fresh Stock'})) or 'none')
    unknown_list = [dict(unit=u, location=f, lines=v['lines'], kg=round(v['kg'], 2), rows=v['rows'])
                    for (u, f), v in sorted(unknown.items())]
    not_in_stock_take = ''.join(
        f"--   * {_comment(u['unit'])} @ {_comment(u['location'] or '(blank)')} ({u['lines']} lines, "
        f"{u['kg']:,.2f} kg) - a store Stock Take does not have.\n" for u in unknown_list)
    D = f"DATE '{DAY:%Y-%m-%d}'"

    sql = f"""-- Savla / Rishi / Eskimo cold storage OPENING STOCK for {DAY:%d %b %Y} -> Stock Take.
-- Source: {SRC},
--         sheet '{_comment(report.sheet)}' (report dated {DAY:%d-%m-%Y}, stock as on {AS_ON}).
--
-- Run once on RDS warehouse_db, as one script (backend/scripts/apply_cold_storage_report.py).
-- It is a single transaction: if any guard fails, nothing is written.
--
-- WHAT IT WRITES (new_stock_entries only, entry_id '{ENTRY_ID}'), shaped exactly as COLD1019:
--   1. One COUNT row per lot line of the report, dated {DAY:%d %b %Y} 09:00 IST.
--        item_name = Tally Name as the all_sku article (category / sub category / type
--        from all_sku); warehouse = Unit; floor_name = Storage Location; quantity =
--        cartons, unit_uom = kg per box, total_weight = kg.
--        Off Grade/Rejection: {off_desc}.
--   2. A 0 kg COUNT row for every article still showing stock at those {len(PLACES)} places
--      that is NOT in the report (latest stock is per article per place, so without
--      this an article gone since the last load would keep its old quantity).
--
-- Postings made on {DAY:%d %b} or later at these places are still added on top.
--
-- NOT LOADED:
--   * A-185 Cold ({len(skipped)} lines, {skipped_kg:,.2f} kg) - counted on the floor app.
--   * {len(skipped_zero)} lines at 0 kg (step 2 zeroes any of those articles still showing stock).
{not_in_stock_take}--
-- EXPECTED after step 1 ({grand:,.2f} kg):
{expected}

BEGIN;
SET LOCAL lock_timeout = '10s';

-- Refuse to load twice, or on top of a count already made that day at these
-- places: counts on the same day are SUMMED, so either would double stock.
DO $$
DECLARE n bigint;
BEGIN
    SELECT COUNT(*) INTO n FROM new_stock_entries
     WHERE entry_id = '{ENTRY_ID}'
        OR ((created_at AT TIME ZONE 'Asia/Kolkata')::date = {D}
            AND (source_kind IS NULL OR source_kind = 'COUNT')
            AND (REPLACE(UPPER(BTRIM(warehouse)), '-', ''), UPPER(BTRIM(COALESCE(floor_name, ''))))
                IN (VALUES {place_values}));
    IF n > 0 THEN
        RAISE EXCEPTION '% count row(s) already exist for {DAY:%d %b %Y} at the cold stores (or {ENTRY_ID} already loaded) - refusing to double-load', n;
    END IF;
END $$;

CREATE TEMP TABLE cold_load (
    xl_row           int     NOT NULL,
    item_name        text    NOT NULL,
    item_type        text,
    item_category    text,
    item_subcategory text,
    warehouse        text    NOT NULL,
    floor_name       text    NOT NULL,
    total_quantity   numeric NOT NULL,
    unit_uom         numeric NOT NULL,
    total_weight     numeric NOT NULL,
    stock_type       text    NOT NULL,
    remark           text
) ON COMMIT DROP;

-- ALIASES applied (Tally Name -> article):
{chr(10).join(f"--   {k!r} -> {v!r}" for k, v in ALIASES.items())}
INSERT INTO cold_load VALUES
{values};

-- ── 1. The report ─────────────────────────────────────────────────────────
INSERT INTO new_stock_entries (
    item_name, item_type, item_category, item_subcategory,
    warehouse, floor_name, total_quantity, unit_uom, total_weight,
    entered_by, authority, created_at, updated_at,
    stock_type, entry_id, status, is_checked, verified, remark, source_kind
)
SELECT item_name, item_type, item_category, item_subcategory,
       warehouse, floor_name, total_quantity, unit_uom, total_weight,
       {ENTERED_BY}, '{AUTHORITY}',
       TIMESTAMPTZ '{CREATED_AT}', TIMESTAMPTZ '{CREATED_AT}',
       stock_type, '{ENTRY_ID}', 'submitted', FALSE, FALSE, remark, 'COUNT'
  FROM cold_load
 ORDER BY xl_row;

-- ── 2. Zero what the report no longer holds ───────────────────────────────
-- Balance before {DAY:%d %b}, computed the way latest_stock_service does.
WITH places(k_wh, k_fl) AS (VALUES {place_values}),
cnt AS (
    SELECT UPPER(BTRIM(item_name)) AS k_item,
           COALESCE(stock_type, 'Fresh Stock') AS k_stock,
           REPLACE(UPPER(BTRIM(warehouse)), '-', '') AS k_wh,
           UPPER(BTRIM(COALESCE(floor_name, ''))) AS k_fl,
           (created_at AT TIME ZONE 'Asia/Kolkata')::date AS count_day,
           SUM(total_weight) AS w,
           MIN(item_name) AS item_name, MIN(item_type) AS item_type,
           MIN(item_category) AS item_category, MIN(item_subcategory) AS item_subcategory
      FROM new_stock_entries
     WHERE (source_kind IS NULL OR source_kind = 'COUNT')
       AND (status IS NULL OR status <> 'draft')
       AND (created_at AT TIME ZONE 'Asia/Kolkata')::date < {D}
       AND (REPLACE(UPPER(BTRIM(warehouse)), '-', ''), UPPER(BTRIM(COALESCE(floor_name, ''))))
           IN (SELECT k_wh, k_fl FROM places)
     GROUP BY 1, 2, 3, 4, 5
),
latest AS (
    SELECT DISTINCT ON (k_item, k_stock, k_wh, k_fl) *
      FROM cnt
     ORDER BY k_item, k_stock, k_wh, k_fl, count_day DESC
),
txn AS (
    SELECT UPPER(BTRIM(t.item_name)) AS k_item,
           COALESCE(t.stock_type, 'Fresh Stock') AS k_stock,
           REPLACE(UPPER(BTRIM(t.warehouse)), '-', '') AS k_wh,
           UPPER(BTRIM(COALESCE(t.location, ''))) AS k_fl,
           SUM(CASE WHEN t.operation = 'ADDITION' THEN t.qty_kg ELSE -t.qty_kg END) AS net_kg,
           MIN(t.item_name) AS item_name, MIN(t.material_type) AS item_type,
           MIN(t.item_category) AS item_category, MIN(t.item_subcategory) AS item_subcategory
      FROM stocktake_transactions t
      LEFT JOIN latest l
             ON l.k_item = UPPER(BTRIM(t.item_name))
            AND l.k_stock = COALESCE(t.stock_type, 'Fresh Stock')
            AND l.k_wh = REPLACE(UPPER(BTRIM(t.warehouse)), '-', '')
            AND l.k_fl = UPPER(BTRIM(COALESCE(t.location, '')))
     WHERE (t.created_at AT TIME ZONE 'Asia/Kolkata')::date < {D}
       AND (l.count_day IS NULL OR (t.created_at AT TIME ZONE 'Asia/Kolkata')::date >= l.count_day)
       AND (REPLACE(UPPER(BTRIM(t.warehouse)), '-', ''), UPPER(BTRIM(COALESCE(t.location, ''))))
           IN (SELECT k_wh, k_fl FROM places)
     GROUP BY 1, 2, 3, 4
),
on_hand AS (
    SELECT COALESCE(l.k_item, t.k_item) AS k_item,
           COALESCE(l.k_stock, t.k_stock) AS k_stock,
           COALESCE(l.k_wh, t.k_wh) AS k_wh,
           COALESCE(l.k_fl, t.k_fl) AS k_fl,
           COALESCE(l.item_name, t.item_name) AS item_name,
           COALESCE(l.item_type, t.item_type) AS item_type,
           COALESCE(l.item_category, t.item_category) AS item_category,
           COALESCE(l.item_subcategory, t.item_subcategory) AS item_subcategory,
           COALESCE(l.w, 0) + COALESCE(t.net_kg, 0) AS kg,
           l.count_day
      FROM latest l
      FULL JOIN txn t USING (k_item, k_stock, k_wh, k_fl)
)
INSERT INTO new_stock_entries (
    item_name, item_type, item_category, item_subcategory,
    warehouse, floor_name, total_quantity, unit_uom, total_weight,
    entered_by, authority, created_at, updated_at,
    stock_type, entry_id, status, is_checked, verified, remark, source_kind
)
SELECT o.item_name, o.item_type, o.item_category, o.item_subcategory,
       p.wh, p.fl, 0, 0, 0,
       {ENTERED_BY}, '{AUTHORITY}',
       TIMESTAMPTZ '{CREATED_AT}', TIMESTAMPTZ '{CREATED_AT}',
       o.k_stock, '{ENTRY_ID}', 'submitted', FALSE, FALSE,
       LEFT('Not in cold storage report as on {AS_ON} - set to 0 (was '
            || ROUND(o.kg, 2) || ' kg, last counted ' || COALESCE(o.count_day::text, 'never') || ')', 255),
       'COUNT'
  FROM on_hand o
  JOIN (VALUES {place_map}) AS p(k_wh, k_fl, wh, fl) ON p.k_wh = o.k_wh AND p.k_fl = o.k_fl
 WHERE ROUND(o.kg, 2) <> 0
   AND NOT EXISTS (
        SELECT 1 FROM cold_load c
         WHERE UPPER(BTRIM(c.item_name)) = o.k_item
           AND c.stock_type = o.k_stock
           AND REPLACE(UPPER(c.warehouse), '-', '') = o.k_wh
           AND UPPER(c.floor_name) = o.k_fl)
 ORDER BY p.wh, p.fl, o.item_name;

-- ── Check: should match EXPECTED in the header (zeroed lines show 0 kg) ──
SELECT warehouse, floor_name,
       COUNT(*) FILTER (WHERE total_weight <> 0) AS report_lines,
       COUNT(*) FILTER (WHERE total_weight = 0)  AS zeroed_articles,
       SUM(total_weight)                          AS kg
  FROM new_stock_entries
 WHERE entry_id = '{ENTRY_ID}'
 GROUP BY 1, 2
 ORDER BY 1, 2;

-- Articles zeroed by step 2, with what they showed before.
SELECT warehouse, floor_name, item_name, stock_type, remark
  FROM new_stock_entries
 WHERE entry_id = '{ENTRY_ID}' AND total_weight = 0
 ORDER BY 1, 2, 3;

-- Loaded article names the live catalogue does not know (expected: none).
SELECT DISTINCT n.item_name
  FROM new_stock_entries n
 WHERE n.entry_id = '{ENTRY_ID}'
   AND NOT EXISTS (SELECT 1 FROM all_sku s
                    WHERE UPPER(BTRIM(s.particulars)) = UPPER(BTRIM(n.item_name)));

COMMIT;
"""
    summary = dict(entry_id=ENTRY_ID, day=DAY, as_on=AS_ON, sheet=report.sheet, source=report.source,
                   all_kg=all_kg, lines=len(lines), kg=grand, skipped=len(skipped), skipped_kg=skipped_kg,
                   zero=len(skipped_zero), places=dict(tot), off_grade=off_desc, unknown_places=unknown_list)
    return sql, summary


# ── running it ───────────────────────────────────────────────────────────────

def split_sql(sql: str) -> tuple[str, list[str]]:
    """The writes (between BEGIN; and the first check) and the check SELECTs."""
    body = sql.split('BEGIN;', 1)[1].split(CHECK_MARK, 1)[0]
    tail = sql.split(CHECK_MARK, 1)[1].split('\n', 1)[1].rsplit('COMMIT;', 1)[0]
    return body, [s.strip() for s in tail.split(';') if 'SELECT' in s]


async def run(conn: asyncpg.Connection, sql: str, *, dry_run: bool) -> dict[str, list[dict]]:
    """Run the load in one transaction and return its three checks. A dry run
    rolls back, writing nothing. Raises ColdReportError('already_loaded') when the
    day is in already."""
    body, checks = split_sql(sql)
    tr = conn.transaction()
    await tr.start()
    try:
        await conn.execute('SELECT pg_advisory_xact_lock($1)', LOAD_LOCK_KEY)
        await conn.execute(body)
        results = [[dict(r) for r in await conn.fetch(s)] for s in checks]
    except asyncpg.RaiseError as exc:
        await tr.rollback()
        raise ColdReportError(
            'already_loaded', 'This day is already loaded into Stock Take, so nothing was written. '
            "(The database says: " + str(exc) + ')', {'db_message': str(exc)}, status=409) from exc
    except BaseException:
        await tr.rollback()
        raise
    if dry_run:
        await tr.rollback()
    else:
        await tr.commit()
    by_place, zeroed, unknown_articles = (results + [[], [], []])[:3]
    return {'places': by_place, 'zeroed': zeroed, 'unknown_articles': unknown_articles}


async def previous_load(conn: asyncpg.Connection, before: date) -> dict[str, Any] | None:
    """The last cold storage load dated before `before`, per place, to compare with."""
    row = await conn.fetchrow(
        """SELECT entry_id, (MAX(created_at) AT TIME ZONE 'Asia/Kolkata')::date AS day
             FROM new_stock_entries
            WHERE entry_id LIKE 'COLD%' AND (created_at AT TIME ZONE 'Asia/Kolkata')::date < $1
            GROUP BY entry_id ORDER BY 2 DESC LIMIT 1""", before)
    if row is None:
        return None
    places = await conn.fetch(
        """SELECT warehouse, floor_name,
                  COUNT(*) FILTER (WHERE total_weight <> 0) AS lines, SUM(total_weight) AS kg
             FROM new_stock_entries WHERE entry_id = $1 GROUP BY 1, 2 ORDER BY 1, 2""", row['entry_id'])
    return {'entry_id': row['entry_id'], 'day': row['day'], 'places': [dict(p) for p in places]}


async def postings_since(conn: asyncpg.Connection, day: date) -> list[dict]:
    """Adjustments / transfers at the cold stores dated `day` or later: Stock Take
    adds them on top of the report, so they explain a gap between the two."""
    keys = [place_key(w, f) for w, f in PLACES]
    rows = await conn.fetch(
        """SELECT REPLACE(UPPER(BTRIM(warehouse)), '-', '') AS wh,
                  UPPER(BTRIM(COALESCE(location, ''))) AS fl,
                  COUNT(*) AS postings,
                  SUM(CASE WHEN operation = 'ADDITION' THEN qty_kg ELSE -qty_kg END) AS net_kg
             FROM stocktake_transactions
            WHERE (created_at AT TIME ZONE 'Asia/Kolkata')::date >= $1
            GROUP BY 1, 2""", day)
    return [dict(r) for r in rows if (r['wh'], r['fl']) in keys]


def stock_by_place(stock_rows: list[dict]) -> dict[tuple[str, str], float]:
    """Stock Take's current kg per cold place (fetch_stock_by_place rows)."""
    keys = {place_key(w, f): (w, f) for w, f in PLACES}
    out: dict[tuple[str, str], float] = collections.defaultdict(float)
    for r in stock_rows:
        k = (str(r.get('warehouse') or '').replace('-', '').upper(), str(r.get('floor_key') or '').upper())
        if k in keys:
            out[keys[k]] += float(r.get('total_weight') or 0)
    return dict(out)
