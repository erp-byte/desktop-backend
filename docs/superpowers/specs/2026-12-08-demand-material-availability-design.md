# Demand page: RM availability for pending SOs (design)

Date: 2026-12-08. Status: draft for the user's approval.

## Intent

The user wants to see, from one screen, whether the raw material (RM) for the
sales orders still pending is in stock, and which RM still has to be ordered.
It is a **tracking page only**: nothing is raised from it (no indent, no PO).

The chain the user asked for:

1. every FG article on the pending SOs;
2. its BOM's RM requirement;
3. the stock from the Stock Take module, also checking each FG's canonical SFG
   name, with names matched by cosine similarity;
4. material availability and what needs ordering.

## Where it lives

- A **Demand** button on SO Creation, next to **Pending orders**, shown to the
  same people (`canExportSO`, i.e. `so` view). It opens
  `/modules/production/so-creation/demand`, inside the shared `SoChrome`
  (breadcrumb "SO Creation / Demand", back link).
- Backend: `GET /api/v1/so/demand` in `app/modules/so/router.py`, permission
  `require_permission("so", action="view")`, the same as `/so/pending-orders`.
  The work is in a new `app/modules/so/services/demand.py`, plus a small
  `app/modules/so/services/name_match.py` for the cosine matcher.
- No migration, no new table, nothing written. Read-only.

## The calculation (decided with the user)

All quantities in kg.

**1. Pending FG demand.** Reuse `pending_orders.fetch_inputs` and
`pending_orders.pending_rows(..., include_dispatched=False)`, so the page and
the Pending Orders screen agree on what is pending. A line's pending kg is its
"Total Kg" (pending units × kg per unit). Lines with no kg per unit (no "Uom")
cannot be added up; they are listed as exceptions ("no kg on the SO line"),
never silently dropped. Lines are grouped per FG article (`Description`) and
company; each group keeps its SO lines (SO No, date, customer, pending units,
pending kg) for the collapsed detail.

**2. FG already in stock comes off first.** Stock Take Fresh Stock items of
type FG are matched to the FG name (see Matching). Matched FG stock covers the
FG's pending kg first: `after_fg = max(0, pending − fg_stock)`.

**3. Then the FG's SFG in stock.** The FG's canonical SFG name comes from the
`sfg_canonical_map` table (`resolve_canonical_sfg_db(conn, fg, entity)`,
entity = the SO's company lower-cased). Stock Take has no SFG type (on the
floors seen, items are only RM or FG), so the SFG is found by matching that
canonical name against Stock Take item names of any type. SFG stock covers
what is left kg for kg: `to_make = max(0, after_fg − sfg_stock)`. When an FG
has no canonical SFG (NO_SFG, or not in the map, or the table missing), this
step takes nothing off and the page says so for that FG.

**4. BOM → RM.** The FG's active BOM: `bom_header` with `is_active`, matched
on `fg_sku_name` (case- and space-insensitive exact first; if none, the best
cosine match over BOM FG names at or above the threshold), the SO's entity
preferred, then the highest `version`. Its RM lines (`lower(item_type) = 'rm'`)
give `need = to_make × quantity_per_unit / (1 − loss_pct/100)`, the same rule
`fulfillment_v2` uses. PM lines are left out (the user asked for RM). A
`loss_pct` of 100 or more makes the line unusable: listed as an exception, not
added. FGs with no BOM, or a BOM with no RM lines, are listed as exceptions.

**5. Totals per RM.** Needs are added up per RM material name (normalised: the
same name typed with different case/spaces is one material) across all FGs.

