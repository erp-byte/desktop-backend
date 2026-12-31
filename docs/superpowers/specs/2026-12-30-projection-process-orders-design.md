# Process orders against Projections, and Link SO — design

30 Dec 2026. Backend `erp-byte/desktop-backend`, frontend `kaushalp3005/web_replica`.

## 1. Why

The floor wants to start making an article on a customer's **projection** (a
forecast: customer, article, kg, value — the Projections module, migration 166)
before that customer's sales order exists. When the SOs arrive, the process
order is moved onto them. Stickers name the customer and the SO, so **nothing
prints on the order's job cards until it has an SO**.

The request, in the user's words:

> when we create the process order from the SO creation show a different
> section of projection and allow to create process order against it but no
> stickers to be printed in the job until its SO is not linked and also give
> link SO option in the SO creation that opens the list of SO's and the
> checkbox to select multiple SO and then transfer the Process order to that
> SO's respectively

Decided in the conversation:

- **Approach A** (below): a projection order is an ordinary process order whose
  lines point at the projection instead of at SO rows.
- **Every sticker waits, and the Packing card waits too.** Earlier stages
  (Sorting, etc.) may run and record batches, but print no box QR labels; the
  Packing card takes no boxes and prints no carton stickers. After Link SO,
  everything prints as normal.
- **A projection order keeps its own chain until it is linked**; it is never
  folded with an SO order or another projection of the same article (4.5a).
- Defaults the user accepted (not objected to):
  - creating the order takes its kg off the projection, the way an SO's pending
    kg drops;
  - Link SO lists only SOs for the same article that still have kg pending,
    the projection's customer first;
  - if the ticked SOs need less than the order, link what they need and leave
    the rest on the projection, to link later.

## 2. Goals, non-goals, anti-goals

Goals
1. SO Creation shows a separate **Projections** section; ticking a projection
   puts it in the same Selected Articles panel, and Create Process Order makes
   a process order for it.
2. Job cards of a projection order that is not linked print no stickers, and
   its Packing card does not start.
3. **Link SO** on a projection order opens the SO list with checkboxes; the
   order's kg is moved onto the ticked SOs, filling them in turn.
4. SO pending kg stays exactly right through create, link, partial link, qty
   edits, amendments, cancel and delete.

Non-goals (v1)
- Un-linking (moving an order off an SO back to the projection). A wrong link
  is fixed the existing ways (amend / cancel). Can be added later.
- Automatic linking when an SO is uploaded.
- Any change to the Projections module's own screens beyond the guards in 4.6.
- RM box labels on the Raw Material tab (manual print for a store box with no
  sticker). They label stores' raw material, not the order's output, and
  blocking them would stop RM intake. **Builder's call, recorded here; tell the
  user.**

Anti-goals (a failure even if it works)
- A projection order showing up as an SO anywhere: Pending Orders, Demand,
  dashboards, invoices, SO reports. No stand-in SO rows.
- SO pending kg drifting: a link, edit or cancel that reserves or gives back
  more or less than it should.
- A sticker printed with the projection's customer when the SO's is different.

## 3. How it works today (facts the design rests on)

- A process order = `production_plan_v2`; each article = a
  `production_plan_line_v2` row with `linked_so_fulfillment_ids BIGINT[]` (the
  `so_fulfillment_v2` rows it was made for). Create: `plan_v2.create_plan`
  (`plan_v2.py` ~101); lines with an empty array are already accepted.
- **What a line holds on its SO rows is not recorded per line**
  (`so_reservation.py` docstring). A line on one row holds its whole
  `planned_qty_kg/units` there; a multi-row line holds its row's reservation
  less the other live single-row lines on it (`_ROWS_SQL`).
  `reserve / release / move` all assume the line holds its whole qty.
  Callers: `plan_v2.py:284` (create), `plan_v2.py:651` (line edit),
  `plan_v2.py:1296` (cancel/delete release), `job_card_v2.py:2376` (live job
  card qty edit), `amendments_v2.py:1087` (amendments).
  A partly-linked projection line breaks that assumption — hence 4.4.
