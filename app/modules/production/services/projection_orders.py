"""Process orders made against a projection, and Link SO.

A projection (app/modules/projections, migration 166) is what a customer is
expected to buy: customer, article, kg, value. SO Creation can make a process
order against one before the customer's SO exists (design:
docs/superpowers/specs/2026-12-30-projection-process-orders-design.md):

* the order is an ordinary process order whose line carries `projection_id`
  and no SO rows (migration 167). Its kg comes off the projection: a
  projection's ordered kg is the planned kg of its lines whose plan isn't
  cancelled, and no more than the projection's kg can be ordered;
* while the line has no SO it is "waiting": its job cards print no box QR
  labels or carton stickers, and its Packing card neither opens batches nor
  takes boxes (waiting_refusal_for_card);
* Link SO moves the line's kg onto real SO rows, filling the ticked rows in
  turn, each up to what it has pending. What doesn't fit stays unlinked, to
  link later. What the line holds on each row is recorded in
  plan_line_so_link: a normal line holds its whole qty on its SO rows and
  nothing records it per line (so_reservation), but a projection line can be
  partly linked;
* a qty change on a projection line moves only what it has linked, and never
  the customer's SO quantity (so_reservation hands projection lines here);
* a projection order is never folded into another line's chain.

Every write must run inside the caller's transaction.
"""
from __future__ import annotations

from typing import Any

from app.modules.production.services import so_reservation

_STEP = 0.0005  # below one NUMERIC(12,3) step

WAIT_MESSAGE = ("This order was made against a projection. Link it to an SO on SO Creation "
                "before printing stickers.")


class ProjectionOverOrder(so_reservation.OverAllocation):
    """More kg than the projection has left to order."""


class ProjectionRefusal(Exception):
    """A refusal the router answers with HTTP `status` and as_detail()."""

    def __init__(self, status: int, error: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message
        self.details = details

    def as_detail(self) -> dict:
        return {"error": self.error, "message": self.message, **self.details}


def _f(v) -> float:
    return float(v or 0)


def split_link(unlinked_kg, unlinked_units, rows: list) -> list[tuple[int, float, float]]:
    """What each ticked SO row takes of a line's unlinked kg and pcs.

    `rows` = [(so_fulfillment_id, pending_kg, pending_units)] in the order the
    user ticked them; pending_units None = no limit (a row with no ordered pcs).
    Kg fills each row up to its pending kg, in turn; pcs go with the kg in
    proportion, each capped at the row's pending pcs, and the part that takes
    the last of the kg takes the pcs left. Rows that would take nothing are
    left out. Returns [(so_fulfillment_id, kg, pcs)]."""
    total_kg = round(max(0.0, _f(unlinked_kg)), 3)
    total_u = round(max(0.0, _f(unlinked_units)), 3)
    left_kg, left_u = total_kg, total_u
    out: list[tuple[int, float, float]] = []
    for fid, pend_kg, pend_u in rows:
        if left_kg < _STEP:
            break
        k = round(min(left_kg, max(0.0, _f(pend_kg))), 3)
        if k < _STEP:
            continue
        last = round(left_kg - k, 3) < _STEP
        u = left_u if last else round(total_u * k / total_kg, 3)
        u = min(u, left_u)
        if pend_u is not None:
            u = min(u, max(0.0, round(float(pend_u), 3)))
        u = round(max(0.0, u), 3)
        out.append((int(fid), k, u))
        left_kg = round(left_kg - k, 3)
        left_u = round(left_u - u, 3)
    return out


def trim_links(links: dict, *, new_kg, new_units) -> dict[int, tuple[float, float]]:
    """What each link row gives back so the links fit the line's new qty.

    `links` = {so_fulfillment_id: (kg, pcs)} the line holds. Only what goes
    below the linked total comes off (a cut comes off the unlinked part first),
    in proportion to what each row holds; kg and pcs apart. Returns
    {so_fulfillment_id: (kg, pcs)} to give back."""
    linked_kg = sum(_f(k) for k, _ in links.values())
    linked_u = sum(_f(u) for _, u in links.values())
    by_kg = so_reservation.split_release(max(0.0, linked_kg - _f(new_kg)),
                                         {f: _f(k) for f, (k, _) in links.items()})
    by_u = so_reservation.split_release(max(0.0, linked_u - _f(new_units)),
                                        {f: _f(u) for f, (_, u) in links.items()})
    return {f: (by_kg.get(f, 0.0), by_u.get(f, 0.0))
            for f in links if f in by_kg or f in by_u}
