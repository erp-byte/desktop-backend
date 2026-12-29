"""The cold storage report upload: report -> Stock Take load -> stock summary mail.

The load SQL was checked against the script it replaces on every report in
backend/ (12 Nov - 28 Dec 2026, 27 identical; 11 Dec now loads where the script
refused a blank Eskimo location, line for line as COLD1211 was loaded by hand;
28 Dec left out SHEETAl COLD until Sheetal Cold was added on 29 Dec) and run end to end, preview / apply / read-back /
mail-not-configured, on a copy of the live database in a rolled-back
transaction. These tests cover the rules that need no database, on a workbook
built here.
"""
from __future__ import annotations

import io
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace

import openpyxl
import pytest

from app.modules.stock_take.services import cold_report_load as L
from app.modules.stock_take.services import cold_report_upload as U
from app.modules.stock_take.services import stock_summary_mail as M

HEADER = ['Inward Dt', 'Unit', 'Inward No', 'Item Description', 'Item Mark', 'Vakkal', 'Lot No',
          'Net Qty On Cartons', 'Total Inventory Kgs', 'Weight KG/Box', 'Group Name*', 'Sub Group Name*',
          'Sub-Group Item Mark', 'Sub Sub Group Name*', 'Item Display Name*', 'Tally Name', 'Company Name',
          'Storage Location', 'Exporter', 'Major Group', 'Dates/OTD', 'Last Purchase Rate', 'Value']

SKU = [
    {'particulars': 'Wet Dates Seedless Khalas', 'item_type': 'rm', 'item_group': 'Dates', 'sub_group': 'Khalas'},
    {'particulars': 'CALIFORNIA PISTA', 'item_type': 'rm', 'item_group': 'Pista', 'sub_group': 'Inshell'},
    {'particulars': 'OFF-GRADE DATES', 'item_type': 'rm', 'item_group': 'Dates', 'sub_group': 'Off grade'},
    {'particulars': 'DATE SYRUP', 'item_type': 'rm', 'item_group': 'Dates', 'sub_group': 'Syrup'},
    {'particulars': '25kg al barakah date syrup v1', 'item_type': 'rm', 'item_group': 'dates', 'sub_group': 'syrup'},
]


def line(unit, loc, tally, kg, cartons=10, per_box=10, group='Premium Dates', sub='Khalas', value=None):
    row = {h: None for h in HEADER}
    row.update({'Inward Dt': datetime(2026, 12, 1), 'Unit': unit, 'Lot No': 101, 'Net Qty On Cartons': cartons,
                'Total Inventory Kgs': kg, 'Weight KG/Box': per_box, 'Group Name*': group,
                'Sub Group Name*': sub, 'Tally Name': tally, 'Company Name': 'CFPL',
                'Storage Location': loc, 'Dates/OTD': 'Dates', 'Value': value if value is not None else kg * 100})
    return [row[h] for h in HEADER]


def workbook(lines, *, day=datetime(2026, 12, 28), as_on=datetime(2026, 12, 27), pivot_first=True) -> bytes:
    wb = openpyxl.Workbook()
    ws0 = wb.active
    ws0.title = 'Pivot CFPL'
    ws0.append(['Sum of kg', 'Location'])
    ws = wb.create_sheet('28th Dec,26') if pivot_first else ws0
    ws.append(['Savla Foods & Rishi Cold Storage Pvt Ltd'])
    ws.append(['Report Date :', day])
    ws.append(['As On Date :', as_on])
    ws.append(['Stock Details Report'])
    ws.append([])
    ws.append(HEADER)
    for l in lines:
        ws.append(l)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def report(lines, name='Savla_Rishi_Inventory_28th Dec.xlsx', **kw) -> L.Report:
    return L.read_report(io.BytesIO(workbook(lines, **kw)), name=name)


