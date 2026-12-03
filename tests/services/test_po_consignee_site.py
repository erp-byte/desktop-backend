"""Material In's site section: a PO's site is the Warehouse its inward is booked
to; until one is saved, the plant read off the start of its consignee address.
The list's section filter partitions on it."""
import pytest

from app.modules.purchase.services import consignee_site as cs
from app.modules.purchase.services import po_query

# The addresses in the Oct 2026 PO Book (22102026POBOOK.xlsx).
W202 = ("W-202(A), MIDC,, TTC Industrial Area, Khairne,, Navi Mumbai - 400710, "
        "FSSAI NO. 10016022005363, FSSAI NO. 11521998000014, E-Mail : contact@candorfoods.in")
A185 = ("A-185 , MIDC TTC Industrial Area,, Khairane, Thane Belapur Road,, "
        "Navi Mumbai 400709, FSSAI NO. 10016022005363, FSSAI NO. 11521998000014")
A68 = ("A-68 , Plot No-68,, Ground Floor TTC Industrial Area,, MIDC Mahape,, "
       "Navi Mumbai, Thane, Maharashtra")
W202_PLOT = "Plot No. W202A, TTC Industrial Area,, Khairne MIDC,  400710"


@pytest.mark.parametrize("address,site", [
    (W202, "W202"), (A185, "A185"), (A68, "A68"), (W202_PLOT, "W202"),
    ("  w 202, somewhere", "W202"),
])
def test_plant_code_at_the_start_names_the_site(address, site):
    assert cs.consignee_site(address) == site


@pytest.mark.parametrize("address", [
    None, "", "Plot 12, MIDC Turbhe", "Shop No 5, Vashi",
    "Z-999, nowhere",            # letter + number, but no such site
    "MIDC, A-185",               # the code has to open the address
])
def test_no_site(address):
    assert cs.consignee_site(address) is None


def test_sql_uses_the_same_pattern():
    # Verified against RDS Postgres 17: the four real forms give W202 / A185 /
    # A68 / W202, and the non-plant addresses give NULL.
    assert f"'{cs._PATTERN}', 'i'" in cs.CONSIGNEE_SITE_KEY_SQL
    assert "${" not in cs.CONSIGNEE_SITE_KEY_SQL     # build_where's placeholder


# ── The PO's site: the inward's Warehouse first ────────────────────────────

@pytest.mark.parametrize("warehouse,address,site", [
    ("Eskimo", W202, "Eskimo"),            # booked to Eskimo, though addressed to W202
    ("eskimo cold", W202, "Eskimo"),       # any spelling of the site
    ("A-185", W202, "A185"),
    ("Savla D-34", None, "Savla D-39"),
    (None, W202, "W202"),                  # nothing booked yet: the address
    ("  ", A185, "A185"),
    ("", "Savla Foods & Cold Storage Pvt Ltd, D39", None),
    (None, None, None),
])
def test_the_po_site_is_the_inward_warehouse_then_the_address(warehouse, address, site):
    assert cs.po_site(warehouse, address) == site


def test_a_warehouse_the_site_table_does_not_know_is_shown_as_typed():
    assert cs.po_site(" Godown 3 ", W202) == "Godown 3"


@pytest.mark.parametrize("warehouse,address,key", [
    ("Eskimo", W202, "ESKIMO"), ("W-202", A185, "W202"), (None, A185, "A185"),
    ("", A185, "A185"), (None, "Plot 12, MIDC", None),
])
def test_the_po_site_key(warehouse, address, key):
    assert cs.po_site_key(warehouse, address) == key


def test_the_po_site_sql_reads_the_warehouse_then_the_address():
    sql = cs.PO_SITE_KEY_SQL
    assert sql.startswith("COALESCE(NULLIF(") and "warehouse" in sql
    assert cs.CONSIGNEE_SITE_KEY_SQL in sql
    assert "${" not in sql
    aliased = cs.po_site_key_sql("h")
    assert "h.warehouse" in aliased and "h.consignee_address" in aliased
    assert "(warehouse" not in aliased and "(consignee_address" not in aliased


def _where(**filters):
    return po_query.build_where(filters=filters, include_deleted=False, entity_scope=None)