**6. RM in stock.** Stock Take Fresh Stock (Off Grade/Rejection left out),
across every warehouse and floor, including the cold stores. Taken from the
module's own stock query (`latest_stock_service._stock_sql(by_place=False,
filters={"stock_type": "Fresh Stock"})`, selecting item name, type and
`total_weight` from `merged`), so the page shows the same kg the Stock Take
screen shows. Negative totals count as 0.

**7. On order.** Open PO lines: `po_header` not deleted, status `pending` or
`partially received`; per line, `max(0, po_weight − received net weight)`
where received is `SUM(po_box.net_weight)` for that line. Matched to the RM
by `po_line.sku_name` (cosine, same threshold). Company filter applies via
`po_header.entity`.

**8. To order** = `max(0, needed − in stock − on order)`.

## Matching (cosine similarity)

Names on the three sides are typed differently ("ALMOND 27-30" in Stock Take,
"Almond 27/30" in the BOM). One matcher serves every match on the page:

- Normalise: lower-case, `&` → "and", every non-alphanumeric run → one space,
  trim.
- Vector: counts of character 3-grams of the padded normalised name, plus whole
  word tokens (so a number like "200g" or a grade like "w320" weighs as a word).
- Score: cosine similarity of the two count vectors, 0 to 1.
- A match needs **score ≥ 0.80** (one named constant, easy to tune). Below
  that the item counts as **not found**, never as a guess.
- Pure Python (`collections.Counter`, `math`), with an inverted index on
  3-grams so each name is only scored against candidates sharing a 3-gram. No
  new package.
- **Each stock item is counted once.** A Stock Take item is given to the one
  requirement name it scores highest against (ties: alphabetical), so the same
  stock never covers two materials. Same for PO lines. An FG or material can
  collect several stock items (e.g. the same RM on two spellings).
- Every match is shown: the Stock Take (or PO) name and its score sit beside
  the figure it produced, so a wrong match is visible to the person reading.

## The page

```
SO Creation / Demand                       [Company ▾] [SO type ▾] [search] Refresh
As of 08 Dec 2026 · Stock Take Fresh Stock · open POs
412 FG articles pending · 38 not costed (no BOM / no kg) · 57 RM to order

[ By material ] [ By FG article ] [ Not costed (38) ]

▸ Almond 27/30      Needed 8,400 kg  In stock 5,100  On order 2,000  To order 1,300
▾ Cashew W320       Needed 3,200 kg  In stock 4,000  On order —      To order —
     Stock Take: CASHEW W 320 (0.97) 4,000 kg
     FG articles using it:
       ▸ Cashew Roasted Salted 200g    pending 1,100 kg → needs 1,150 kg RM
            (SO lines hidden until expanded)
