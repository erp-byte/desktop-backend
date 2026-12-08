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

    async def fake(conn, *, company, so_type):
        seen.update(company=company, so_type=so_type)
        return {"notes": [], "summary": {}, "materials": [], "fgs": [], "threshold": 0.86}
    monkeypatch.setattr(so_router.demand, "fetch_demand", fake)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool())))
    args = {"company": "", "so_type": "all", **params}
    out = asyncio.run(so_router.get_demand(req, user=SimpleNamespace(), **args))
    return out, seen


def test_the_filters_reach_the_service_and_come_back(monkeypatch):
    out, seen = _call(monkeypatch, company=" cfpl ", so_type="customer")
    assert seen == {"company": "CFPL", "so_type": "customer"}
    assert (out["company"], out["so_type"], out["threshold"]) == ("CFPL", "customer", 0.86)
    assert "as_of" in out


@pytest.mark.parametrize("params", [{"company": "XYZ"}, {"so_type": "everything"}])
def test_an_unknown_filter_is_a_400(monkeypatch, params):
    with pytest.raises(HTTPException) as e:
        _call(monkeypatch, **params)
    assert e.value.status_code == 400


def test_the_export_is_an_xlsx_named_for_the_filters(monkeypatch):
    import io

    from openpyxl import load_workbook
    seen = {}

    async def fake(conn, *, company, so_type):
        seen.update(company=company, so_type=so_type)
        return {"notes": [], "summary": {}, "materials": [], "fgs": [], "threshold": 0.86}
    monkeypatch.setattr(so_router.demand, "fetch_demand", fake)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool())))
    res = asyncio.run(so_router.export_demand(req, user=SimpleNamespace(), company="cdpl", so_type="customer"))
    assert seen == {"company": "CDPL", "so_type": "customer"}
    assert res.media_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert 'filename="RM to order CDPL Customer SOs ' in res.headers["content-disposition"]
    assert res.headers["x-total-rows"] == "0"
    assert load_workbook(io.BytesIO(res.body)).sheetnames == ["RM to order", "RM by FG", "Not costed"]


def test_the_export_checks_the_filters_too(monkeypatch):
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=_Pool())))
    with pytest.raises(HTTPException) as e:
        asyncio.run(so_router.export_demand(req, user=SimpleNamespace(), company="XYZ", so_type="all"))
    assert e.value.status_code == 400