def test_site_section_matches_the_sites_and_skips_completed():
    where, params = _where(section="site", site="W202,A185")
    assert f"COALESCE({cs.PO_SITE_KEY_SQL} = ANY($1::text[]), FALSE)" in where
    assert f"NOT ({po_query._COMPLETE_PREDICATE})" in where
    assert "W202" in params[0] and "A185" in params[0]


def test_site_filter_takes_every_spelling_of_a_site():
    _, params = _where(section="site", site="Warehouse A185")
    assert "A185" in params[0]


def test_site_section_without_sites_is_empty():
    where, _ = _where(section="site", site="")
    assert "FALSE" in where.split(" AND ")


def test_pending_leaves_the_sites_out():
    where, params = _where(section="pending", site="W202")
    assert f"NOT COALESCE({cs.PO_SITE_KEY_SQL} = ANY($1::text[]), FALSE)" in where
    assert f"NOT ({po_query._COMPLETE_PREDICATE})" in where
    assert "po_date" not in where


def test_completed_is_every_wholly_received_po():
    """Fully or extra received (both need every line in), with a box behind it;
    a PO only partly received stays in its Site / Pending section."""
    where, params = _where(section="completed", site="W202")
    assert cs.CONSIGNEE_SITE_KEY_SQL not in where and "warehouse" not in where
    assert f"({po_query._COMPLETE_PREDICATE})" in where and "NOT (" not in where
    assert "'fully received', 'extra received'" in po_query._COMPLETE_PREDICATE
    assert "EXISTS (SELECT 1 FROM po_box" in po_query._COMPLETE_PREDICATE
    assert params == []


def test_last_received_at_is_a_sort_key():
    assert po_query.parse_sort("last_received_at:desc") == ("last_received_at", "DESC")
    sql = po_query.list_page_sql("TRUE", "last_received_at", "DESC", 0)
    assert "MAX(b.created_at)" in sql and "AS last_received_at" in sql
    assert "ORDER BY last_received_at DESC NULLS LAST, transaction_no" in sql
    assert "LIMIT $1 OFFSET $2" in sql


def test_first_received_at_is_a_sort_key():
    """The inward date: when the PO's first box was entered."""
    assert po_query.parse_sort("first_received_at:asc") == ("first_received_at", "ASC")
    sql = po_query.list_page_sql("TRUE", "first_received_at", "ASC", 0)
    assert "MIN(b.created_at)" in sql and "AS first_received_at" in sql
    assert "ORDER BY first_received_at ASC NULLS LAST, transaction_no" in sql


def test_list_item_keeps_the_status_and_receipt_time():
    """The list's response model must carry them: Material In tags each row
    with the status, and it once silently dropped it."""
    from datetime import datetime, timezone
    from app.modules.purchase.schemas.po_api import PoListItem
    from tests.services.test_po_consignee_address_endpoints import _row
    item = PoListItem(**po_query.header_row_to_listitem(_row(
        status="partially received",
        last_received_at=datetime(2026, 11, 25, 9, 30, tzinfo=timezone.utc))))
    assert item.status == "partially received"
    assert item.last_received_at == "2026-11-25T09:30:00Z"


def test_older_client_date_partition_still_works():
    where, params = _where(section="pending", today_date="2026-10-22")
    assert "po_date IS DISTINCT FROM $1" in where
    where, _ = _where(section="today", today_date="2026-10-22")
    assert "po_date = $1" in where


def test_bad_section_is_rejected():
    with pytest.raises(Exception):
        _where(section="tomorrow")


def test_list_item_carries_the_site():
    from tests.services.test_po_consignee_address_endpoints import _row
    item = po_query.header_row_to_listitem(_row(consignee_address=A68))
    assert item["consignee_site"] == "A68" and item["site"] == "A68"


def test_list_item_site_is_the_inward_warehouse():
    from app.modules.purchase.schemas.po_api import PoListItem
    from tests.services.test_po_consignee_address_endpoints import _row
    item = po_query.header_row_to_listitem(_row(consignee_address=W202, warehouse="Eskimo"))
    assert item["site"] == "Eskimo"
    assert item["consignee_site"] == "W202"             # what the address says, still
    assert PoListItem(**item).site == "Eskimo"


def test_list_item_tolerates_a_db_without_the_warehouse_column():
    from tests.services.test_po_consignee_address_endpoints import _row
    assert po_query.header_row_to_listitem(_row(consignee_address=A185))["site"] == "A185"
