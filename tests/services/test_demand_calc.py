"""The Demand page's calculation, on fixtures: pending SO kg -> FG stock -> SFG
stock -> BOM -> RM needed, against Stock Take stock and open POs."""
from __future__ import annotations

from datetime import date

import pytest

from app.modules.so.services import demand as D


def row(so_line_id, fg, pending_qty, kg_per_unit=1.0, *, so="CF-SO/26-27/1", company="CFPL",
        customer="Acme Retail", ordered=date(2026, 12, 1)):
    r = {"so_line_id": so_line_id, "Company": company, "SO No": so, "Customer Name": customer,
         "Order Date": ordered, "Description": fg, "Pending Qty.": pending_qty,
         "UNITS/KGS": "Kgs" if kg_per_unit == 1 else "Units"}
    if kg_per_unit is not None:
        r["Uom"] = kg_per_unit
        r["Total Kg"] = round(pending_qty * kg_per_unit, 3)
    return r


def bom(bom_id, fg, lines, *, entity="cfpl", version=1):
    return {"bom_id": bom_id, "fg_sku_name": fg, "entity": entity, "version": version,
            "lines": [{"material": m, "item_type": t, "qty": q, "loss_pct": l, "uom": "kg"}
                      for (m, t, q, l) in lines]}


def stock(name, kg, typ="RM"):
    return {"name": name, "type": typ, "kg": kg}


def po(sku, open_kg, *, txn="TR-1", po_number="CF/PO/2026-27/00100"):
    return {"transaction_no": txn, "po_number": po_number, "po_date": date(2026, 12, 2),
            "vendor": "Nut Traders", "sku_name": sku, "open_kg": open_kg}


def build(rows, *, stock_items=(), boms=(), pos=(), sfg_rows=(), line_types=None, fg_uom=None):
    return D.build_demand(rows, stock=list(stock_items), boms=list(boms), po_lines=list(pos),
                          sfg_rows=None if sfg_rows is None else list(sfg_rows),
                          line_types=line_types or {}, fg_uom=fg_uom or {})


def material(out, name):
    hits = [m for m in out["materials"] if m["name"] == name]
    assert len(hits) == 1, [m["name"] for m in out["materials"]]
    return hits[0]


CASHEW_BOM = bom(1, "Cashew Roasted Salted 200g", [("Cashew W320", "rm", 1.0, 0),
                                                    ("Pouch 200g", "pm", 5, 0)])


def test_pending_kg_goes_through_the_bom_to_rm_and_what_is_short_is_to_order():
    out = build([row(1, "Cashew Roasted Salted 200g", 100)], boms=[CASHEW_BOM],
                stock_items=[stock("CASHEW W 320", 30)], pos=[po("Cashew W320", 50)])
    m = material(out, "Cashew W320")
    assert (m["needed_kg"], m["in_stock_kg"], m["on_order_kg"], m["to_order_kg"]) == (100, 30, 50, 20)
    assert m["stock"] == [{"name": "CASHEW W 320", "type": "RM", "kg": 30, "score": 1.0}]
    assert m["orders"][0]["po_number"] == "CF/PO/2026-27/00100"
    assert [f["name"] for f in m["fgs"]] == ["Cashew Roasted Salted 200g"]


def test_pm_lines_are_left_out():
    out = build([row(1, "Cashew Roasted Salted 200g", 100)], boms=[CASHEW_BOM])
    assert [m["name"] for m in out["materials"]] == ["Cashew W320"]


def test_loss_grosses_up_the_need():
    b = bom(1, "Mix 1kg", [("Almond 27/30", "rm", 0.5, 20)])
    out = build([row(1, "Mix 1kg", 100)], boms=[b])
    assert material(out, "Almond 27/30")["needed_kg"] == pytest.approx(62.5)


def test_a_loss_of_100_percent_is_an_issue_not_a_number():
    b = bom(1, "Mix 1kg", [("Almond 27/30", "rm", 0.5, 100), ("Cashew W320", "rm", 0.5, 0)])
    out = build([row(1, "Mix 1kg", 100)], boms=[b])
    assert [m["name"] for m in out["materials"]] == ["Cashew W320"]
    assert any("Almond 27/30" in i for i in out["fgs"][0]["issues"])


