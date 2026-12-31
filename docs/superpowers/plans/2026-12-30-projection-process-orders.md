# Process orders against Projections, and Link SO — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let SO Creation make process orders against a customer projection, hold every sticker (and the Packing card) until Link SO moves the order's kg onto real SO rows.

**Architecture:** A projection order is an ordinary process order whose line carries `projection_id`; what it holds on SO rows after Link SO is recorded per row in a new `plan_line_so_link` table. One backend service (`projection_orders.py`) owns the projection-line rules: create checks, Link SO, qty changes / cancel, the sticker gate. `so_reservation` hands projection lines to it. The frontend feeds projections into the existing plan builder as rows with a negative id.

**Tech Stack:** FastAPI + asyncpg (backend), Next.js 16 / React (frontend), pytest with fake connections, vitest.

**Spec:** [docs/superpowers/specs/2026-12-30-projection-process-orders-design.md](../specs/2026-12-30-projection-process-orders-design.md)

## Global Constraints

- Migration **167** is a startup migration: listed last in `app/db/startup_migrations.py` `STARTUP_MIGRATIONS`, no BEGIN / COMMIT, safe to run twice.
- Never run the full backend suite and never touch RDS: `.venv/Scripts/python.exe -m pytest <files> -q -p no:cacheprovider` on named files only.
- 409 body for every held sticker / Packing action, exactly: `{"error": "projection_not_linked", "message": "This order was made against a projection. Link it to an SO on SO Creation before printing stickers.", "projection_id": <id>}`.
- A projection order never folds with another line, before or after linking; it may join a merged process run only once linked.
- A projection line never changes an SO's ordered qty (`so_line` writeback skipped).
- Article match is `lower(btrim(a)) = lower(btrim(b))` everywhere.
- Kg / pcs rounded to 3 decimals; `0.0005` is "nothing" (as `so_reservation._STEP`).
- Permissions: list / candidates / BOM = `production.plans` view; create and Link SO = `production.plans` create. No new role.
- Commit per task on `local/main` in each repo; do not push; don't stage the untracked files that other sessions left.
- Frontend projection rows use `fulfillment_id = -projection_id`.

## Review Focus

1. **Two people Link SO on one line at once.** Both lock the line `FOR UPDATE` before reading links, so the second sees the first's links and fills only what's left. Test: `test_link_so_reads_links_after_locking_the_line` (Task 3).
2. **A projection line cut below its linked kg** (job card qty edit, Plan Detail, amendment). It must give back exactly the excess, spread across the link rows, and never touch `so_line`. Tests in Task 4.
3. **Cancel or delete of a partly linked order.** It gives back exactly the link rows, deletes them, and takes nothing for the unlinked part. Test: `test_release_line_gives_back_exactly_the_links` (Task 4).
4. **A normal multi-row SO line sharing a row with a linked projection line.** Its share of that row must leave out the projection's link qty. Test: `test_rows_sql_counts_link_rows_not_projection_lines` (Task 4).
5. **A projection edited or deleted while it has live orders.** It is refused, and the message says which orders. Tests in Task 7.

---

### Task 1: Migration 167

**Files:**
- Create: `app/db/167_projection_process_orders.sql`
- Modify: `app/db/startup_migrations.py` (append the file with a dated comment)
- Modify: `tests/services/test_projections_migration.py` (166 is no longer last: assert it comes right after 165)
- Test: `tests/services/test_projection_orders_migration.py`

**Interfaces:**
- Produces: column `production_plan_line_v2.projection_id BIGINT NULL REFERENCES projection(projection_id)`, index `ix_plan_line_projection` on it (partial, `WHERE projection_id IS NOT NULL`); table `plan_line_so_link(plan_line_id BIGINT NOT NULL REFERENCES production_plan_line_v2(plan_line_id) ON DELETE CASCADE, so_fulfillment_id BIGINT NOT NULL REFERENCES so_fulfillment_v2(so_fulfillment_id), qty_kg NUMERIC(12,3) NOT NULL DEFAULT 0 CHECK (qty_kg >= 0), qty_units NUMERIC(12,3) NOT NULL DEFAULT 0 CHECK (qty_units >= 0), linked_by TEXT, linked_by_user_id INTEGER, linked_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (plan_line_id, so_fulfillment_id))`, index `ix_plan_line_so_link_fid` on `so_fulfillment_id`.