- SO Creation (`frontend/src/app/modules/production/so-creation/page.tsx`)
  feeds the shared plan builder (`frontend/src/lib/planBuilder.tsx`,
  `usePlanBuilder`). Cards are keyed by `FulfillmentRow.fulfillment_id`;
  `onCreatePlan` builds one line per card with
  `linked_so_fulfillment_ids: [fulfillment_id]`, groups cards into plans by
  (warehouse, article). The plan's entity comes from the rows, else from the
  page's entity selector.
- Stickers on a job card, all minted on the server, printed by the browser:
  - **box QR labels** (producer stages, output WIP/SFG):
    `POST /production/job-cards-v2/{id}/wip-boxes` (`router.py` ~8943,
    `sfg_box_service.create_wip_boxes`). Boxes can be made on a **completed**
    card (only locked / unlocked / assigned / material_received / cancelled
    are refused), so a Sorting card that finishes before the SO can box its
    output after the link.
  - **carton stickers** (Packing card):
    `POST /production/carton-labels/job-card/{id}/cartons`
    (`router_carton_labels.py` ~240, `mint_cartons`).
- The Packing card is the chain's last card, `output_kind = 'FG'`.
  It takes boxes in via `POST …/scan-sfg-boxes` and works in batches opened by
  `POST …/batches/open`.
- Job cards read their SO numbers through the plan line's links
  (`job_card_v2.py` ~3610, ~3796, ~3966, ~6106), so labels pick up SO numbers
  once the line is linked. `customer_name` is copied onto the plan line and the
  job cards, so a link must update it.
- `projection` (migration 166) has no entity, warehouse or pieces; soft delete
  via `deleted_at`.
- New migrations go in `app/db/startup_migrations.py` `STARTUP_MIGRATIONS`
  (applied once at server start). The next number is **167**.

## 4. Design (approach A)

### 4.1 Data — migration 167 (startup migration)