def test_fg_already_in_stock_comes_off_first():
    out = build([row(1, "Cashew Roasted Salted 200g", 100)], boms=[CASHEW_BOM],
                stock_items=[stock("CASHEW ROASTED SALTED 200 GM", 40, "FG")])
    fg = out["fgs"][0]
    assert fg["fg_stock"]["used_kg"] == 40
    assert fg["to_make_kg"] == 60
    assert material(out, "Cashew W320")["needed_kg"] == 60


def test_only_fg_typed_stock_counts_as_fg_stock():
    out = build([row(1, "Cashew Roasted Salted 200g", 100)], boms=[CASHEW_BOM],
                stock_items=[stock("CASHEW ROASTED SALTED 200 GM", 40, "RM")])
    assert out["fgs"][0]["fg_stock"]["used_kg"] == 0
    assert out["fgs"][0]["to_make_kg"] == 100


def test_fg_stock_is_shared_out_largest_pending_first():
    rows = [row(1, "Cashew Roasted Salted 200g", 30, company="CDPL", so="CD-SO/1"),
            row(2, "Cashew Roasted Salted 200g", 60, company="CFPL")]
    out = build(rows, boms=[CASHEW_BOM, {**CASHEW_BOM, "bom_id": 2, "entity": "cdpl"}],
                stock_items=[stock("Cashew Roasted Salted 200g", 70, "FG")])
    used = {f["company"]: f["fg_stock"]["used_kg"] for f in out["fgs"]}
    assert used == {"CFPL": 60, "CDPL": 10}


def test_the_fgs_canonical_sfg_in_stock_comes_off_next():
    sfg = [{"entity": "cfpl", "fg_norm": D.sfg_norm("Cashew Roasted Salted 200g"),
            "sfg_name": "Cashew Roasted Salted Bulk"}]
    out = build([row(1, "Cashew Roasted Salted 200g", 100)], boms=[CASHEW_BOM], sfg_rows=sfg,
                stock_items=[stock("Cashew Roasted Salted 200g", 40, "FG"),
                             stock("CASHEW ROASTED & SALTED BULK", 25, "RM")])
    fg = out["fgs"][0]
    assert fg["sfg"]["name"] == "Cashew Roasted Salted Bulk"
    assert fg["sfg"]["status"] == "mapped"
    assert fg["sfg"]["used_kg"] == 25
    assert fg["to_make_kg"] == 35
    assert material(out, "Cashew W320")["needed_kg"] == 35


def test_sfg_status_says_why_nothing_came_off():
    rows = [row(1, "Cashew Roasted Salted 200g", 10)]
    assert build(rows, boms=[CASHEW_BOM], sfg_rows=None)["fgs"][0]["sfg"]["status"] == "map_unavailable"
    assert build(rows, boms=[CASHEW_BOM], sfg_rows=[])["fgs"][0]["sfg"]["status"] == "not_in_map"
    no_sfg = [{"entity": "cfpl", "fg_norm": D.sfg_norm("Cashew Roasted Salted 200g"), "sfg_name": None}]
    assert build(rows, boms=[CASHEW_BOM], sfg_rows=no_sfg)["fgs"][0]["sfg"]["status"] == "no_sfg"


def test_the_sfg_map_falls_back_to_another_entitys_row():
    sfg = [{"entity": "cdpl", "fg_norm": D.sfg_norm("Cashew Roasted Salted 200g"), "sfg_name": "Cashew RS Bulk"}]
    out = build([row(1, "Cashew Roasted Salted 200g", 10)], boms=[CASHEW_BOM], sfg_rows=sfg)
    assert out["fgs"][0]["sfg"]["name"] == "Cashew RS Bulk"


def test_one_stock_item_is_counted_once_where_it_matches_best():
    # The stock item matches the SFG name exactly and the RM name less well:
    # it covers the SFG and is not also counted as RM stock.
    sfg = [{"entity": "cfpl", "fg_norm": D.sfg_norm("Cashew Roasted Salted 200g"),
            "sfg_name": "Roasted Salted Cashew"}]
    b = bom(1, "Cashew Roasted Salted 200g", [("Cashew Roasted & Salted", "rm", 1.0, 0)])
    out = build([row(1, "Cashew Roasted Salted 200g", 100)], boms=[b], sfg_rows=sfg,
                stock_items=[stock("ROASTED SALTED CASHEW", 30)])
    assert out["fgs"][0]["sfg"]["used_kg"] == 30
    m = material(out, "Cashew Roasted & Salted")
    assert (m["needed_kg"], m["in_stock_kg"], m["to_order_kg"]) == (70, 0, 70)


