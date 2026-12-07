# Material In → Stock Take on Save (design)

Date: 7 Dec 2026. Size: small change: one new table, one backend service run inside the
Material In box saves, and the Save toast.

Revised 7 Dec after the user's reply: "the saving of the receiving boxes in material in
should be the main process, the stock take updation should be done simultaneously". So
the Stock Take update runs on the server inside the same Save, right after the boxes are
stored, and never holds up or undoes the box save. There is no separate call from the
page.

## Why

Stores enter received boxes in Material In. Today the same stock has to be posted again
in Stock Take by hand, or Stock Take doesn't show it until the next physical count.
Saving the receipt should put it straight into Stock Take, at the store it came into.

## Goals

- Clicking **Save Receiving Data** adds the boxes received since the last Save to Stock
  Take as **one entry per item per Save**, holding the total boxes and the total kg.
- The stock goes to the PO's warehouse:

  | Material In warehouse | Stock Take warehouse · floor |
  |---|---|
  | W202 | W202 · Store |
  | A185 | A185 · A185 Stores |
  | Savla D-39 | D39 · Savla |
  | Savla D-514 | D514 · Savla |
  | Savla Bond | D514 · Savla Bond |
  | Rishi / Eskimo / PM Cold Storage | Rishi · Rishi / Eskimo · Eskimo / PM COLD · PM Cold |
  | A101, A68, F53, Unazo, Supreme | the location itself (for example F53 · F53) |

  The user chose this: only W202 and A185 have a store floor, and every other location is
  updated directly. The cold-store places are the ones the daily cold storage report
  already loads into.

- When a saved box changes or is deleted after it was added, the next Save corrects
  Stock Take.

## Non-goals and anti-goals

- **No entry per box (anti-goal).** The user said not to make box-wise adjustments.
- A label's own print or Update button, and the desktop station, still save boxes one at
  a time, and they don't post to Stock Take themselves. Their boxes go in at the next
  full Save on that PO.
- Material In's own inventory record (`inventory_batch`, one per weighed box) is not
  changed.
- Nothing already received before go-live is posted (see below).

## Constraints

- A Stock Take posting (`stocktake_transactions`) is final: no edits and no deletes. It
  needs `units > 0` and `qty_kg > 0`. A change is therefore posted as a subtraction of
  what went in plus an addition of what is there now, never as an edit.
- Each posting also updates that day's adjustment row in `new_stock_entries`
  (`write_back_entry`, same database transaction). Stock Take shows a place's latest
  count plus the postings made on or after that count's day.
- Boxes copied from IMS (`client_key` 'ims:…') are skipped: their stock came into Stock
  Take with the stock take itself.
- The live database is RDS. The user runs the migration; Claude does not.

## Approaches

1. **Chosen: inside the Save's box requests, after the boxes are stored.** Save sends
   the boxes in two requests that run side by side: `PUT /{txn}/boxes` for boxes already
   on the PO and `POST /{txn}/boxes` for new ones. Each request first saves its boxes and
   commits them, exactly as today. In the same request it then brings Stock Take up to
   date for the PO: it compares the PO's boxes with what is already posted and posts the
   difference, grouped by item, in a transaction of its own. If that step fails, it is
   logged and the request still returns the saved boxes. The boxes stay saved, and the
   next Save posts whatever is missing.
2. A separate request from the page after Save (the first version of this design):
   dropped. The user wants the box save to be the main process, with Stock Take updated
   at the same time, not as a later step.
3. Posting from the one-box requests (`POST`/`PUT /{txn}/box`, used by label printing)
   and from the desktop station (`/box-batch`): rejected. They save one box at a time,
   which would make one entry per box.
4. A database trigger on `po_box`: rejected, because it fires once per box and would
   tie the box save to Stock Take.

## Design

**Migration 147** (`app/db/147_po_box_stock_take.sql`):

