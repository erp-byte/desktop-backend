"""Whether a user holds one of some roles — read from ALL their roles.

A session carries role_ids (every role the user holds, auth_user_role) next to
the primary role_name. Gates that compared role_name only missed people whose
QC or floor-manager role isn't their first one (audit 2026-10-23).
"""
from __future__ import annotations

# The production head's own decisions (agreed 2026-12-17): the Production Head
# sign-off that closes a job card, force unlock, and stopping a running card.
# Being an admin is not enough for these: an admin who needs them takes the
# role from Admin -> Users like anyone else.
PRODUCTION_HEAD = "production_head"


async def _holds_any(conn, user, roles) -> bool:
    role_ids = [r for r in (getattr(user, "role_ids", None) or []) if r is not None]
    wanted = [r.strip().lower() for r in roles if r and r.strip()]
    if not role_ids or not wanted:
        return False
    return bool(await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM auth_role WHERE role_id = ANY($1) "
        "AND lower(trim(role_name)) = ANY($2::text[]))",
        role_ids, wanted,
    ))


async def holds_role(conn, user, *roles: str) -> bool:
    """Admins, and anyone holding one of `roles` among all their roles."""
    if getattr(user, "is_admin", False):
        return True
    return await _holds_any(conn, user, roles)


async def holds_role_strictly(conn, user, *roles: str) -> bool:
    """Only people who hold one of `roles` among all their roles; being an admin
    doesn't count."""
    return await _holds_any(conn, user, roles)


async def is_production_head(conn, user) -> bool:
    return await holds_role_strictly(conn, user, PRODUCTION_HEAD)


# Editing a batch after it has been closed is the production head's as well
# (user's decision, 21 Dec 2026; until then it was the admins'). The request
# flag is still called admin_override, and the error keeps its code, so clients
# built before the change keep working.
CLOSED_BATCH_EDIT_REFUSAL = {
    "error": "admin_override_forbidden",
    "message": "Only the production head can edit a closed batch.",
}
