-- 159_planner_floor_requisition.sql — the planner role may raise and view floor
-- requisitions.
--
-- A job card is not created while its material is short, so the material is
-- requested from the process order ("Before job cards" → Request), by the
-- planner who made it. Until now only admin and floor_manager could raise one.
--
--   create  raise the request (the Request button).
--   view    see it afterwards on Production → Floor Requisitions, which is where
--           the request's notice sends them. Read-only.
--
-- Not granted: issue (Stores), receive (the floor), cancel.
-- Safe to run again.

INSERT INTO auth_role_permission (role_id, permission_id)
SELECT r.role_id, p.permission_id
  FROM auth_role r
  JOIN auth_permission p ON p.module = 'production'
                        AND p.sub_module = 'floor_requisitions'
                        AND p.sub_sub_module IS NULL
                        AND p.action IN ('create', 'view')
 WHERE r.role_name = 'planner'
ON CONFLICT DO NOTHING;
