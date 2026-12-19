"""Material In site scope: a receiving-desk user's own warehouses' POs first.

Applies to a user who is not an admin, has warehouses in their access
(auth_user.allowed_warehouses), and does not hold the purchase_manager role.
Material In lists every warehouse's POs, the user's own first (`all_sites`,
2026-12-02), and the user can open, receive into, print and send the
intimation of any of them (19 Dec 2026: no more "View only" for another
warehouse's PO). The other PO lists (PO Upload, purchase view / export /
summary) still leave out another warehouse's POs. A PO's site is the
Warehouse its inward is booked to, else the plant its consignee address names
(consignee_site.po_site_key, 2026-12-03). A PO for no warehouse (nothing booked
and no plant code at the start of its address, or booked to a cold store)
counts as theirs: it is no one warehouse's, and every PO uploaded before the
Consignee Address column has no address.

Admins, the purchase team (who upload every site's POs) and users with no
warehouse lock see every PO, as before. Sites compare as sites: a grant 'W-202'
covers an address opening 'W-202(A)'.

The purchase team is told by role, not by the purchase.po.create permission:
on RDS (2026-10-22) store_head still holds PO create/edit/delete, and a
purchase manager locked to W202 + A185 must still see A68's POs in PO Upload.
"""

from __future__ import annotations

from app.core.sites import scope_keys, warehouse_sites
from app.core.warehouse_scope import user_has_warehouse
from app.modules.purchase.services.consignee_site import po_site_key

PURCHASE_TEAM_ROLE = "purchase_manager"


async def hidden_sites_for(pool, user) -> list[str]:
    """Site keys of the warehouses outside `user`'s access; [] for none.
    Takes a connection only for the role check, when it is needed."""
    if user.is_admin or not user.allowed_warehouses:
        return []
    async with pool.acquire() as conn:
        if await conn.fetchval(
            "SELECT 1 FROM auth_role WHERE role_id = ANY($1::int[]) AND role_name = $2",
            list(user.role_ids or []), PURCHASE_TEAM_ROLE,
        ):
            return []
    return scope_keys([
        site for site in warehouse_sites()
        if not user_has_warehouse(user.allowed_warehouses, site)
    ])


def po_hidden(warehouse: str | None, address: str | None, hidden: list[str]) -> bool:
    """True when the PO -- booked to `warehouse`, addressed to `address` -- is
    for one of the `hidden` sites."""
    key = po_site_key(warehouse, address)
    return bool(key) and key in hidden


def row_hidden(row, hidden: list[str]) -> bool:
    """po_hidden for a po_header row (a DB without the warehouse column: none)."""
    warehouse = row["warehouse"] if "warehouse" in row.keys() else None
    return po_hidden(warehouse, row["consignee_address"], hidden)
