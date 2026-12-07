"""The PO detail a box save replies with names each box's client key.

Material In's Print on a new section saves first and then prints. The labels
need the box ids the server just made, and the page finds its boxes in the
reply by the key it sent with each one (client_key). Without the key in the
reply, the first print has no ids and its labels say "Save first".
"""
from __future__ import annotations

from app.modules.purchase.schemas.header import POHeaderOut
from app.modules.purchase.services.queries import build_po_detail

HEADER = {"transaction_no": "TR-1", "entity": "cfpl"}
LINES = [{"line_number": 1, "sku_name": "FARDH DATES"}]
SECTIONS = {1: [{"section_number": 1, "lot_number": "30638",
                 "manufacturing_date": "2026-12-01", "expiry_date": "2027-06-01"}]}


def box(box_id, number, client_key):
    return {"box_id": box_id, "box_number": number, "net_weight": 10, "gross_weight": 10.5,
            "lot_number": "30638", "count": None, "client_key": client_key}


def test_each_box_in_the_reply_names_its_client_key():
    boxes = {(1, 1): [box("B-1", 1, "sec-a:1"), box("B-2", 2, "sec-a:2")]}
    out = POHeaderOut(**build_po_detail(HEADER, LINES, SECTIONS, boxes))
    got = [(b.box_id, b.client_key) for b in out.lines[0].sections[0].boxes]
    assert got == [("B-1", "sec-a:1"), ("B-2", "sec-a:2")]


def test_a_box_saved_without_a_key_has_none():
    boxes = {(1, 1): [{k: v for k, v in box("B-1", 1, None).items() if k != "client_key"}]}
    out = POHeaderOut(**build_po_detail(HEADER, LINES, SECTIONS, boxes))
    assert out.lines[0].sections[0].boxes[0].client_key is None