def test_two_fgs_needing_one_rm_add_up():
    b2 = bom(2, "Cashew Masala 200g", [("Cashew W320", "rm", 0.8, 0)])
    out = build([row(1, "Cashew Roasted Salted 200g", 100), row(2, "Cashew Masala 200g", 50)],
                boms=[CASHEW_BOM, b2], stock_items=[stock("Cashew W320", 120)])
    m = material(out, "Cashew W320")
    assert (m["needed_kg"], m["in_stock_kg"], m["to_order_kg"]) == (140, 120, 20)
    assert sorted(f["need_kg"] for f in m["fgs"]) == [40, 100]


def test_a_pouch_fg_scales_the_bom_per_pack_like_job_cards_do():
    # all_sku.uom 0.2 (a 200 g pouch): the BOM's quantity is per pouch, so
    # 100 kg = 500 pouches x 0.21 kg = 105 kg of cashew.
    b = bom(1, "Cashew Roasted Salted 200g", [("Cashew W320", "rm", 0.21, 0)])
    out = build([row(1, "Cashew Roasted Salted 200g", 500, 0.2)], boms=[b],
                fg_uom={"cashew roasted salted 200g": 0.2})
    assert out["fgs"][0]["bom"]["basis"] == "units"
    assert material(out, "Cashew W320")["needed_kg"] == pytest.approx(105)


def test_a_1kg_or_unknown_pack_scales_the_bom_per_kg():
    b = bom(1, "Cashew Roasted Salted 200g", [("Cashew W320", "rm", 1.05, 0)])
    for uom in ({"cashew roasted salted 200g": 1.0}, {}):
        out = build([row(1, "Cashew Roasted Salted 200g", 100)], boms=[b], fg_uom=uom)
        assert out["fgs"][0]["bom"]["basis"] == "kg"
        assert material(out, "Cashew W320")["needed_kg"] == pytest.approx(105)


def test_rm_sold_as_is_is_rm_demand_without_a_bom():
    out = build([row(1, "Almond 27/30", 50)], line_types={1: "RM"},
                stock_items=[stock("ALMONDS 27-30", 20)])
    fg = out["fgs"][0]
    assert fg["status"] == "rm_direct"
    m = material(out, "Almond 27/30")
    assert (m["needed_kg"], m["in_stock_kg"], m["to_order_kg"]) == (50, 20, 30)
    assert m["fgs"][0]["direct"] is True
    assert out["summary"]["not_costed"] == 0


def test_an_fg_with_no_bom_is_listed_not_dropped():
    out = build([row(1, "Mystery Mix 500g", 100)])
    fg = out["fgs"][0]
    assert fg["status"] == "no_bom"
    assert out["materials"] == []
    assert out["summary"]["not_costed"] == 1
    assert out["summary"]["not_costed_kg"] == 100


def test_an_fg_covered_by_stock_needs_no_bom():
    out = build([row(1, "Mystery Mix 500g", 100)], stock_items=[stock("MYSTERY MIX 500 G", 150, "FG")])
    assert out["fgs"][0]["status"] == "covered"
    assert out["summary"]["not_costed"] == 0


def test_a_bom_with_no_rm_lines_is_not_costed():
    b = bom(1, "Gift Box", [("Box", "pm", 1, 0)])
    out = build([row(1, "Gift Box", 10)], boms=[b])
    assert out["fgs"][0]["status"] == "no_rm_lines"
    assert out["summary"]["not_costed"] == 1


def test_lines_with_no_kg_are_counted_apart():
    rows = [row(1, "Cashew Roasted Salted 200g", 100), row(2, "Cashew Roasted Salted 200g", 7, None, so="CF-SO/2")]
    out = build(rows, boms=[CASHEW_BOM])
    fg = out["fgs"][0]
    assert fg["pending_kg"] == 100
    assert fg["no_kg_lines"] == 1
    assert len(fg["so_lines"]) == 2
    assert any("no kg" in i for i in fg["issues"])
    only_no_kg = build([row(2, "Cashew Roasted Salted 200g", 7, None)], boms=[CASHEW_BOM])
    assert only_no_kg["fgs"][0]["status"] == "no_kg"