STANDARD = [
    line('D-39', 'Savla', 'WET DATES SEEDLESS KHALAS(TAJIR RTV)', 500),      # alias
    line('D-514', 'Savla Bond', 'California Pista', 250, group='Pista', sub='Inshell'),
    line('Eskimo', None, 'Wet Dates Seedless Khalas', 120),                   # blank location
    line('Rishi', 'Rishi', 'Wet Dates Seedless Khalas', 80, sub='Khalas-Rej'),  # off grade
    line('A-185', 'A-185 Cold', 'Wet Dates Seedless Khalas', 999),            # counted on the floor app
    line('D-39', 'Savla', 'California Pista', 0, group='Pista', sub='Inshell'),  # 0 kg
    # Sheetal Cold, spelled as the 28 Dec 2026 sheet spells it; a Stock Take store from 29 Dec.
    line('SHEETAl COLD', 'SHEETAl COLD', '25KG AL BARAKAH DATE SYRUP V1', 23770, group='Date Syrup', sub='Syrup'),
    line('KOOL KING', 'KOOL KING', 'DATE SYRUP', 500, group='Date Syrup', sub='Syrup'),  # not a Stock Take store
]


# ── reading the workbook ─────────────────────────────────────────────────────

def test_reads_the_lot_sheet_not_the_pivot():
    r = report(STANDARD)
    assert r.sheet == '28th Dec,26'
    assert r.day.isoformat() == '2026-12-28' and r.as_on.day == 27


def test_not_an_xlsx():
    with pytest.raises(L.ColdReportError) as e:
        L.read_report(io.BytesIO(b'this is not a workbook'), name='x.xls')
    assert e.value.code == 'not_an_xlsx'


def test_a_workbook_without_the_lot_table():
    wb = openpyxl.Workbook()
    wb.active.append(['Particulars', 'Qty'])
    buf = io.BytesIO()
    wb.save(buf)
    with pytest.raises(L.ColdReportError) as e:
        L.read_report(io.BytesIO(buf.getvalue()))
    assert e.value.code == 'not_a_cold_report'


def test_no_report_date():
    with pytest.raises(L.ColdReportError) as e:
        report(STANDARD, day='28-12-2026')
    assert e.value.code == 'no_report_date'


# ── places ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('unit, loc, want', [
    ('D-39', 'Savla', ('D-39', 'Savla')),
    ('D39', 'SAVLA', ('D-39', 'Savla')),              # case and hyphen do not matter
    ('D-514', 'Savla Bond', ('D-514', 'Savla Bond')),
    ('Eskimo', '', ('Eskimo', 'Eskimo')),             # one store: blank means it
    ('PM Cold', '', ('PM Cold', 'PM Cold')),
    ('D-514', '', None),                              # two stores: blank is unknown
    ('SHEETAl COLD', 'SHEETAl COLD', ('Sheetal Cold', 'Sheetal Cold')),  # the 28 Dec sheet's spelling
    ('Sheetal Cold', '', ('Sheetal Cold', 'Sheetal Cold')),
    ('KOOL KING', 'KOOL KING', None),                 # not a Stock Take store
])
def test_resolve_place(unit, loc, want):
    assert L.resolve_place(unit, loc) == want


# ── the load ─────────────────────────────────────────────────────────────────

