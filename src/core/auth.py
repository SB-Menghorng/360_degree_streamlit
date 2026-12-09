"""Shared RBAC authorization primitives."""


def assert_admin_role(role: str | None, operation: str = "this operation") -> None:
    """Enforce Admin-only access at the operation boundary."""
    if role != "admin":
        raise PermissionError(f"Admin authorization required for {operation}.")