```

- **By material** (default tab): one row per RM; columns Needed, In stock, On
  order, To order; sorted by To order, largest first. Rows are **collapsed by
  default**. Expanding shows the matched Stock Take items and PO lines (name,
  score, kg) and the FG articles that need this RM. Each FG is itself
  collapsed; expanding it shows its SO lines. SO details stay hidden until
  asked for.
- **By FG article**: one row per FG; columns Pending kg, FG in stock, SFG in
  stock (with the canonical SFG name), To make, BOM status. Collapsed by
  default; expanding shows its SO lines and its BOM's RM lines with their
  needs.
- **Not costed**: FG articles the page could not turn into RM (no BOM, BOM
  with no RM lines, unusable loss %, SO lines with no kg), each with its reason
  and pending kg.
- Filters: Company (All / CFPL / CDPL), SO type, a search box over material,
  FG, SO no. and customer. Company is applied on the server (it changes which
  BOM entity and which POs count); search and the tab are client-side.
- No money anywhere, so no cost gating is needed.
- No Excel download in this version.

## Goals, non-goals, anti-goals

- Goal: one honest number per RM: how much to order for what is pending now.
- Non-goal: raising indents or POs; PM; scheduling or planning; editing BOMs.
- Anti-goals: a match the reader cannot see (a hidden wrong match makes a
  wrong order); counting the same stock twice; dropping an FG without saying
  why (the total would look smaller than the real demand).

## Constraints

- Production DB is RDS and Claude cannot read it, so match rates and real
  totals are unknown until the user opens the page. The page must therefore
  explain itself (scores, exceptions) rather than rely on tuning beforehand.
- `sfg_canonical_map` (migration 068) may be missing or empty on RDS; the
  page must work without it (step 3 then takes nothing off) and say so.
- `new_stock_entries` may be missing (Supabase); Stock Take's reader already
  returns empty then, and the page shows zero stock with a note.
- Read-only; no migration.

## Approaches considered

- **One backend call does the whole chain; the page only displays it.**
  Chosen. BOMs, stock and POs are all on the server, and matching needs every
  name at once.
- Compose in the browser from existing endpoints: hundreds of BOM requests and
  all of Stock Take downloaded for matching. Rejected.
- A nightly pre-computed table: stale stock on a tracking page, plus a
  migration. Rejected.

## Left to the builder

- Response shape (keep it to what the three tabs need; numbers rounded to
  3 dp server-side).
- How FG stock and SFG stock items are allocated when one stock item matches
  several FGs: same "highest score wins, counted once" rule as materials.
- Tests: pure-function tests for the matcher and the calculation with
  fixtures; a throwaway-Postgres test for the SQL reads; frontend type-check
  and node tests for any pure helpers.

## Decisions made while building (2026-12-08)

The user said to skip the review questions and build; these are the builder's
calls, and they supersede the text above where the two differ.

- **Threshold 0.86, and numbers must agree.** Set on sample pairs:
  "Roasted Cashew" / "Roasted Salted Cashew" score 0.850 (different
  articles), "Fig Dried" / "Dried Figs" 0.909. Two names whose sets of
  numbers differ ("... 200g" / "... 250g", "W320" / "W240") never match,
  because cosine alone scores them above 0.9. Normalising also splits letters
  from digits ("W320" = "W 320"), folds units ("500 GM" = "500g"), drops
  "and/of/the/with" and a plural "s".
- **One stock pool across the three steps.** Each Stock Take item goes to the
  single FG, SFG or RM name it scores highest on (FG names only take items
  typed FG; ties FG, then SFG, then RM). So one item never covers both an FG
  and its SFG, or an SFG and an RM.
- **BOM scaling follows job cards.** When the FG's `all_sku.uom` is not 1, a
  BOM quantity is per pack (`job_card_v2.resolve_bom_multiplier`), so the
  multiplier is kg / uom; otherwise kg. A wrong choice here is off by the pack
  factor, and job cards are what the floor's indents already use.
- **RM sold as it is** (`so_line.item_type = 'rm'`) is RM demand directly: no
  FG/SFG step, no BOM, not "not costed".
- **SO type is a server-side filter** (it changes every total), default
  **All SOs**, as the user asked for all pending SO articles. Internal SOs
  (never invoiced, so always pending) can be taken out with one click.
- **On order counts every open PO**, with no date cut-off. Old POs whose
  receipts never reached the ERP will read as still to come; the PO number
  and date show in each material's detail so stale ones can be spotted.
- **Not netted:** material already issued to job cards (WIP is neither RM nor
  FG in Stock Take). The page says so.
- **Stock Take read** is `latest_stock_service.fetch_item_totals`, a SELECT
  over the stock page's own `merged` CTE, keeping `k_stock = 'Fresh Stock'`.

## Added 2026-12-08: total to order and Excel download (user's request)

- **Total:** the summary carries `needed_kg`, `in_stock_kg`, `on_order_kg`,
  `to_order_kg`, each added over the RM rows. To order adds each RM's own
  shortfall, so one RM's spare stock never lowers another's. The "RM to
  order" tile shows the kg; the By material table has a total row over the
  rows shown (with a search, the rows found).
- **Excel:** `GET /api/v1/so/demand/export?company=&so_type=` (so:view),
  built by `services/demand_xlsx.py`, named `RM to order [CO] [SO type]
  dd.mm.yyyy.xlsx`. Sheets: *RM to order* (the page's rows, To order as
  `=MAX(0,B-C-D)` and a SUM total row, so a corrected figure recalculates;
  FG articles left out of the total named under it), *RM by FG*, *Not costed*.

## Changed 2026-12-12: customer SOs only (user's request)

"In the demand there should be no internal SO to be considered, only the
customer SO." The SO type filter is gone: the page, `GET /api/v1/so/demand`
and the Excel export always leave internal SOs out (`demand.filter_rows`, the
same `\binternal\b` test on the customer name as before). The backend went
live first, under the page hosted since 8 Dec, which still has the SO type
picker and sends `so_type`: All and Customer both get the customer SOs, and
Internal gets an empty answer with a note that internal SOs are not counted
(router `_customer_demand`). The new page sends no `so_type`. The Excel is named
`RM to order [CO] dd.mm.yyyy.xlsx` and its title says "pending customer SOs".
This replaces the "SO type ... default All SOs" decision above.