- [ ] **Step 1: Write the failing tests.** In `test_projection_orders_migration.py`:
  - `test_listed_last_after_166`;
  - `test_no_transaction_statements`;
  - `test_adds_projection_id_with_fk` (body contains `ADD COLUMN IF NOT EXISTS projection_id BIGINT` and `REFERENCES public.projection(projection_id)`);
  - `test_link_table_columns_and_key` (each column above, plus `PRIMARY KEY (plan_line_id, so_fulfillment_id)` and `ON DELETE CASCADE`);
  - `test_parses_with_pglast` (`pglast.parse_sql(text)` raises nothing).
- [ ] **Step 2: Run them.** Run `.venv/Scripts/python.exe -m pytest tests/services/test_projection_orders_migration.py -q -p no:cacheprovider`. Expected: FAIL (file missing).
- [ ] **Step 3: Write the migration.** Write the SQL with a header comment (why, the 30 Dec decisions) and `IF NOT EXISTS` everywhere. Append to `STARTUP_MIGRATIONS`. Change the 166 test's last-entry assertion to `index(166) == index(165) + 1`.
- [ ] **Step 4: Run them again.** Run both migration test files. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Projection orders: migration 167 (plan line projection_id, plan_line_so_link)`.

### Task 2: projection_orders service — pure splits

**Files:**
- Create: `app/modules/production/services/projection_orders.py`
- Test: `tests/services/test_projection_orders.py`

**Interfaces:**
- Produces:
  - `class ProjectionOverOrder(so_reservation.OverAllocation)`.
  - `class ProjectionRefusal(Exception)` with `.status: int`, `.error: str`, `.message: str`, `.details: dict`, and `.as_detail() -> dict` (`{"error", "message", **details}`).
  - `WAIT_MESSAGE: str`, the exact 409 text.
  - `split_link(unlinked_kg, unlinked_units, rows: list[tuple[int, float, float | None]]) -> list[tuple[int, float, float]]`. `rows` are `(fid, pending_kg, pending_units)` in the order the user ticked them. Kg fills each row up to its pending kg, in turn. Pcs per part = `unlinked_units × part_kg / unlinked_kg`, rounded to 3. A part that takes the last of the kg takes all the pcs that are left. Each part's pcs are capped at the row's pending pcs (None = no cap). Rows that take < 0.0005 kg are left out.
  - `trim_links(links: dict[int, tuple[float, float]], *, new_kg, new_units) -> dict[int, tuple[float, float]]`: what each link row gives back so the links total ≤ (new_kg, new_units). Kg and pcs are worked out apart, using `so_reservation.split_release`.

- [ ] **Step 1: Write the failing tests.**
  - `split_link(100, 1000, [(1, 60, 600), (2, 80, None)]) == [(1, 60.0, 600.0), (2, 40.0, 400.0)]`.
  - `split_link(100, 1000, [(1, 30, 300)]) == [(1, 30.0, 300.0)]`: partial, the rest stays unlinked.
  - `split_link(100, 1000, [(1, 0, 0), (2, 50, 500)]) == [(2, 50.0, 500.0)]`.
  - Pcs cap: `split_link(10, 100, [(1, 10, 40)]) == [(1, 10.0, 40.0)]`.
  - `trim_links({1: (60, 600), 2: (40, 400)}, new_kg=150, new_units=1500) == {}`.
  - `trim_links({1: (60, 600), 2: (40, 400)}, new_kg=50, new_units=500) == {1: (30.0, 300.0), 2: (20.0, 200.0)}`.
  - `trim_links(links, new_kg=0, new_units=0)` gives back every row in full.
- [ ] **Step 2: Run them.** Expected: FAIL (module missing).
- [ ] **Step 3: Implement the module header, the exceptions and the two functions.**
- [ ] **Step 4: Run them again.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Projection orders: link and trim splits`.

### Task 3: projection_orders service — DB functions and create_plan

**Files:**
- Modify: `app/modules/production/services/projection_orders.py`
- Modify: `app/modules/production/services/plan_v2.py` (`create_plan` ~158–300)
- Modify: `app/modules/production/router.py:4770` (also pass through `"projection_line"` errors as 400)
- Test: `tests/services/test_projection_orders.py`, `tests/services/test_plan_create_projection.py`