def test_build_maps_every_line():
    sql, s = L.build(report(STANDARD), SKU, {}, entered_by='Asha Patil')
    assert s['entry_id'] == 'COLD1228'
    assert s['lines'] == 5
    assert {k: (n, float(kg)) for k, (n, kg) in s['places'].items()} == {
        ('D-39', 'Savla'): (1, 500.0), ('D-514', 'Savla Bond'): (1, 250.0),
        ('Eskimo', 'Eskimo'): (1, 120.0), ('Rishi', 'Rishi'): (1, 80.0),
        ('Sheetal Cold', 'Sheetal Cold'): (1, 23770.0)}
    assert (s['skipped'], s['skipped_kg'], s['zero']) == (1, 999.0, 1)
    assert s['unknown_places'] == [{'unit': 'KOOL KING', 'location': 'KOOL KING',
                                    'lines': 1, 'kg': 500.0, 'rows': [14]}]
    assert "'WET DATES SEEDLESS KHALAS'" in sql                   # the alias, as the article
    assert "'Off Grade/Rejection'" in sql and 'Khalas-Rej' in sql
    assert "'Asha Patil'" in sql and "'Kaushal'" not in sql
    assert 'KOOL KING' in sql.split('BEGIN;')[0]                  # named under NOT LOADED
    assert "'KOOL KING'" not in sql                               # and nowhere in the writes
    assert "'Sheetal Cold'" in sql and "'SHEETAl COLD'" not in sql  # written as Stock Take spells it
    assert "'25KG AL BARAKAH DATE SYRUP V1'" in sql


def test_earlier_spelling_wins():
    sql, _ = L.build(report(STANDARD), SKU, {'CALIFORNIA PISTA': 'California Pista'})
    assert "'California Pista'" in sql


def test_entered_by_is_quoted():
    sql, _ = L.build(report(STANDARD), SKU, {}, entered_by="D'Souza")
    assert "'D''Souza'" in sql


def test_no_line_break_escapes_a_comment():
    """The file name, sheet name and sub groups land in `--` comment lines; a line
    break in any of them must not leave the rest of it as SQL."""
    evil = 'x.xlsx\nDROP TABLE all_sku; --'
    rows = [line('Rishi', 'Rishi', 'Wet Dates Seedless Khalas', 80, sub='Rej\nDELETE FROM all_sku;')]
    sql, _ = L.build(report(rows, name=evil), SKU, {})
    head = sql.split('BEGIN;')[0]
    assert all(l == '' or l.startswith('--') for l in head.split('\n')), head
    assert 'DROP TABLE' not in sql.split('BEGIN;')[1]


def test_unmapped_lines_stop_the_load_and_are_all_listed():
    rows = [*STANDARD, line('D-39', 'Savla', 'MYSTERY NUTS', 40), line('D-514', None, 'California Pista', 5)]
    with pytest.raises(L.ColdReportError) as e:
        L.build(report(rows), SKU, {})
    assert e.value.code == 'unmapped_lines' and e.value.status == 422
    problems = {d['row']: d['problem'] for d in e.value.details['lines']}
    assert problems[15] == 'MYSTERY NUTS'
    assert 'more than one store' in problems[16]


def test_ambiguous_article_stops_the_load():
    sku = [*SKU, {'particulars': 'California Pista', 'item_type': 'fg', 'item_group': 'Pista', 'sub_group': 'x'}]
    with pytest.raises(L.ColdReportError) as e:
        L.build(report(STANDARD), sku, {})
    assert any(d['problem'].startswith('ambiguous') for d in e.value.details['lines'])


def test_nothing_to_load():
    with pytest.raises(L.ColdReportError) as e:
        L.build(report([line('A-185', 'A-185 Cold', 'Wet Dates Seedless Khalas', 9)]), SKU, {})
    assert e.value.code == 'nothing_to_load'


def test_split_sql():
    sql, _ = L.build(report(STANDARD), SKU, {})
    body, checks = L.split_sql(sql)
    assert body.lstrip().startswith("SET LOCAL lock_timeout") and 'INSERT INTO new_stock_entries' in body
    assert '\nCOMMIT;' not in body and len(checks) == 3


class _Tx:
    def __init__(self, log):
        self.log = log

    async def start(self):
        self.log.append('begin')

    async def commit(self):
        self.log.append('commit')

    async def rollback(self):
        self.log.append('rollback')


