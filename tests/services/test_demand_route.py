"""GET /api/v1/so/demand: filter checks, and the filters reaching the service."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.modules.so import router as so_router


class _Conn:
    pass


class _Acquire:
    async def __aenter__(self):
        return _Conn()

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def acquire(self):
        return _Acquire()


def _call(monkeypatch, **params):
    seen = {}

    async def fake(conn, *, company):
        seen.update(company=company)
        return {"notes": [], "summary": {}, "materials": [], "fgs": [], "threshold": 0.86}
    monkeypatch.setattr(so_router.demand, "fetch_demand", fake)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool())))
    args = {"company": "", "so_type": "", **params}
    out = asyncio.run(so_router.get_demand(req, user=SimpleNamespace(), **args))
    return out, seen


def test_the_company_reaches_the_service_and_comes_back(monkeypatch):
    out, seen = _call(monkeypatch, company=" cfpl ")
    assert seen == {"company": "CFPL"}
    assert (out["company"], out["threshold"]) == ("CFPL", 0.86)
    assert "so_type" not in out
    assert "as_of" in out


@pytest.mark.parametrize("so_type", ["all", "customer", "ALL"])
def test_the_hosted_pages_all_and_customer_both_get_the_customer_sos(monkeypatch, so_type):
    # The page hosted since 8 Dec still sends its SO type picker's value.
    out, seen = _call(monkeypatch, company="cfpl", so_type=so_type)
    assert seen == {"company": "CFPL"}
    assert out["notes"] == []


def test_the_hosted_pages_internal_gets_nothing_and_says_why(monkeypatch):
    out, seen = _call(monkeypatch, so_type="internal")
    assert seen == {}                       # the database is not even read
    assert out["materials"] == [] and out["fgs"] == []
    assert out["summary"]["to_order_kg"] == 0
    assert out["notes"] == [so_router.INTERNAL_NOT_COUNTED]


def test_an_unknown_company_is_a_400(monkeypatch):
    with pytest.raises(HTTPException) as e:
        _call(monkeypatch, company="XYZ")
    assert e.value.status_code == 400


def test_the_export_is_an_xlsx_named_for_the_filters(monkeypatch):
    import io

    from openpyxl import load_workbook
    seen = {}

    async def fake(conn, *, company):
        seen.update(company=company)
        return {"notes": [], "summary": {}, "materials": [], "fgs": [], "threshold": 0.86}
    monkeypatch.setattr(so_router.demand, "fetch_demand", fake)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool())))
    res = asyncio.run(so_router.export_demand(req, user=SimpleNamespace(), company="cdpl", so_type="all"))
    assert seen == {"company": "CDPL"}
    assert res.media_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert 'filename="RM to order CDPL ' in res.headers["content-disposition"]
    assert res.headers["x-total-rows"] == "0"
    assert load_workbook(io.BytesIO(res.body)).sheetnames == ["RM to order", "RM by FG", "Not costed"]


def test_the_export_checks_the_filters_too(monkeypatch):
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool())))
    with pytest.raises(HTTPException) as e:
        asyncio.run(so_router.export_demand(req, user=SimpleNamespace(), company="XYZ", so_type=""))
    assert e.value.status_code == 400


def test_the_hosted_pages_internal_export_is_an_empty_workbook_with_the_note(monkeypatch):
    import io

    from openpyxl import load_workbook

    async def fail(conn, *, company):
        raise AssertionError("internal SOs never reach the database read")
    monkeypatch.setattr(so_router.demand, "fetch_demand", fail)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool())))
    res = asyncio.run(so_router.export_demand(req, user=SimpleNamespace(), company="", so_type="internal"))
    assert res.headers["x-total-rows"] == "0"
    ws = load_workbook(io.BytesIO(res.body))["RM to order"]
    assert ws.cell(3, 1).value == so_router.INTERNAL_NOT_COUNTED