- `po_box_stock_take`: one row per box that is in Stock Take now. Columns: `box_id`
  (PK), `transaction_no`, `item_name`, `warehouse`, `location`, `qty_kg` (what was
  posted for it), `updated_at`. This is how the server knows what it has already posted.
- `po_stock_take_start`: one row holding the time the migration ran. Only boxes created
  after it are posted, so old POs never flood Stock Take when someone saves them again.

**Service** (`app/modules/purchase/services/stock_take_sync.py`): `sync_po(conn, tx,
actor)`, in one database transaction, with the PO's `po_header` row locked so two Saves
can't post the same box:

1. **What should be in Stock Take.** The PO's boxes created after the start time, with
   `net_weight > 0`, not IMS copies. Each box gives (item = its PO line's `sku_name`,
   place = the mapping above, kg).
2. **What is in Stock Take now.** The PO's rows in `po_box_stock_take`.
3. **Compare box by box:**
   - new box → add it;
   - kg, item or place changed → take out the old values, add the new ones;
   - box deleted, or its weight cleared → take it out.
4. **Group by item and place.** Each group gets at most one ADDITION (units = number of
   boxes, kg = their total) and one SUBTRACTION. In the usual case, when only new boxes
   were entered, that is exactly one ADDITION per item. Each posting goes through
   `transactions_service.create_transaction`:
   - reason: "Material In <PO no.>";
   - stock type: Fresh Stock;
   - type, group and sub-group: from `all_sku` by item name, left blank if the item
     isn't there;
   - created by: the user who saved.
5. Update `po_box_stock_take` to match.

The place comes from the PO, not from the user's Stock Take floor access. Stores staff
book to their PO's warehouse, as Material In already allows. If a PO has no warehouse, or
one not in the mapping, nothing is posted and the reply says why.

**Where it runs:** at the end of `stores_update_boxes` (`PUT /{txn}/boxes`) and
`stores_add_boxes` (`POST /{txn}/boxes`), after their box transaction has committed,
with no new endpoint and no new permission. The two requests of one Save can both reach
this step. The PO row lock and `po_box_stock_take` make sure a box is posted once:
whichever request runs second only posts what the first did not. Each request reports
what it posted in an optional `stock_take` field on its reply. That field lists the
postings (item, place, operation, boxes, kg, Stock Take code), or the reason nothing was
posted, or the error.

Label printing's save-then-print uses the same two requests, so it updates Stock Take
too. Boxes saved one at a time, by a label's own print or Update or by the desktop
station, go in at the next full Save.

**Frontend** (`_InwardEntry.tsx`, `lib/purchase-receive.ts`, `lib/stock-take-sync.ts`): the Save toast adds what the two replies
report.

- Success: "Receiving data saved successfully. Stock Take: +40 boxes, 812.4 kg at
  W202 · Store".
- If Stock Take failed: "Receiving data saved. Stock Take was not updated: … Save again
  to retry."

No new call is made.

## Known edges, accepted

- If a cold storage report dated D already lists a lot received on D, that lot shows
  twice until the next report replaces the count.
- Anyone who now adds inward stock in Stock Take by hand must stop, or it is counted twice.

## Tests

- Unit tests (fake connection), each with its expected postings:
  - the mapping for every site;
  - new boxes, one ADDITION per item;
  - a weight change;
  - an item or warehouse change;
  - a deleted box;
  - an unweighed box;
  - an IMS copy;
  - a box created before go-live;
  - no warehouse set;
  - a second call that posts nothing.
- One real-Postgres run on the throwaway database: the migration, a sync, a re-sync, and
  a correction.
- Frontend: the toast text, and a type check.

## Deploy order

1. Run migration 147 on RDS.
2. Deploy the backend.
3. Deploy the frontend.

Before migration 147 is applied, the new step finds no table and posts nothing, and box
saving works as today. The frontend can go in either order, because an older backend
simply sends no `stock_take` field.

## Left to the builder

Where code lives, names, and the exact toast wording.