**Interfaces:**
- Consumes: Task 2.
- Produces:
  - `async projection_of_line(conn, plan_line_id) -> int | None`.
  - `async check_new_line(conn, line: dict) -> dict | None`. Returns None, or `{"error": "projection_line", "message"}`. It refuses when:
    - the line has both `projection_id` and SO ids;
    - the projection is missing or deleted;
    - the article differs (case/space-insensitive);
    - `planned_qty_kg` > remaining (+0.0005).
    It locks the projection row `FOR UPDATE`. Remaining = `quantity_kg − SUM(planned_qty_kg)` of lines with that projection whose plan status ≠ 'cancelled'.
  - `async waiting_for_line(conn, plan_line_id) -> int | None`: the projection id while the line has no link rows, else None.
  - `async waiting_refusal_for_card(conn, job_card_id) -> dict | None`: the exact 409 detail (Global Constraints), or None.
  - `async link_so(conn, plan_line_id, fids: list[int], *, actor: str | None, actor_user_id: int | None) -> dict`. Returns `{"plan_line_id", "linked": [{"so_fulfillment_id", "so_number", "customer_name", "qty_kg", "qty_units"}], "unlinked_kg", "unlinked_units", "customer_name"}`. It raises `ProjectionRefusal` with these statuses and codes:

    | Status | Code |
    |---|---|
    | 404 | `line_not_found` |
    | 409 | `not_a_projection_line` |
    | 409 | `plan_cancelled` |
    | 409 | `nothing_to_link` |
    | 400 | `no_rows` |
    | 409 | `so_row_mismatch` (other entity or article, details `{so_fulfillment_ids}`) |
    | 409 | `so_no_pending` (every ticked row) |

    Order of work:
    1. lock the line + plan;
    2. read the links;
    3. lock the SO rows `FOR UPDATE`, in the order given;
    4. `split_link`;
    5. for each part: `UPDATE so_fulfillment_v2 SET planned_qty_kg += k, planned_qty_units += u`, then `INSERT … ON CONFLICT (plan_line_id, so_fulfillment_id) DO UPDATE SET qty_kg = plan_line_so_link.qty_kg + EXCLUDED.qty_kg, …`;
    6. append the new fids to `linked_so_fulfillment_ids`;
    7. set `customer_name` = the distinct linked SO customers, joined ", ", on the line and on its job cards where `deleted_at IS NULL`;
    8. `log_so_revision(conn, fid, 'qty_change', None, f"+{k:.3f} kg (projection {pid} linked)", "Link SO", actor)` per part.

- [ ] **Step 1: Write the failing tests.** Use a scripted fake conn that matches SQL by marker text and records writes, as `test_so_reservation._Conn` does.
  - `test_check_new_line_refuses_more_than_remaining`: projection 440, other lines 300, line 150, so the message names 140 kg left.
  - `test_check_new_line_refuses_other_article`.
  - `test_check_new_line_refuses_mixed_projection_and_so_ids`.
  - `test_link_so_partial_leaves_the_rest_unlinked`.
  - `test_link_so_refuses_other_entity_rows`.
  - `test_link_so_reads_links_after_locking_the_line`: the call order must show the line `FOR UPDATE` before `FROM plan_line_so_link`.
  - `test_link_so_sets_customer_on_line_and_cards`.
  - `test_waiting_refusal_has_the_exact_message`.
  - In `test_plan_create_projection.py`, `test_create_plan_skips_reservation_for_projection_line` and `test_create_plan_returns_projection_line_error`, with fakes in the style of `test_plan_create_rollback.py`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement the functions.** In `create_plan`, call `check_new_line` before inserting each line and return its error envelope as is. Insert `projection_id` into the line's INSERT (new `$13`).
