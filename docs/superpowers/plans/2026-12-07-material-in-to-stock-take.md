# Material In → Stock Take on Save Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When Material In's Save stores boxes, the same request posts them to Stock
Take: one entry per item per place, with the total boxes and kg.

**Architecture:** A new service `stock_take_sync` compares a PO's boxes with what is
already posted (table `po_box_stock_take`, migration 147). It posts the difference
through `transactions_service.create_transaction`. `PUT /{txn}/boxes` and
`POST /{txn}/boxes` call it after their box transaction commits. Any failure is caught,
so the box save always succeeds. The reply carries an optional `stock_take` field, which
the Save toast shows.

**Tech Stack:** FastAPI + asyncpg (backend), Next.js/TypeScript (frontend), pytest,
`node` for the frontend unit test.

**Spec:** `backend/docs/superpowers/specs/2026-12-07-material-in-to-stock-take-design.md`

## Global Constraints

- Place mapping:
  - W202 → (W202, Store); A185 → (A185, A185 Stores)
  - Savla D-39 → (D39, Savla); Savla D-514 → (D514, Savla); Savla Bond → (D514, Savla Bond)
  - Rishi → (RISHI, Rishi); Eskimo → (ESKIMO, Eskimo); PM Cold Storage → (PM COLD, PM Cold)
  - any other warehouse- or cold-kind site → (its key, its canonical name)
  - 'Cold Storage', unknown or blank → none
- Ledger rules: `units > 0`, `qty_kg > 0`, stock type 'Fresh Stock', reason
  "Material In <po_number or transaction_no>".
- Only boxes with `created_at >= po_stock_take_start.started_at`, `net_weight > 0`, and
  `client_key` not starting 'ims:' are posted.
- Box saving never fails or rolls back because of Stock Take.
- Commit only the files named here. The first-print WIP in `_InwardEntry.tsx` and
  `lib/po.ts` stays out.

## Review Focus

1. Both requests of one Save sync at once → no box posted twice (row lock on
   `po_header`). Test: run two `sync_po` calls concurrently and expect one ADDITION.
2. The PO's warehouse changes after its boxes were posted → subtract at the old place and
   add at the new one. Test in Task 1 (plan) and Task 2 (pg).
3. Migration 147 not applied → box save works, `stock_take` = {"skipped": "not_set_up"}.
   Test in Task 2.
4. A box saved before go-live (or an IMS copy) is never posted. Test in Task 2.
5. Blank or unknown warehouse → nothing posted, reason reported. Test in Task 2.

---

### Task 1: Place mapping and posting plan (pure)

**Files:**
- Create: `app/modules/purchase/services/stock_take_sync.py`
- Create: `app/db/147_po_box_stock_take.sql`
- Test: `tests/services/test_po_stock_take_sync.py`

**Interfaces:**
- Produces:
  - `stock_take_place(warehouse: str | None) -> tuple[str, str] | None`
  - `place_label(warehouse: str, location: str) -> str`, for example 'W202 · Store',
    'Savla D-39 · Savla', 'F53'
  - `@dataclass(frozen=True) BoxState(item_name, material_type, item_category,
    item_subcategory, warehouse, location, qty_kg: Decimal)`
  - `@dataclass Posting(operation, item_name, material_type, item_category,
    item_subcategory, warehouse, location, units: int, qty_kg: Decimal,
    box_ids: list[str])`
  - `plan_postings(want: dict[str, BoxState], have: dict[str, BoxState]) ->
    list[Posting]`

`plan_postings` does the following:
- New box → add it. Box gone → subtract it.
- Any field changed → subtract the old state and add the new one.
- Group by (operation, item, warehouse, location). SUBTRACTIONs come first, then
  ADDITIONs, sorted by item.

- [ ] Step 1: write the tests.
  - `stock_take_place`: one test for every row of the mapping, plus 'W-202', None, '',
    'Cold Storage' and 'Nowhere'.
  - `place_label`: the three examples above.
  - `plan_postings`:
    - three new boxes of one item → one ADDITION, units 3, kg = sum;
    - two items → two ADDITIONs;
    - unchanged → [];
    - weight change → SUB(old) + ADD(new);
    - place change → SUB at the old place + ADD at the new;
    - deleted → SUB;
    - mixed new and deleted in one group → one SUB + one ADD.
- [ ] Step 2: run them and watch them fail (the module is missing).
- [ ] Step 3: implement. The migration creates:
  - `po_box_stock_take`: `box_id` PK, `transaction_no`, `item_name`, `material_type`,
    `item_category`, `item_subcategory`, `warehouse`, `location`,
    `qty_kg > 0`, `txn_id` BIGINT, `updated_at`; indexed on `transaction_no`;
  - `po_stock_take_start`: a one-row table with `started_at` default now(), seeded.