- `production_plan_line_v2.projection_id BIGINT NULL REFERENCES
  projection(projection_id)`, indexed. Set on lines made from a projection;
  kept after linking (history and the projection's ordered kg).
- New table `plan_line_so_link` — the record of what a projection line holds on
  each SO row:
  `plan_line_id` (FK, ON DELETE CASCADE), `so_fulfillment_id` (FK),
  `qty_kg NUMERIC(12,3)`, `qty_units NUMERIC(12,3)`, `linked_by`,
  `linked_by_user_id`, `linked_at`; PK `(plan_line_id, so_fulfillment_id)`
  (linking the same SO again adds to its row).
- Derived, never stored:
  - projection **ordered kg** = SUM(`planned_qty_kg`) of lines with that
    `projection_id` whose plan is not cancelled; **remaining kg** =
    `quantity_kg − ordered`.
  - line **linked kg/pcs** = SUM of its link rows; **unlinked** = planned −
    linked.
  - a line is **waiting for an SO** while `projection_id IS NOT NULL` and it has
    no link rows. (Partly linked counts as linked: stickers unlock.)

### 4.2 Creating a projection order (SO Creation)

- New **Projections** section on SO Creation, its own collapsible block below
  the SO list, shown to whoever can create process orders. Lists live
  projections with remaining kg > 0: projection id, customer, article,
  projection kg, ordered kg, remaining kg, value, and a checkbox.
- Ticking a projection adds a card to the same Selected Articles panel (the
  plan builder), alongside SO cards. The card's default kg = remaining kg;
  default pcs = kg ÷ pack size of the article's active BOM when known, else the
  plan builder's existing kg fallback; the operator can change both. The card
  says "Projection 12345678 — no SO yet".
- Create Process Order sends the projection card as a line with
  `projection_id` and `linked_so_fulfillment_ids: []`. The plan's entity is the
  page's entity selector (projections have none); CFPL or CDPL must be picked,
  as today for rows without an entity.
- Server (`create_plan`): for a line with `projection_id`, lock the projection
  row, check it is live, the line's article matches the projection's (trimmed,
  case-insensitive), and `planned_qty_kg ≤ remaining kg`; refuse the whole
  create with 400 otherwise (same style as `over_allocation`). No SO
  reservation for such a line.
- A line may not carry both `projection_id` and SO ids at creation.

### 4.3 Link SO

Where: in the Projections section, each projection lists its process orders
(process order no., status, kg, linked kg, unlinked kg, linked SO numbers),
with **Link SO** on any line that has unlinked kg and a live (not cancelled)
plan.

Dialog:
- Lists `so_fulfillment_v2` rows of the **same entity and article** (trimmed,
  case-insensitive) with pending kg > 0: SO number, customer, SO date,
  delivery date, pending kg / pcs, and a checkbox. Projection's customer
  first, then the rest; within each, earliest delivery date first.
- As boxes are ticked, a live preview shows what each ticked SO will take:
  the line's unlinked kg fills the ticked SOs **in the order shown**, each up
  to its pending kg. Ticked SOs that would get nothing are flagged.
- **Link** posts once.

Server `POST /production/plans-v2/lines/{plan_line_id}/link-so`
`{ so_fulfillment_ids: [...] }`, one transaction:
1. Lock the line (and its plan); refuse unless it is a projection line with
   unlinked kg > 0 and the plan isn't cancelled. Lock the SO rows; refuse rows
   of another entity or article, or with no pending kg.
2. Split: unlinked kg fills the rows in the order given, each up to its pending
   kg (partial allowed — whatever doesn't fit stays unlinked). Pcs split the
   same way in proportion to kg, each capped at the row's pending pcs (rows
   with no ordered pcs take no cap, as `split_reserve` does today).
3. For each part: `so_fulfillment_v2.planned_qty_kg/units += part`; upsert the
   `plan_line_so_link` row.
4. Append the new ids to `linked_so_fulfillment_ids`; set the line's
   `customer_name` to the linked SOs' customers (distinct, joined ", ", as the
   merge code does) and copy it onto the line's live job cards; refresh the
   line status.
5. Return per-SO kg / pcs taken and what is left unlinked.

The frontend checks the server's split matches the preview and shows the result.

### 4.4 Keeping SO pending right for projection lines

Projection lines use the link table as the record of what they hold; normal
lines are unchanged.

- `so_reservation` gains a projection-line branch used by every caller listed
  in section 3 (create, line edit, live job card qty edit, amendments,
  cancel/delete):
  - **qty up**: no SO reservation — it is more of the projection; check the
    projection's remaining kg instead.
  - **qty down**: comes off the unlinked part first; only what goes below the
    linked kg is given back to the SO rows, in proportion to the link rows,
    and the link rows are reduced by the same.
  - **cancel / delete**: give back exactly the link rows.
- `_ROWS_SQL` "others" sums (what other single-row lines hold on a row) must
  exclude projection lines and add their link-table qty instead, so normal
  multi-row lines still compute correctly on a shared row.
- **The SO's own ordered qty is never changed by a projection line.** For a
  normal line, a live job card qty edit also rewrites the SO line's ordered
  kg / pcs (`sync_so_from_qty_delta`, `job_card_v2.py` ~2348). For a
  projection line it skips that step: an increase is more of the projection,
  and a decrease only gives back reservation as above. The customer's SO keeps
  what they ordered. **Builder's call (from the review); tell the user.**
- Callers that only *read* `linked_so_fulfillment_ids` (job card SO numbers,
  Pending Orders join, day end, indents, fulfillment lookups) work unchanged:
  before linking the array is empty.

### 4.5 Stickers and the Packing card wait

