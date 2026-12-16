"""
Centralised, server-side role resolution for NeoScape.

Single source of truth
----------------------
The authoritative role for a user is ``accounts.Client.role`` in the backend
database, plus Django's ``is_staff`` / ``is_superuser`` flags (which always
imply admin). Nothing that a client can edit -- in particular the Supabase
``user_metadata`` claim, request bodies, or headers -- is ever consulted when
deciding what a user is allowed to do.

Every view, serializer and permission class should call the helpers in this
module instead of reading ``user.client.role`` directly.
"""

import logging

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from rest_framework.exceptions import PermissionDenied

logger = logging.getLogger(__name__)

ROLE_CUSTOMER = 'customer'
ROLE_TENANT = 'tenant'
ROLE_ADMIN = 'admin'

VALID_ROLES = frozenset({ROLE_CUSTOMER, ROLE_TENANT, ROLE_ADMIN})

# Roles that may be assigned automatically to a brand-new account. ``admin`` is
# deliberately excluded: only an existing, verified admin can grant it.
SELF_SERVICE_ROLES = frozenset({ROLE_CUSTOMER, ROLE_TENANT})

# Role reported for an authenticated user whose stored role is missing/invalid.
FALLBACK_ROLE = ROLE_CUSTOMER


def get_default_signup_role() -> str:
    """
    Role given to newly provisioned accounts.

    Configurable via ``settings.ACCOUNTS_DEFAULT_ROLE`` but can never be
    ``admin``; an unsafe or invalid value falls back to ``tenant``.
    """
    role = getattr(settings, 'ACCOUNTS_DEFAULT_ROLE', ROLE_TENANT)
    if role not in SELF_SERVICE_ROLES:
        logger.error(
            'ACCOUNTS_DEFAULT_ROLE=%r is not a self-service role; using %r.',
            role, ROLE_TENANT,
        )
        return ROLE_TENANT
    return role


def resolve_initial_role(app_metadata) -> str:
    """
    Decide the role for an account the first time the backend sees it.

    Only Supabase ``app_metadata`` is considered (it is writable solely with the
    service-role key, never by the end user). Even then, ``admin`` is never
    granted from a token -- admin must be assigned through
    :func:`assign_role` by an existing admin (or by an operator via the
    ``user_roles`` management command).
    """
    requested = None
    if isinstance(app_metadata, dict):
        requested = app_metadata.get('role')

    if requested in SELF_SERVICE_ROLES:
        return requested
    if requested == ROLE_ADMIN:
        logger.warning(
            'Ignoring admin role in app_metadata during account provisioning; '
            'admin must be granted by an existing admin.'
        )
    return get_default_signup_role()


def _get_client(user):
    try:
        return user.client
    except (ObjectDoesNotExist, AttributeError):
        return None


def get_user_role(user):
    """
    Return the verified role for ``user``.

    * ``None`` for anonymous / missing users.
    * ``'admin'`` for Django staff or superusers.
    * Otherwise the role stored on the ``Client`` profile, falling back to
      ``'customer'`` (least privilege) if missing or invalid.
    """
    if user is None or not getattr(user, 'is_authenticated', False):
        return None
    if getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False):
        return ROLE_ADMIN

    client = _get_client(user)
    role = getattr(client, 'role', None)
    if role in VALID_ROLES:
        return role
    return FALLBACK_ROLE


def has_role(user, *roles) -> bool:
    return get_user_role(user) in roles


def is_admin(user) -> bool:
    return get_user_role(user) == ROLE_ADMIN


def is_tenant(user) -> bool:
    return get_user_role(user) == ROLE_TENANT


def is_owner(user, obj, owner_fields=('user', 'tenant', 'owner', 'uploaded_by')) -> bool:
    """True if ``user`` is referenced by any of ``owner_fields`` on ``obj``."""
    if user is None or not getattr(user, 'is_authenticated', False) or obj is None:
        return False
    if isinstance(owner_fields, str):
        owner_fields = (owner_fields,)
    for field in owner_fields:
        # Compare primary keys via ``<field>_id`` when available to avoid a query.
        owner_id = getattr(obj, f'{field}_id', None)
        if owner_id is not None:
            if owner_id == user.pk:
                return True
            continue
        owner = getattr(obj, field, None)
        if owner is not None and getattr(owner, 'pk', None) == user.pk:
            return True
    return False


def is_owner_or_admin(user, obj, owner_fields=('user', 'tenant', 'owner', 'uploaded_by')) -> bool:
    return is_admin(user) or is_owner(user, obj, owner_fields)


def assign_role(target_user, new_role, *, actor=None, system=False):
    """
    Change ``target_user``'s role.

    Only an existing verified admin (``actor``) may change roles. ``system=True``
    is reserved for trusted server-side code paths that never act on client
    input (e.g. management commands run by an operator).
    """
    from .models import Client

    if new_role not in VALID_ROLES:
        raise ValueError(f'Invalid role {new_role!r}.')
    if not system and not is_admin(actor):
        raise PermissionDenied('Only an admin can change user roles.')

    client, _ = Client.objects.get_or_create(
        user=target_user,
        defaults={'mobile_no': '', 'role': FALLBACK_ROLE, 'image': ''},
    )
    if client.role != new_role:
        old_role = client.role
        client.role = new_role
        client.save(update_fields=['role'])
        logger.warning(
            'Role change: user=%s %s -> %s (by %s)',
            target_user.pk, old_role, new_role,
            'system' if system else getattr(actor, 'pk', None),
        )
    return client