- [ ] **Step 4: Run the tests again, plus `test_plan_create_rollback.py`.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Projection orders: create against a projection, Link SO service`.

### Task 4: Reservation branch for projection lines

**Files:**
- Modify: `app/modules/production/services/projection_orders.py`
- Modify: `app/modules/production/services/so_reservation.py` (`_ROWS_SQL`, `move`, `release`)
- Modify: the callers:
  - `plan_v2.update_plan_line` (~651);
  - `job_card_v2.sync_so_from_qty_delta` (~2348);
  - `amendments_v2` (~1087).
- Test: `tests/services/test_projection_orders.py`, `tests/services/test_so_reservation.py`

**Interfaces:**
- Produces:
  - `async resize_line(conn, plan_line_id, projection_id, *, new_kg, new_units) -> dict`. When the line grows, it checks the projection still has room, excluding this line from the sum, and raises `ProjectionOverOrder` naming the kg left. When the line shrinks, it uses `trim_links` and gives that back to the SO rows (`GREATEST(0, …)`). It updates the link rows and deletes those left with < 0.0005 kg and pcs. Returns `{"released": {fid: (kg, units)}}`.
  - `async release_line(conn, plan_line_id) -> dict`: gives back every link row and deletes them.
  - `so_reservation.move(conn, plan_line_id, fids, *, delta_kg, delta_units, new_kg=None, new_units=None)`. For a projection line it calls `resize_line`. If `new_kg` is None it raises `ValueError("projection line: new qty required")`, so a caller that is missed fails loudly.
  - `so_reservation.release(...)` on a projection line calls `release_line`.
  - `_ROWS_SQL` others: adds `AND l.projection_id IS NULL` to both single-row sums. Adds `+ COALESCE((SELECT SUM(k.qty_kg|qty_units) FROM plan_line_so_link k JOIN production_plan_line_v2 kl … JOIN production_plan_v2 kp … WHERE k.so_fulfillment_id = sf.so_fulfillment_id AND kp.status <> 'cancelled' AND k.plan_line_id IS DISTINCT FROM $2::bigint), 0)`.
  - `sync_so_from_qty_delta`: reads `projection_id, planned_qty_kg, planned_qty_units` with the fids. For a projection line it calls `move(..., new_kg=before+dk, new_units=before+du)` and returns `{"synced": True, "projection_id": pid, ...}` without the `so_line` writeback or the revision log. With no fids and no projection, nothing changes.

- [ ] **Step 1: Write the failing tests.**
  - `test_resize_line_up_checks_projection_room`.
  - `test_resize_line_down_comes_off_unlinked_first`: planned 100, linked 60, new 50, so 10 is given back.
  - `test_release_line_gives_back_exactly_the_links`.
  - `test_move_without_new_qty_raises_for_projection_line`.
  - `test_rows_sql_counts_link_rows_not_projection_lines`: a static check that `_ROWS_SQL` holds `l.projection_id IS NULL` and `plan_line_so_link`, and that it parses with pglast once `$n` is swapped for literals.
  - `test_sync_from_qty_delta_never_touches_so_line_for_projection` (fake conn: no `UPDATE so_line`).
  - Existing `test_so_reservation.py` fakes: `_Conn.fetchrow` answers the projection probe with `{"projection_id": None}`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement the branch and update the three callers.** Pass `new_kg/new_units` from:
  - the RETURNING row (update_plan_line);
  - `new_kg/new_units` (amendments);
  - `before + delta` (sync).
- [ ] **Step 4: Run the tests.** Run `test_projection_orders.py test_so_reservation.py test_plan_create_rollback.py` and any `test_*live_edit*` / `test_amend*` files that touch `move`. Find them with `grep -l "so_reservation\|sync_so_from_qty_delta" tests -r` and keep only those without `live_sql`. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Projection orders: qty changes and cancel move only the linked kg`.

### Task 5: Routes — list, BOM, SO candidates, Link SO

**Files:**
- Modify: `app/modules/production/services/projection_orders.py`
- Create: `app/modules/production/router_projection_orders.py`
- Modify: `app/main.py` (include the router next to `production_carton_labels_router`)
- Test: `tests/services/test_projection_orders_router.py` (the harness of `test_projections_router.py`)