def test_the_bom_is_found_by_cosine_and_the_sos_entity_is_preferred():
    boms = [bom(1, "Cashew Roasted & Salted 200g", [("Cashew W320", "rm", 1, 0)], entity="cdpl", version=3),
            bom(2, "Cashew Roasted & Salted 200g", [("Cashew W320", "rm", 1, 0)], entity="cfpl", version=1)]
    out = build([row(1, "CASHEW ROASTED SALTED 200 GM", 10)], boms=boms)
    got = out["fgs"][0]["bom"]
    assert (got["bom_id"], got["score"]) == (2, 1.0)


def test_the_highest_version_wins_within_an_entity():
    boms = [bom(1, "Mix", [("Almond 27/30", "rm", 1, 0)], version=1),
            bom(2, "Mix", [("Almond 27/30", "rm", 1, 0)], version=4)]
    assert build([row(1, "Mix", 10)], boms=boms)["fgs"][0]["bom"]["bom_id"] == 2


def test_stock_at_or_below_zero_is_ignored():
    out = build([row(1, "Cashew Roasted Salted 200g", 100)], boms=[CASHEW_BOM],
                stock_items=[stock("Cashew W320", -5), stock("Cashew W320", 0)])
    assert material(out, "Cashew W320")["in_stock_kg"] == 0


def test_materials_are_sorted_by_to_order_largest_first():
    b = bom(1, "Mix", [("Almond 27/30", "rm", 0.2, 0), ("Cashew W320", "rm", 0.8, 0)])
    out = build([row(1, "Mix", 100)], boms=[b])
    assert [m["name"] for m in out["materials"]] == ["Cashew W320", "Almond 27/30"]


def test_filter_rows_by_company_and_so_type():
    rows = [row(1, "A", 1, company="CFPL"), row(2, "B", 1, company="CDPL"),
            row(3, "C", 1, customer="Candor Foods Pvt Ltd (Internal SO)")]
    assert [r["so_line_id"] for r in D.filter_rows(rows, company="cfpl", so_type="all")] == [1, 3]
    assert [r["so_line_id"] for r in D.filter_rows(rows, company="", so_type="customer")] == [1, 2]
    assert [r["so_line_id"] for r in D.filter_rows(rows, company="", so_type="internal")] == [3]


def test_the_summary_adds_up():
    out = build([row(1, "Cashew Roasted Salted 200g", 100), row(2, "Mystery", 5)], boms=[CASHEW_BOM],
                stock_items=[stock("Cashew Roasted Salted 200g", 10, "FG")])
    s = out["summary"]
    assert (s["fg_articles"], s["so_lines"], s["pending_kg"], s["fg_stock_used_kg"], s["to_make_kg"]) == (2, 2, 105, 10, 95)
    assert (s["materials"], s["materials_to_order"]) == (1, 1)
    assert out["threshold"] == D.name_match.THRESHOLD


def test_the_summary_totals_the_rm_kg():
    # Almond: need 20, 50 in stock -> 0 to order (its spare 30 kg does not
    # lower Cashew's). Cashew: need 80, 30 on order -> 50 to order.
    b = bom(1, "Mix", [("Almond 27/30", "rm", 0.2, 0), ("Cashew W320", "rm", 0.8, 0)])
    out = build([row(1, "Mix", 100)], boms=[b],
                stock_items=[stock("Almond 27/30", 50)], pos=[po("Cashew W320", 30)])
    s = out["summary"]
    assert (s["needed_kg"], s["in_stock_kg"], s["on_order_kg"], s["to_order_kg"]) == (100, 50, 30, 50)


def test_the_summary_totals_are_zero_with_nothing_pending():
    s = build([])["summary"]
    assert (s["needed_kg"], s["in_stock_kg"], s["on_order_kg"], s["to_order_kg"]) == (0, 0, 0, 0)


# ── The chain: FG -> in-house SFG -> RM, linked to the SFG's internal SO ─────
# On RDS (14 Dec 2026) 110 "materials" on the page were items Candor makes
# itself (SFGs, roasted bulk, hamper packs): an FG's BOM names them as a line,
# so they showed as RM to order, while the internal SO for the same SFG brought
# its real RM in as a second, separate demand.
INTERNAL = "Candor Foods Pvt Ltd (Internal SO)"


def types(**by_name):
    return {D.normalise(k.replace("_", " ")): set(v) for k, v in by_name.items()}


