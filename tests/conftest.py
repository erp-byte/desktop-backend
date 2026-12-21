"""Shared fixtures.

THE MATERIAL GATE IS OFF BY DEFAULT IN TESTS
    The routes that create job cards (Create Job Card, Merge process, Approve)
    first ask production/services/material_check whether the material is in
    Stock Take, and afterwards move the line's floor requisitions onto the new
    card. The route tests in this suite drive those routes over hand-written fake
    connections that answer only the statements their own subject makes; they are
    about floors, refusals, notifications and actors, not stock.

    So both steps are switched off here for every test, and a test that IS about
    them asks for them with `@pytest.mark.material_gate` (see
    tests/services/test_material_gate.py), supplying the stock it wants.
"""
import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "material_gate: run with the material gate and request attachment live "
        "(they are switched off for every other test).")


@pytest.fixture(autouse=True)
def _material_gate_off(request, monkeypatch):
    if request.node.get_closest_marker("material_gate"):
        yield
        return
    from app.modules.production import router as production_router
    from app.modules.production.services import material_check

    async def _nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(material_check, "_gate_setting", lambda: "")
    async def _no_lines(*args, **kwargs):
        return []

    monkeypatch.setattr(production_router, "_attach_line_requests", _nothing)
    monkeypatch.setattr(production_router, "_uncarded_line_ids", _no_lines)
    yield