- [ ] Step 4: run them and watch them pass.

### Task 2: sync_po against the database, hooked into the box saves

**Files:**
- Modify: `app/modules/purchase/services/stock_take_sync.py`
- Modify: `app/modules/purchase/router.py` (`stores_update_boxes` ~1190,
  `stores_add_boxes` ~1519)
- Modify: `app/modules/purchase/schemas/header.py` (`POHeaderOut.stock_take: dict |
  None = None`)
- Test: `tests/services/test_po_stock_take_sync_pg.py`. It needs `PO_TEST_PG_URL`, and
  copies the schema of `test_po_one_box_pg.py`. `transactions_service.create_transaction`
  is replaced by a recorder.

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `async sync_po(conn, transaction_no: str, *, actor: str, actor_user_id) -> dict`
  - `async sync_after_save(pool, transaction_no: str, user) -> dict`

`sync_after_save` never raises. It returns one of:
- `{"postings": [{operation, item_name, place, units, qty_kg, txn_code}]}`
- `{"skipped": "not_set_up" | "no_warehouse" | "unknown_warehouse", "warehouse": ...}`
- `{"error": str}`

What `sync_po` does:
- It opens its own transaction and locks `po_header ... FOR UPDATE`.
- Item name: `UPPER(BTRIM(COALESCE(NULLIF(sku_name,''), particulars)))`.
- Classification: `po_line.item_type` / `item_category` / `sub_category`, `''` if null.
- It calls `create_transaction` with `{item_name, material_type, item_category,
  item_subcategory, stock_type: 'Fresh Stock', units, qty_kg, operation, reason}`.
- It then upserts or deletes the `po_box_stock_take` rows.

- [ ] Step 1: write the pg tests:
  - a Save of three boxes → one ADDITION at (W202, Store), units 3, kg 28.5, reason
    "Material In PO-1", and three link rows;
  - a second sync → no postings;
  - a weight edit through `stores_update_boxes` → SUB + ADD;
  - the PO's warehouse set to 'Savla Bond' → SUB at (W202, Store) + ADD at
    (D514, Savla Bond);
  - a box older than the start → not posted;
  - an IMS copy → not posted;
  - an unweighed box → not posted;
  - warehouse NULL → skipped no_warehouse;
  - without migration 147 → skipped not_set_up, and the boxes are saved;
  - `create_transaction` raising → `{"error"}`, the boxes are saved, no link rows;
  - two concurrent `sync_po` → one ADDITION.
- [ ] Step 2: watch them fail.
- [ ] Step 3: implement, and hook it into both endpoints: `POHeaderOut(**details[0],
  stock_take=await stock_take_sync.sync_after_save(pool, transaction_no, user))`.
- [ ] Step 4: run the new tests, `test_po_one_box_pg.py`, `test_po_box_batch_pg.py`
  (on the throwaway Postgres) and the full suite (baseline: the 2 known
  `test_sku_lookup_permission` failures).

### Task 3: Save toast

**Files:**
- Create: `src/lib/stock-take-sync.ts` and `src/lib/stock-take-sync.test.ts`. These are
  in lib rather than the page folder, because `purchase-receive.ts` needs the type too.
- Modify: `src/lib/purchase-receive.ts` (`PurchasePoDetail.stock_take?:
  StockTakeSync | null`, plus the type)
- Modify: `_InwardEntry.tsx`:
  - `runFullSave` returns the `stock_take` of both replies;
  - `handleSave` adds the note to its toast;
  - its first-print hunks are left alone.

**Interfaces:**
- Produces: `stockTakeNote(results: (StockTakeSync | null | undefined)[]): { text:
  string; failed: boolean } | null`

The note text:
- Additions, summed by place: "Stock Take: +40 boxes, 812.4 kg at W202 · Store".
- Subtractions: "−2 boxes, 41 kg at …".
- Error: "Stock Take was not updated: <error>. Save again to retry." (failed: true).
- `no_warehouse` / `unknown_warehouse`: "Stock Take was not updated: set the warehouse
  first." (failed: true).
- `not_set_up` or nothing posted → null.

- [ ] Step 1: write the node test with these cases.
- [ ] Step 2: watch it fail.
- [ ] Step 3: implement it, and wire it into `handleSave`. The toast is "ok" with the
  note appended, or "err" when `failed`, since the boxes are saved either way.
- [ ] Step 4: run the node test and `npx tsc --noEmit -p .`.