While a line is waiting for an SO (4.1), the server refuses, with 409
`{error: "projection_not_linked", message: "This order was made against a
projection. Link it to an SO on SO Creation before printing stickers."}`:
- `POST …/wip-boxes` on any card of the line (box QR labels);
- `POST /carton-labels/job-card/{id}/cartons` (carton stickers);
- on the Packing card (`output_kind = 'FG'`): `POST …/batches/open` and
  `POST …/scan-sfg-boxes`.

Everything else runs: earlier stages open and close batches, record output and
can be completed. The job card page shows a banner on the affected tabs
("Waiting for an SO — projection 12345678") and disables those buttons. After
the link, boxes (including for cards completed meanwhile) and carton stickers
print as normal, with the SO numbers and the SO's customer.

**Builder to verify:** a producer card completed before the link must still be
able to box its whole output after it (check `send_on_remaining_output` on
completion doesn't hand the unboxed kg on in a way that blocks boxing later).
If it does, the fallback is: a producer card of a waiting line can't be
completed until the link. **That fallback is the builder's call; tell the
user if it's taken.**

### 4.5a Merging

- **Folding into one chain — decided by the user: a projection order keeps its
  own chain until it is linked.** Ticking a projection and an SO of the same
  article together (or two projections of the same article) gives separate
  process orders and separate chains. The SO's cards print stickers at once;
  the projection's wait. Where today's code folds same-article lines:
  - plan builder `onCreatePlan`: a projection card always makes its own plan,
    never grouped with SO cards or other projection cards on
    (warehouse, article);
  - Create Job Card wizard `buildArticleOptions`
    (`frontend/src/lib/planRowActions.ts`): a projection line is never folded
    with another line;
  - server `consolidate_plan_lines_for_merge` (`job_card_v2.py` ~3267): refuses
    to fold a projection line with any other line (400), since it knows nothing
    about `projection_id` and would lose it or mis-record the reservation.
  - The guard stays after linking too: a chain that already exists is not
    re-merged, and a linked line's link rows can't be folded into another
    line's record. **Builder's call; tell the user.** A linked line can still
    join a merged process run (below).
- **Merged process runs across plans** (`create_merged_process_run`,
  `job_card_v2.py` ~1480): a line waiting for an SO can't join one; once it
  has a link it can, like any line. The server refuses with the same 409.
  **Builder's call (from the review).**

### 4.6 Guards on the Projections module

- A projection with live process orders can't be deleted.
- Its quantity can't be edited below its ordered kg; its article can't be
  changed while it has live orders.

### 4.7 Permissions

- Projections section, creating projection orders and Link SO: the existing
  "create process order" permission on SO Creation (`canCreatePlan`), checked
  on the server by the plan-create permission. No new role. **Builder's call.**

## 5. Approaches considered

- **A. Process order points at the projection (picked).** Ordinary process
  order, lines carry `projection_id`; Link SO moves the kg onto real SO rows.
  Nothing pretends to be an SO, so SO reports stay clean. Cost: new section,
  dialog, link table and the reservation branch.
- **B. A stand-in SO row per projection.** Reuses SO Creation and reservation
  unchanged, but every screen and report that reads SO rows would show the
  stand-ins until taught to skip them. Rejected: that is the main anti-goal.
- **C. Projection orders outside process orders, converted at Link SO.**
  Rejected: job cards need a process order, so production couldn't start
  before the SO — the reason for the feature.

## 6. Left to the builder

- Exact UI layout of the Projections section and the dialog (follow the SO
  Creation page's existing styles).
- Pack-size lookup for default pcs.
- Tests: backend unit tests with fakes, as the repo does (no live DB; never run
  the full suite); frontend vitest for the split preview and card building.
- Deployment: migration 167 is a startup migration; the user restarts the EC2
  backend by hand (`ec2-backend-run` notes). Backend before frontend.

## 7. Answered questions

- Same article ticked as a projection and as an SO (or two projections)
  together — **user, 30 Dec 2026: "Keep it separate until linked."** See 4.5a.