BAR = "CCD Bar"
SEMI = "CCD Bar Semi Finished"
BAR_BOM = bom(10, BAR, [(SEMI, "rm", 0.03, 0), ("Wrapper", "pm", 1, 0)])
SEMI_BOM = bom(11, SEMI, [("Almond Tukda", "rm", 0.6, 0), ("Dates Paste", "rm", 0.4, 0)])
CHAIN_TYPES = types(CCD_Bar={"fg"}, CCD_Bar_Semi_Finished={"fg"}, Almond_Tukda={"rm"}, Dates_Paste={"rm"})


def chain(rows, **kw):
    kw.setdefault("boms", [BAR_BOM, SEMI_BOM])
    kw.setdefault("fg_uom", {"ccd bar": 0.03})
    return D.build_demand(rows, stock=list(kw.get("stock_items", ())), boms=kw["boms"], po_lines=[],
                          sfg_rows=[], line_types=kw.get("line_types", {}), fg_uom=kw["fg_uom"],
                          sku_types=kw.get("sku_types", CHAIN_TYPES))


def fg_row(out, name):
    hits = [f for f in out["fgs"] if f["name"] == name]
    assert len(hits) == 1, [f["name"] for f in out["fgs"]]
    return hits[0]


def test_an_sfg_on_the_bom_is_made_in_house_and_costed_through_its_own_bom():
    # 1000 bars of 30 g: 30 kg of semi-finished, per kg 0.6 almond + 0.4 dates.
    out = chain([row(1, BAR, 1000, 0.03)])
    assert SEMI not in [m["name"] for m in out["materials"]]
    assert material(out, "Almond Tukda")["needed_kg"] == pytest.approx(18)
    assert material(out, "Dates Paste")["needed_kg"] == pytest.approx(12)
    semi = fg_row(out, SEMI)
    assert (semi["pending_kg"], semi["to_make_kg"], semi["status"]) == (30, 30, "ok")
    assert any(BAR in i for i in semi["issues"])
    assert material(out, "Almond Tukda")["fgs"][0]["fg_id"] == semi["id"]
    assert any(SEMI in i for i in fg_row(out, BAR)["issues"])


@pytest.mark.parametrize("internal_kg, counted", [(20, 30), (50, 50)])
def test_the_sfgs_internal_so_is_the_same_demand_so_the_larger_counts(internal_kg, counted):
    rows = [row(1, BAR, 1000, 0.03), row(2, SEMI, internal_kg, so="CF-SO/9", customer=INTERNAL)]
    out = chain(rows)
    semi = fg_row(out, SEMI)
    assert semi["pending_kg"] == counted
    assert [l["so_line_id"] for l in semi["so_lines"]] == [2]
    assert any("larger" in i for i in semi["issues"])
    assert material(out, "Almond Tukda")["needed_kg"] == pytest.approx(counted * 0.6)
    # The Pending FG tile still shows what the SOs say; To make counts each kg once.
    assert out["summary"]["pending_kg"] == 30 + internal_kg
    assert out["summary"]["fg_articles"] == 2


def test_a_customer_and_an_internal_so_for_the_same_fg_are_one_demand():
    rows = [row(1, "Cashew Roasted Salted 200g", 100),
            row(2, "Cashew Roasted Salted 200g", 300, so="CF-SO/9", customer=INTERNAL)]
    out = build(rows, boms=[CASHEW_BOM])
    assert out["fgs"][0]["pending_kg"] == 300
    assert material(out, "Cashew W320")["needed_kg"] == 300


def test_the_sfgs_own_stock_comes_off_before_its_rm():
    out = chain([row(1, BAR, 1000, 0.03)], stock_items=[stock("CCD BAR SEMI FINISHED", 10, "RM")])
    semi = fg_row(out, SEMI)
    assert (semi["fg_stock"]["used_kg"], semi["to_make_kg"]) == (10, 20)
    assert material(out, "Almond Tukda")["needed_kg"] == pytest.approx(12)


