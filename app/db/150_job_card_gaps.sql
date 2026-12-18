-- ===========================================================================
-- 150_job_card_gaps.sql
-- Job card gaps found on 17 Dec 2026 (see the process-flow board). Five parts:
--
-- 1. THE PRODUCTION HEAD. The Production Head sign-off (the one that closes a
--    job card), force unlock, and stopping a running card are the production
--    head's alone now; being an admin is not enough (the code checks the
--    production_head role by name: services/roles.py). The role exists since
--    025 but held no permissions, so whoever was given it couldn't even open a
--    job card. It gets what a floor manager has on job cards, plus plan view.
--    force_unlock is taken away from every other non-admin role: only the
--    production head may force unlock, and the screens read the same grants.
--    Admins keep their rows (075 grants admin everything), but the server
--    still refuses them unless they also hold the role.
--
-- 2. THE CREATE-WIP CHECKLIST. job_card_v2.wip_checklist keeps the ticks of
--    the Overview tab's checklist ({step job card id: {by, at}}); they used to
--    live only in the browser.
--
-- 3. PLAN LINE STATUS. Nothing ever moved production_plan_line_v2.status off
--    'planned'. The code now sets it on START / close / cancel / stop
--    (job_card_v2.refresh_plan_line_status); this brings existing lines up to
--    date by the same rule.
--
-- 4. SFG BOX STATUS. DISPATCHED and CONSUMED had no writer. Now a printed box
--    whose batch is complete is DISPATCHED, and a box scanned into a stage that
--    has completed is CONSUMED (sfg_box_service). This brings existing boxes up
--    to date.
--
-- 5. Nothing else: no table is dropped and no row is deleted except the
--    force_unlock grants in part 1.
--
-- IDEMPOTENT: every statement can run again with no further change.
-- NO BEGIN/COMMIT: scratch/apply_migration_150.py runs this inside its own
-- transaction and asks for APPLY before committing; migrate.py runs the file
-- as one implicit transaction.
-- ===========================================================================

-- -- 1. The production head --------------------------------------------------
INSERT INTO auth_role (role_name, description, is_admin)
SELECT 'production_head',
       'Production head - signs off job cards to close them, force unlocks and stops job cards',
       FALSE
 WHERE NOT EXISTS (SELECT 1 FROM auth_role WHERE role_name = 'production_head');

UPDATE auth_role
   SET description = 'Production head - signs off job cards to close them, force unlocks and stops job cards'
 WHERE role_name = 'production_head'
   AND description IS DISTINCT FROM
       'Production head - signs off job cards to close them, force unlocks and stops job cards';

-- What a floor manager has on job cards (075), force_unlock and sign_offs
-- included, plus viewing plans.
INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r
  CROSS JOIN auth_permission p
 WHERE r.role_name = 'production_head'
   AND p.module = 'production'
   AND (
        (p.sub_module = 'job_cards'
         AND (p.action = 'view'
              OR p.sub_sub_module IN ('stage_chain', 'material_scan', 'overview', 'accounting',
                                      'quality', 'remark', 'box_printing', 'sign_offs',
                                      'receive_material', 'output', 'force_unlock')))
        OR (p.sub_module = 'plans' AND p.action = 'view')
       )
   AND NOT EXISTS (SELECT 1 FROM auth_role_permission x
                    WHERE x.role_id = r.role_id AND x.permission_id = p.permission_id);

-- Only the production head (and admins' catalog rows) keep force_unlock.
DELETE FROM auth_role_permission rp
 USING auth_role r, auth_permission p
 WHERE rp.role_id = r.role_id
   AND rp.permission_id = p.permission_id
   AND p.module = 'production'
   AND p.sub_module = 'job_cards'
   AND p.sub_sub_module = 'force_unlock'
   AND NOT r.is_admin
   AND r.role_name <> 'production_head';

-- -- 2. The Create-WIP checklist ---------------------------------------------
ALTER TABLE job_card_v2
    ADD COLUMN IF NOT EXISTS wip_checklist JSONB NOT NULL DEFAULT '{}'::jsonb;

COMMENT ON COLUMN job_card_v2.wip_checklist IS
    'Create-WIP checklist ticks: {"<step job_card_id>": {"by": name, "at": iso time}} (migration 150)';

-- -- 3. Plan line status ------------------------------------------------------
-- Same rule as job_card_v2._REFRESH_PLAN_LINE_SQL, for every line at once.
WITH cards AS (
    SELECT j.plan_line_id,
           COUNT(*)                                                    AS live,
           COUNT(*) FILTER (WHERE j.status <> 'closed')                AS not_closed,
           COUNT(*) FILTER (WHERE j.status IN ('in_progress', 'completed', 'closed'))
                                                                       AS started,
           COALESCE(SUM(j.planned_qty_kg) FILTER (WHERE j.prev_job_card_id IS NULL), 0)
                                                                       AS head_kg
      FROM job_card_v2 j
     WHERE j.deleted_at IS NULL AND j.plan_line_id IS NOT NULL
     GROUP BY j.plan_line_id
), wanted AS (
    SELECT pl.plan_line_id,
           CASE
             WHEN p.status = 'cancelled' THEN 'cancelled'
             WHEN c.live IS NULL THEN 'planned'
             WHEN c.not_closed = 0
              AND c.head_kg >= COALESCE(pl.planned_qty_kg, 0) - 0.001 THEN 'completed'
             WHEN c.started > 0 THEN 'in_progress'
             ELSE 'planned'
           END AS status
      FROM production_plan_line_v2 pl
      JOIN production_plan_v2 p ON p.plan_id = pl.plan_id
      LEFT JOIN cards c ON c.plan_line_id = pl.plan_line_id
)
UPDATE production_plan_line_v2 pl
   SET status = w.status
  FROM wanted w
 WHERE w.plan_line_id = pl.plan_line_id
   AND pl.status IS DISTINCT FROM w.status;

-- -- 4. SFG box status --------------------------------------------------------
UPDATE sfg_box b
   SET status = 'DISPATCHED'
  FROM job_card_batch_v2 bt
 WHERE b.item_type = 'sfg'
   AND b.status = 'PRINTED'
   AND bt.batch_id = b.batch_id
   AND bt.status = 'closed';

UPDATE sfg_box b
   SET status = 'CONSUMED'
  FROM job_card_v2 j
 WHERE b.status = 'RECEIVED'
   AND j.job_card_id = b.received_into_job_card_id
   AND j.status IN ('completed', 'closed');