class _Conn:
    def __init__(self, raise_on_body=None):
        self.log, self.raise_on_body = [], raise_on_body

    def transaction(self, **kw):
        return _Tx(self.log)

    async def execute(self, sql, *args):
        if 'pg_advisory_xact_lock' in sql:
            self.log.append('lock')
            return
        if self.raise_on_body:
            raise self.raise_on_body
        self.log.append('body')

    async def fetch(self, sql, *args):
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize('dry_run, last', [(True, 'rollback'), (False, 'commit')])
async def test_run_locks_then_commits_or_rolls_back(dry_run, last):
    sql, _ = L.build(report(STANDARD), SKU, {})
    conn = _Conn()
    out = await L.run(conn, sql, dry_run=dry_run)
    assert conn.log == ['begin', 'lock', 'body', last]
    assert set(out) == {'places', 'zeroed', 'unknown_articles'}


@pytest.mark.asyncio
async def test_a_day_already_loaded_is_refused():
    import asyncpg
    sql, _ = L.build(report(STANDARD), SKU, {})
    conn = _Conn(raise_on_body=asyncpg.RaiseError('291 count row(s) already exist'))
    with pytest.raises(L.ColdReportError) as e:
        await L.run(conn, sql, dry_run=False)
    assert e.value.code == 'already_loaded' and e.value.status == 409
    assert conn.log[-1] == 'rollback'


# ── the mail ─────────────────────────────────────────────────────────────────

def test_cold_tables_cover_every_store_but_a185_cold():
    day, tables, stores = M.cold_tables(report(STANDARD))
    assert day == '28-Dec-26'
    assert [t[0] for t in tables] == ['cold_dates', 'cold_other_than_dates']
    assert 'Sheetal Cold' in stores and 'SHEETAl COLD' not in stores   # Stock Take's spelling
    assert 'KOOL KING' in stores and 'A-185 Cold' not in stores       # unknown stores are still shown
    assert 'Eskimo' in stores                            # its blank location is its only store
    dates_kg = tables[0][3][0]
    assert dates_kg == 500 + 120 + 80 + 23770 + 500     # by group, not the Dates/OTD tag
    assert tables[1][3][0] == 250                        # the pista, tagged Dates in the sheet


def test_compose_draws_pngs_and_lists_everyone():
    people = [{'user_id': 1, 'name': 'A', 'email': 'a@x.in', 'roles': ['admin']},
              {'user_id': 2, 'name': 'B', 'email': '', 'roles': ['inventory_manager']}]
    stock = [{'warehouse': 'W202', 'floor_key': 'STORE', 'floor': 'Store', 'item_key': 'K',
              'item_category': 'seeds', 'stock_type': 'Fresh Stock', 'total_weight': 40.0}]
    s = M.compose(report(STANDARD), stock, people, uploaded_by='Asha Patil')
    assert all(png[:8] == b'\x89PNG\r\n\x1a\n' for _, png in s.images)
    assert [n for n, _ in s.images] == ['cold_dates', 'cold_other_than_dates', 'warehouse_w202']
    assert s.to[0] == 'a@x.in' and set(M.EXTRA_RECIPIENTS) <= set(s.to)
    assert 'uploaded by Asha Patil' in s.plain
    msg = M.build_message('erp@x.in', s.to, s.subject, s.plain, s.html, s.images)
    assert '__CID_' not in msg.as_string()


@asynccontextmanager
async def _acquire():
    class C:
        def transaction(self, **kw):
            @asynccontextmanager
            async def t():
                yield
            return t()
    yield C()


def _pool():
    return SimpleNamespace(acquire=_acquire)


@pytest.fixture
def no_db(monkeypatch):
    async def stock(conn):
        return [], {}

    async def people(conn):
        return [{'user_id': 1, 'name': 'A', 'email': 'a@x.in', 'roles': ['admin']}]
    monkeypatch.setattr(M, 'fetch_stock_by_place', stock)
    monkeypatch.setattr(M, 'recipients', people)