**Interfaces:**
- Produces:
  - `async list_projection_orders(conn, *, entity: str | None) -> dict`. Returns `{"projections": [...]}`. Each projection carries `projection_id, customer_name, article_name, quantity_kg, value_inr, ordered_kg, remaining_kg, orders`. Each order carries `plan_id, plan_line_id, plan_status, entity, warehouse, planned_qty_kg, planned_qty_units, linked_kg, linked_units, unlinked_kg, so_numbers`. It lists live projections with remaining > 0.0005 or any live order with unlinked kg > 0.0005. Orders are filtered by entity when given. Projections are newest first.
  - `async so_candidates(conn, plan_line_id) -> dict`. Returns `{"plan_line_id", "projection_id", "projection_customer", "entity", "article", "unlinked_kg", "unlinked_units", "rows": [{"so_fulfillment_id", "so_number", "so_date", "customer_name", "delivery_deadline", "pending_qty_kg", "pending_qty_units"}]}`. Rows are same entity + article, `pending_qty_kg > 0.0005`, `order_status IN ('open','partial')`. They sort with the projection's customer first, then `deadline_date NULLS LAST`, then `so_fulfillment_id`.
  - `async projection_bom(conn, projection_id) -> dict`. Returns `{"projection_id", "article_name", "bom": {"bom_id", "bom_note", "process_routes", "lines", "floors", "pack_size_kg"}}`, the same `bom` shape as `fulfillment_v2.get_fulfillment_detail` but with no overrides. `bom_note` = "No BOM found" when there's none.
  - Routes, prefix `/api/v1/production`:

    | Method and path | Permission |
    |---|---|
    | `GET /projection-orders?entity=` | plans view |
    | `GET /projection-orders/{projection_id}/bom` | plans view |
    | `GET /plans-v2/lines/{plan_line_id}/so-candidates` | plans view |
    | `POST /plans-v2/lines/{plan_line_id}/link-so` body `{so_fulfillment_ids: list[int]}` | plans create |

    Link SO:
    - refuses a line outside the user's factories with 403 (reuse `router._refuse_outside_warehouse`);
    - maps `ProjectionRefusal` to `HTTPException(status, detail=refusal.as_detail())`;
    - maps `UndefinedTableError` / `UndefinedColumnError` to 503 `{"error": "migration_167_missing"}`.

- [ ] **Step 1: Write the failing tests.**
  - `test_each_route_asks_for_its_permission` (parametrised over the four routes);
  - `test_link_so_refusal_is_error_and_message`;
  - `test_before_migration_167_routes_say_not_installed`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement the three service functions and the router.**
- [ ] **Step 4: Run the tests again, plus `test_projections_router.py`.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Projection orders: routes for the SO Creation section and Link SO`.

### Task 6: Stickers and Packing wait; merges; job card flag

**Files:**
- Modify: `app/modules/production/router.py`:
  - `batch_open_v2` (~7555);
  - `create_wip_boxes_endpoint` (~8943);
  - `scan_sfg_boxes_endpoint` (~9048).
- Modify: `app/modules/production/router_carton_labels.py` `print_job_card_cartons` (~240)
- Modify: `app/modules/production/services/job_card_v2.py`:
  - `consolidate_plan_lines_for_merge` (~3267);
  - `create_merged_process_run` (~1560 select);
  - `get_job_card` (~6054 / return ~6574).
- Test: `tests/services/test_projection_orders_gates.py`

**Interfaces:**
- Consumes: `waiting_refusal_for_card`, `waiting_for_line`.
- Produces:
  - Wip-boxes and cartons: 409 on any card of a waiting line.
  - Batches/open and scan-sfg-boxes: 409 only when the card's `output_kind` is 'FG' (the Packing card).
  - `consolidate_plan_lines_for_merge` returns `{"error": "merge_conflict", "message": "A process order made against a projection keeps its own job cards. It can't be merged with another line."}` when any of the lines has `projection_id`.
  - `create_merged_process_run` returns `{"error": "projection_not_linked", "message": WAIT_MESSAGE-style text naming the article}` when a member line is waiting.
  - `get_job_card` adds `"projection_wait": {"projection_id": pid} | None`.

- [ ] **Step 1: Write the failing tests.**
  - `test_wip_boxes_refused_while_waiting` (TestClient with the stubbed pool; fake answers the wait probe);
  - `test_cartons_refused_while_waiting`;
  - `test_packing_batch_open_refused_while_waiting`;
  - `test_producer_batch_open_not_refused`;
  - `test_consolidate_refuses_projection_lines`;
  - `test_get_job_card_carries_projection_wait` (static: `"projection_wait"` in the return dict, built from `waiting_for_line`).
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement the gates.** Put each check inside the route's transaction, before the service call. The batches/open and scan checks read `output_kind` together with the wait in `waiting_refusal_for_card(conn, job_card_id, packing_only=True)`, with a new `packing_only: bool = False` parameter.
- [ ] **Step 4: Run the tests again,** plus `test_process_merge_floor_name.py` and `test_process_merge_same_process.py`. Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Projection orders: stickers and the Packing card wait for Link SO`.