def test_the_chain_goes_down_every_level():
    # hamper -> 100 g pack -> bulk -> RM
    boms = [bom(1, "Gift Hamper 400g", [("Almonds Salted 100g", "rm", 0.4, 0)]),
            bom(2, "Almonds Salted 100g", [("Almonds Salted Bulk", "rm", 0.1, 0)]),
            bom(3, "Almonds Salted Bulk", [("Almond 27/30", "rm", 1.0, 0)])]
    t = types(Gift_Hamper_400g={"fg"}, Almonds_Salted_100g={"fg"}, Almonds_Salted_Bulk={"sfg"})
    out = chain([row(1, "Gift Hamper 400g", 100, 0.4)], boms=boms, sku_types=t,
                fg_uom={"gift hamper 400g": 0.4, "almonds salted 100g": 0.1})
    # 100 hampers x 0.4 kg = 40 kg of packs = 400 packs x 0.1 kg = 40 kg bulk.
    assert [m["name"] for m in out["materials"]] == ["Almond 27/30"]
    assert material(out, "Almond 27/30")["needed_kg"] == pytest.approx(40)


def test_a_bought_rm_that_happens_to_have_a_bom_stays_rm():
    b = bom(1, "Cashew Masala 200g", [("Cashew 320", "rm", 1.0, 0)])
    grading = bom(2, "Cashew 320", [("Cashew W320 Raw", "rm", 1.0, 0)])
    out = chain([row(1, "Cashew Masala 200g", 100)], boms=[b, grading], fg_uom={},
                sku_types=types(Cashew_Masala_200g={"fg"}, Cashew_320={"rm"}))
    assert material(out, "Cashew 320")["needed_kg"] == 100
    assert "Cashew W320 Raw" not in [m["name"] for m in out["materials"]]


def test_an_rm_typed_item_with_an_internal_so_is_made_in_house():
    # Roasted seeds are typed RM in all_sku, but Candor roasts them: it has a
    # BOM and an internal SO, and that internal SO is the same demand.
    boms = [bom(1, "Seeds Mix 1kg", [("Watermelon Seeds Roasted", "rm", 1.0, 0)]),
            bom(2, "Watermelon Seeds Roasted", [("Raw Watermelon Seeds", "rm", 1.1, 0)])]
    rows = [row(1, "Seeds Mix 1kg", 100), row(2, "Watermelon Seeds Roasted", 60, so="CF-SO/9", customer=INTERNAL)]
    out = chain(rows, boms=boms, fg_uom={}, line_types={2: "rm"},
                sku_types=types(Seeds_Mix_1kg={"fg"}, Watermelon_Seeds_Roasted={"rm"}))
    assert [m["name"] for m in out["materials"]] == ["Raw Watermelon Seeds"]
    assert material(out, "Raw Watermelon Seeds")["needed_kg"] == pytest.approx(110)


def test_an_internal_so_for_a_bought_rm_overlaps_the_fgs_need_for_it():
    rows = [row(1, "Cashew Roasted Salted 200g", 100),
            row(2, "Cashew W320", 60, so="CF-SO/9", customer=INTERNAL)]
    out = build(rows, boms=[CASHEW_BOM], line_types={2: "rm"})
    assert material(out, "Cashew W320")["needed_kg"] == 100
    internal = next(f for f in out["fgs"] if f["status"] == "rm_direct")
    assert internal["to_make_kg"] == 0
    assert any("larger" in i for i in internal["issues"])


def test_a_bom_loop_is_reported_not_followed_forever():
    boms = [bom(1, "Mix A", [("Mix B", "rm", 1.0, 0)]), bom(2, "Mix B", [("Mix A", "rm", 1.0, 0)])]
    out = chain([row(1, "Mix A", 10)], boms=boms, fg_uom={}, sku_types=types(Mix_A={"fg"}, Mix_B={"fg"}))
    assert any("loop" in i for f in out["fgs"] for i in f["issues"])


def test_bom_lines_in_grams_count_as_kg():
    b = {"bom_id": 1, "fg_sku_name": "Namkeen", "entity": "cfpl", "version": 1,
         "lines": [{"material": "Almond Sliced", "item_type": "rm", "qty": 20, "loss_pct": 0, "uom": "gm"}]}
    out = build([row(1, "Namkeen", 100)], boms=[b])
    assert material(out, "Almond Sliced")["needed_kg"] == pytest.approx(2)


def test_a_bom_adding_up_to_far_more_than_the_article_is_flagged():
    b = bom(1, "Gift Hamper 400g", [("Almond 27/30", "rm", 1, 0), ("Cashew W320", "rm", 1, 0)])
    out = build([row(1, "Gift Hamper 400g", 10, 0.4)], boms=[b], fg_uom={"gift hamper 400g": 0.4})
    assert any("per kg" in i for i in out["fgs"][0]["issues"])