@pytest.mark.asyncio
async def test_mail_not_configured_sends_nothing(no_db, monkeypatch):
    monkeypatch.setattr(M, 'send', lambda *a, **k: pytest.fail('sent'))
    out = await M.send_summary(_pool(), report(STANDARD), SimpleNamespace(SMTP_HOST=''))
    assert out['status'] == 'not_configured'


@pytest.mark.asyncio
async def test_a_mail_server_refusal_is_reported_not_raised(no_db, monkeypatch):
    def refuse(*a, **k):
        raise OSError('connection refused')
    monkeypatch.setattr(M, 'send', refuse)
    out = await M.send_summary(_pool(), report(STANDARD), SimpleNamespace(SMTP_HOST='smtp.x'))
    assert out['status'] == 'failed' and 'connection refused' in out['error']


# ── the upload: stock first, then the mail ───────────────────────────────────

@pytest.mark.asyncio
async def test_apply_loads_the_stock_before_the_mail(tmp_path, monkeypatch):
    monkeypatch.setattr(U, 'UPLOAD_DIR', tmp_path)
    order = []

    async def catalogue(conn):
        return SKU, {}

    async def run(conn, sql, *, dry_run):
        order.append(('load', dry_run))
        return {'places': [], 'zeroed': [], 'unknown_articles': []}

    async def nothing(*a, **k):
        return []

    async def stock(conn):
        order.append(('read back',))
        return [], {}

    async def mail(pool, rep, settings, *, uploaded_by=None, dry_run=False):
        order.append(('mail', uploaded_by))
        return {'status': 'sent', 'to': ['a@x.in']}

    monkeypatch.setattr(L, 'read_catalogue', catalogue)
    monkeypatch.setattr(L, 'run', run)
    monkeypatch.setattr(L, 'previous_load', lambda conn, day: _none())
    monkeypatch.setattr(L, 'postings_since', nothing)
    monkeypatch.setattr(M, 'recipients', nothing)
    monkeypatch.setattr(U, 'fetch_stock_by_place', stock)
    monkeypatch.setattr(M, 'send_summary', mail)

    pv = await U.preview(_pool(), workbook(STANDARD), 'r.xlsx', uploaded_by='Asha Patil', user_id=5)
    assert order == [('load', True)]
    assert pv['entry_id'] == 'COLD1228' and pv['not_loaded_stores'][0]['unit'] == 'KOOL KING'

    out = await U.apply(_pool(), SimpleNamespace(), pv['token'], uploaded_by='Asha Patil', user_id=5)
    assert order == [('load', True), ('load', False), ('read back',), ('mail', 'Asha Patil')]
    assert out['mail']['status'] == 'sent' and out['file_kept']
    assert (tmp_path / '2026-12-28_COLD1228.xlsx').exists()
    assert not list((tmp_path / 'pending').glob('*.xlsx'))

    with pytest.raises(L.ColdReportError) as e:          # a token is good once
        await U.apply(_pool(), SimpleNamespace(), pv['token'], uploaded_by='Asha Patil', user_id=5)
    assert e.value.code == 'upload_expired'


async def _none():
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize('token', ['../../etc/passwd', 'A' * 32, ''])
async def test_apply_refuses_a_made_up_token(token, tmp_path, monkeypatch):
    monkeypatch.setattr(U, 'UPLOAD_DIR', tmp_path)
    with pytest.raises(L.ColdReportError) as e:
        await U.apply(_pool(), SimpleNamespace(), token, uploaded_by='x', user_id=1)
    assert e.value.code == 'bad_token'


@pytest.mark.asyncio
async def test_preview_refuses_an_oversized_file(monkeypatch):
    monkeypatch.setattr(U, 'MAX_BYTES', 10)
    with pytest.raises(L.ColdReportError) as e:
        await U.preview(_pool(), b'x' * 11, 'r.xlsx', uploaded_by='x', user_id=1)
    assert e.value.code == 'file_too_large'