### Task 7: Projection guards

**Files:**
- Modify: `app/modules/projections/services/projection_service.py` (`update_projection`, `delete_projection`)
- Test: `tests/services/test_projection_service.py`, `tests/services/test_projections_router.py` (teach the fakes the new SQL)

**Interfaces:**
- Produces:
  - `delete_projection` raises `ProjectionError(409, "projection_has_orders", "Projection {id} has live process orders ({plan ids}). Cancel them before deleting it.", plan_ids=[...])`.
  - `update_projection` raises:
    - `ProjectionError(409, "below_ordered", "{ordered:g} kg of this projection is already in process orders, so its quantity can't go below that.")`;
    - `ProjectionError(409, "article_has_orders", "This projection has live process orders, so its article can't change.")`, when the sku_id changes.
  - Both read the live orders with one query (`_LIVE_ORDERS_SQL`: plan ids + SUM kg of lines with that projection whose plan isn't cancelled). They lock the projection row `FOR UPDATE` first.

- [ ] **Step 1: Write the failing tests.**
  - `test_delete_refused_with_live_orders`;
  - `test_quantity_below_ordered_refused`;
  - `test_article_change_refused_with_orders`;
  - `test_edit_without_orders_still_saves`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement the guards.**
- [ ] **Step 4: Run the three projection test files.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Projections: no delete, article change or cut below ordered kg while orders are live`.

### Task 8: Frontend client and rules

**Files (frontend repo):**
- Create: `src/lib/projectionOrders.ts`, `src/lib/projectionOrdersRules.ts`, `src/lib/projectionOrdersRules.test.ts`

**Interfaces:**
- Produces:
  - Types `ProjectionOrder`, `ProjectionWithOrders`, `SoCandidate`, `SoCandidates`, `LinkSoResult`, mirroring Task 5.
  - Calls `listProjectionOrders(entity)`, `fetchProjectionBom(projectionId)`, `fetchSoCandidates(planLineId)`, `linkSo(planLineId, fids)`. Each throws `ProjectionApiError` (reuse it from `lib/projections.ts`).
  - Rules:
    - `projectionRowId(pid) = -pid`;
    - `isProjectionRow(row): row is FulfillmentRow & {projection_id: number}`;
    - `toProjectionRow(p, entity): FulfillmentRow`. It sets `fulfillment_id: -pid`, `so_number: "Projection " + pid`, `fg_sku_name: article_name`, `customer_name`, `entity`, `pending_qty_kg: remaining_kg`, `pending_qty_units: null`, `delivery_deadline: null` and `projection_id: pid`.
    - `defaultPcs(kg, packSizeKg): number | null`: `Math.round(kg / packSizeKg)` when the pack size is > 0, else null.
    - `previewLink(unlinkedKg, unlinkedUnits, ticked: SoCandidate[]): {parts: {so_fulfillment_id, qty_kg, qty_units}[], unlinkedKgAfter, emptyIds}`. Same arithmetic as `split_link`.
- [ ] **Step 1: Write the vitest cases.** Mirror the Task 2 split numbers. Add: a negative id round trip; `toProjectionRow` fields.
- [ ] **Step 2: Run them.** Run `npx vitest run src/lib/projectionOrdersRules.test.ts`. Expected: FAIL.
- [ ] **Step 3: Implement the client and rules.**
- [ ] **Step 4: Run them again.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Projection orders: API client and link preview`.

### Task 9: Plan builder takes projection cards

**Files:**
- Modify: `src/lib/planBuilder.tsx` (`ensureStepsLoaded` ~550, `createCardBom` ~640, `onCreatePlan` ~690–850, card header text)
- Test: `src/lib/planBuilderProjection.test.ts`: pure helpers moved out of `onCreatePlan`.

**Interfaces:**
- Consumes: Task 8.
- Produces (exported from `planBuilder.tsx`, or from a new `src/lib/planBuilderLines.ts` if that keeps `planBuilder.tsx` from growing):
  - `planGroupKey(row, warehouse) => string`. For a projection row it is `${warehouse} projection:${pid}`; otherwise it is today's key.
  - `lineLinks(row) => {linked_so_fulfillment_ids: number[]; projection_id?: number}`.
  - `ensureStepsLoaded`: a projection row calls `fetchProjectionBom(pid)` instead of `fetchFulfillmentDetail`. When the card has no `qty_units` yet, it sets `qty_units = defaultPcs(remaining, pack_size_kg)`.
  - `createCardBom`: falls back to the hook's `entity` when the row has none.
  - The card shows "Projection {pid} — no SO yet" beside the customer.
- [ ] **Step 1: Write the vitest cases.**
  - Two projections of the same article give two group keys.
  - A projection and an SO of the same article give two group keys.
  - `lineLinks` of a projection row is `{linked_so_fulfillment_ids: [], projection_id: pid}`.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them again, plus the existing `planBuilder*` tests.** Expected: PASS.
- [ ] **Step 5: Commit.** Message: `Plan builder: projection cards make their own process order`.

### Task 10: SO Creation — Projections section and Link SO dialog

**Files:**
- Create: `src/app/modules/production/so-creation/_ProjectionsSection.tsx`, `src/app/modules/production/so-creation/_LinkSoDialog.tsx`
- Modify: `src/app/modules/production/so-creation/page.tsx` (render the section below the SO list when `canCreatePlan`; ticking calls `builder.selectRow(toProjectionRow(p, entity))` / `builder.deselect(-pid)`; reload the section after a plan is created and after a link)

**Interfaces:**
- Consumes: Tasks 8 and 9.
- Produces:
  - **The section**, collapsible, titled "Projections". Its table columns:
    - checkbox;
    - Projection;
    - Customer;
    - Article;
    - Projection kg;
    - Ordered kg;
    - Remaining kg;
    - Value ₹.

    The checkbox is disabled with the title "Pick CFPL or CDPL first" while the entity is "All", and when remaining ≤ 0. Each projection expands to its orders: Process order, Status, kg, Linked kg, Unlinked kg, SOs, and **Link SO** when unlinked > 0 and the plan isn't cancelled.
  - **The dialog** loads `fetchSoCandidates` and shows:
    - a checkbox per row;
    - a live `previewLink` column, "Takes";
    - rows that would take nothing, flagged "nothing left for this one";
    - **Link** (disabled until something takes kg). Link posts `linkSo` and shows the server's result.

    It shows a server refusal's `message` as it came.
- [ ] **Step 1: Write the code.** Follow the page's existing table styles (`lib/gridTable`).
- [ ] **Step 2: Run the checks.** Run `npx tsc --noEmit -p .` and `npx eslint` on the touched files. Expected: no new errors.
- [ ] **Step 3: Check it in the browser.** Use the stand-in API (memory: local-ui-check-without-db). Load SO Creation, tick a projection, see the card, open Link SO and see the preview. Take a screenshot.
- [ ] **Step 4: Commit.** Message: `SO Creation: Projections section and Link SO`.

### Task 11: Job card page — waiting banner

**Files:**
- Modify: `src/app/modules/job-card/[id]/page.tsx`: the box-print section (~2585–2720), the carton section (~2925–2975), Open batch and box scan on the Packing card.

**Interfaces:**
- Consumes: `projection_wait` from GET job card (Task 6).
- Produces:
  - An amber banner "Waiting for an SO — projection {id}. Stickers print after it is linked on SO Creation." on the affected tabs.
  - The print / create-box / carton / Packing open-batch / scan controls are disabled while `projection_wait` is set.
  - The server's 409 message is shown if it still happens.
- [ ] **Step 1: Write the code.**
- [ ] **Step 2: Run the checks.** Run `npx tsc --noEmit -p .` and eslint on the file. Expected: no new errors.
- [ ] **Step 3: Commit.** Message: `Job card: stickers and Packing wait while the order has no SO`.

### Task 12: Final verification

- [ ] Backend: run every test file created or changed above in one pytest call. Expected: all pass.
- [ ] Frontend: run `npx vitest run` on the new and changed test files, then `npx tsc --noEmit -p .`. Expected: all pass, no new type errors.
- [ ] Check that the design doc's sections 4.1–4.7 each map to a task. Note any gap in the report.
- [ ] Report to the user: what was built, the deploy order (BE first, migration 167 at restart; the EC2 restart commands), and that nothing is pushed until they ask.