def test_without_all_sku_types_nothing_is_exploded_by_type():
    out = D.build_demand([row(1, BAR, 1000, 0.03)], stock=[], boms=[BAR_BOM, SEMI_BOM], po_lines=[],
                         sfg_rows=[], line_types={}, fg_uom={"ccd bar": 0.03})
    assert material(out, SEMI)["needed_kg"] == pytest.approx(30)


def test_rm_a_bom_lists_beside_its_sfg_is_counted_once_through_the_sfg():
    # The bar's BOM names the semi-finished AND the semi's own RM again.
    bar = bom(10, BAR, [(SEMI, "rm", 0.03, 0), ("Almond Tukda", "rm", 0.018, 0),
                        ("Dates Paste", "rm", 0.012, 0), ("Wrapper", "pm", 1, 0)])
    out = chain([row(1, BAR, 1000, 0.03)], boms=[bar, SEMI_BOM])
    assert material(out, "Almond Tukda")["needed_kg"] == pytest.approx(18)
    assert material(out, "Dates Paste")["needed_kg"] == pytest.approx(12)
    issues = fg_row(out, BAR)["issues"]
    assert any(SEMI in i and "Almond Tukda" in i and "Dates Paste" in i for i in issues)
    assert not any("per kg" in i for i in issues)
    assert {r["material"]: r["need_kg"] for r in fg_row(out, BAR)["rm"]}["Almond Tukda"] == 0


PACKS = ("Almonds Salted 100g", "Cashew Salted 100g", "Raisins 100g")
PACK_RM = {"Almonds Salted 100g": "Almond 27/30", "Cashew Salted 100g": "Cashew W320",
           "Raisins 100g": "Indian Raisins"}


def gift_box(qty_per_pack):
    boms = [bom(1, "Gift Box 300g", [(p, "rm", qty_per_pack, 0) for p in PACKS])]
    boms += [bom(2 + i, p, [(PACK_RM[p], "rm", 0.1, 0)]) for i, p in enumerate(PACKS)]
    uom = {"gift box 300g": 0.3, **{p.lower(): 0.1 for p in PACKS}}
    t = types(Gift_Box_300g={"fg"}, **{p.replace(" ", "_"): {"fg"} for p in PACKS})
    return chain([row(1, "Gift Box 300g", 100, 0.3)], boms=boms, fg_uom=uom, sku_types=t)


def test_packs_a_box_gives_in_kg_are_read_as_pack_counts():
    # 3 packs of 100 g in a 300 g box, each entered as "1 kg": as kg the box
    # would weigh 3 kg; as one pack each it weighs what it says.
    out = gift_box(1)
    box = fg_row(out, "Gift Box 300g")
    assert any("pack" in i for i in box["issues"])
    assert not any("per kg" in i for i in box["issues"])
    # 100 boxes -> 100 packs of each -> 10 kg of each pack -> 10 kg of its RM.
    for rm in PACK_RM.values():
        assert material(out, rm)["needed_kg"] == pytest.approx(10)


def test_pack_lines_that_are_not_whole_packs_stay_kg_and_flagged():
    out = gift_box(1.5)
    box = fg_row(out, "Gift Box 300g")
    assert any("per kg" in i for i in box["issues"])
    assert material(out, "Almond 27/30")["needed_kg"] == pytest.approx(150)


def test_pack_counts_that_leave_the_article_far_lighter_are_not_used():
    # A per-kg assortment of 8 kinds of 33 g stuffed dates, each entered as
    # 1 kg: as pieces it would weigh 0.26 kg per kg, no better than 8 kg, so
    # the lines stay kg and the BOM is flagged.
    kinds = [f"Stuffed Date {i}" for i in range(8)]
    boms = [bom(1, "Date Assortment", [(k, "rm", 1, 0) for k in kinds])]
    boms += [bom(2 + i, k, [("Medjoul Dates", "rm", 0.033, 0)]) for i, k in enumerate(kinds)]
    t = types(Date_Assortment={"fg"}, **{k.replace(" ", "_"): {"fg"} for k in kinds})
    out = chain([row(1, "Date Assortment", 10)], boms=boms, fg_uom={k.lower(): 0.033 for k in kinds}, sku_types=t)
    issues = fg_row(out, "Date Assortment")["issues"]
    assert not any("pack counts" in i for i in issues)
    assert any("per kg" in i for i in issues)
    assert material(out, "Medjoul Dates")["needed_kg"] == pytest.approx(80)
