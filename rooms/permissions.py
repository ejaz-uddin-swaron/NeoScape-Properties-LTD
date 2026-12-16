"""
Backwards-compatible aliases.

The canonical permission classes live in :mod:`accounts.permissions` and resolve
roles through :func:`accounts.roles.get_user_role`. These names are kept so
existing imports (``from rooms.permissions import IsAdmin``) keep working.
"""

from accounts.permissions import (  # noqa: F401
    IsAdminOrTenantRole as IsAdminOrTenant,
    IsAdminUserRole as IsAdmin,
    IsOwnerOrAdmin,
    IsPublicReadOnly,
    IsTenantRole as IsTenant,
)
