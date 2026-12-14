from collections.abc import Sequence

STAFF_PROJECT_ROLES: tuple[str, ...] = ("foreman", "engineer")


def has_project_access(
    user_roles: Sequence[str],
    *,
    is_creator: bool,
    assignment_role: str | None,
    allowed_project_roles: Sequence[str] = (),
) -> bool:
    """Unified RBAC rule for project-scoped resources.

    - Active global ``admin`` always has full access.
    - Non-admins must still hold an active global qualification matching the
      required project role (prevents demoted creators or revoked staff from
      retaining write/read access via stale ``creator_id`` or ``ProjectAssignment``).
    - Project creators without an explicit assignment retain access only for roles
      they still hold globally.
    """
    if "admin" in user_roles:
        return True

    required = tuple(allowed_project_roles) if allowed_project_roles else STAFF_PROJECT_ROLES

    if is_creator and any(role in user_roles for role in required):
        return True

    if (
        assignment_role is not None
        and assignment_role in required
        and assignment_role in user_roles
    ):
        return True

    return False
