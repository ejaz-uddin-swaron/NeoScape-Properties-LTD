"""
Reusable DRF permission classes backed by :mod:`accounts.roles`.

Use these instead of hand-rolled ``getattr(client, 'role', ...)`` checks.
"""

from rest_framework.permissions import SAFE_METHODS, BasePermission

from .roles import (
    ROLE_ADMIN,
    ROLE_TENANT,
    has_role,
    is_owner_or_admin,
)


def _is_authenticated(request) -> bool:
    user = getattr(request, 'user', None)
    return bool(user and user.is_authenticated)


class IsAdminUserRole(BasePermission):
    """Authenticated user with verified admin role (or Django staff/superuser)."""

    message = 'Admin privileges are required.'

    def has_permission(self, request, view):
        return _is_authenticated(request) and has_role(request.user, ROLE_ADMIN)


class IsTenantRole(BasePermission):
    """Authenticated user with verified tenant role."""

    message = 'Tenant privileges are required.'

    def has_permission(self, request, view):
        return _is_authenticated(request) and has_role(request.user, ROLE_TENANT)


class IsAdminOrTenantRole(BasePermission):
    """Authenticated user whose verified role is admin or tenant."""

    message = 'Admin or tenant privileges are required.'

    def has_permission(self, request, view):
        return _is_authenticated(request) and has_role(request.user, ROLE_ADMIN, ROLE_TENANT)


class IsOwnerOrAdmin(BasePermission):
    """
    Object-level permission: admins may access any object; other authenticated
    users only objects they own.

    Ownership is determined by the attributes listed in ``view.owner_fields``
    (default: ``user``, ``tenant``, ``owner``, ``uploaded_by``).

    Note: DRF only calls ``has_object_permission`` from ``get_object()`` (generic
    views) or an explicit ``self.check_object_permissions(request, obj)``.
    """

    message = 'You do not have permission to access this resource.'
    default_owner_fields = ('user', 'tenant', 'owner', 'uploaded_by')

    def has_permission(self, request, view):
        return _is_authenticated(request)

    def has_object_permission(self, request, view, obj):
        owner_fields = getattr(view, 'owner_fields', None) or self.default_owner_fields
        return is_owner_or_admin(request.user, obj, owner_fields)


class IsPublicReadOnly(BasePermission):
    """
    Allow unauthenticated GET/HEAD/OPTIONS requests (public read).
    Write operations require authentication.
    """

    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return True
        return _is_authenticated(request)
