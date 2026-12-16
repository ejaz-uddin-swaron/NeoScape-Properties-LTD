"""
Security tests for role resolution and admin privilege escalation.

Run ONLY against the isolated in-memory database:

    python manage.py test accounts --settings=bookings.settings_test
"""

import io
import time
import uuid

import jwt
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import Client
from accounts.permissions import (
    IsAdminOrTenantRole,
    IsAdminUserRole,
    IsOwnerOrAdmin,
    IsTenantRole,
)
from accounts.roles import (
    assign_role,
    get_default_signup_role,
    get_user_role,
    is_admin,
    is_owner_or_admin,
    resolve_initial_role,
)


def make_supabase_token(sub=None, email=None, user_metadata=None, app_metadata=None,
                        secret=None, exp_offset=3600):
    """Build a Supabase-style access token signed with the test JWT secret."""
    sub = sub or str(uuid.uuid4())
    now = int(time.time())
    payload = {
        'sub': sub,
        'email': email or f'{sub[:8]}@example.com',
        'aud': settings.SUPABASE_JWT_AUDIENCE,
        'iss': f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1",
        'role': 'authenticated',
        'iat': now,
        'exp': now + exp_offset,
        'user_metadata': user_metadata if user_metadata is not None else {},
        'app_metadata': app_metadata if app_metadata is not None else {'provider': 'email'},
    }
    return jwt.encode(payload, secret or settings.SUPABASE_JWT_SECRET, algorithm='HS256')


# Endpoints that must be admin-only, as (method, path).
ADMIN_ENDPOINTS = [
    ('get', '/api/auth/users/'),
    ('get', '/api/auth/profile/'),
    ('post', '/api/auth/manage-role/'),
    ('get', '/api/admin/stats'),
    ('get', '/api/rooms/'),
    ('get', '/api/bookings/'),
    ('get', '/api/bookings/tenant-assignments/'),
    ('get', '/api/bookings/rent-schedules/'),
    ('get', '/api/bookings/referencing/'),
]


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


class SupabaseAPITestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        self.client = APIClient()

    def auth(self, token):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    def call(self, method, path, data=None):
        return getattr(self.client, method)(path, data or {}, format='json')


class SelfAssignedAdminEscalationTests(SupabaseAPITestCase):
    """Critical Security Issue #1: role must never come from user_metadata."""

    def test_signup_with_user_metadata_admin_is_a_normal_tenant(self):
        sub = str(uuid.uuid4())
        self.auth(make_supabase_token(sub=sub, user_metadata={'role': 'admin', 'full_name': 'Mallory Evil'}))

        resp = self.client.get('/api/me')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['data']['user']['role'], 'tenant')

        user = User.objects.get(username=sub)
        self.assertEqual(user.client.role, 'tenant')
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        # Cosmetic metadata is still applied.
        self.assertEqual((user.first_name, user.last_name), ('Mallory', 'Evil'))

    def test_signup_with_user_metadata_admin_gets_403_on_admin_endpoints(self):
        self.auth(make_supabase_token(user_metadata={'role': 'admin'}))
        for method, path in ADMIN_ENDPOINTS:
            with self.subTest(method=method, path=path):
                resp = self.call(method, path)
                self.assertEqual(resp.status_code, 403, f'{method.upper()} {path}: {resp.content!r}')

    def test_verify_endpoint_reports_tenant_not_admin(self):
        self.auth(make_supabase_token(user_metadata={'role': 'admin'}))
        resp = self.client.get('/api/auth/verify')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['data']['user']['role'], 'tenant')

    def test_tenant_cannot_self_promote_via_manage_role(self):
        sub = str(uuid.uuid4())
        self.auth(make_supabase_token(sub=sub, user_metadata={'role': 'admin'}))
        self.client.get('/api/me')  # provision
        user = User.objects.get(username=sub)

        resp = self.call('post', '/api/auth/manage-role/', {'user_id': user.id, 'role': 'admin'})
        self.assertEqual(resp.status_code, 403)
        user.client.refresh_from_db()
        self.assertEqual(user.client.role, 'tenant')

    def test_existing_tenant_cannot_escalate_by_editing_user_metadata_later(self):
        sub = str(uuid.uuid4())
        self.auth(make_supabase_token(sub=sub))
        self.assertEqual(self.client.get('/api/me').json()['data']['user']['role'], 'tenant')

        # supabase.auth.updateUser({ data: { role: 'admin' } }) -> new token
        self.auth(make_supabase_token(sub=sub, user_metadata={'role': 'admin', 'is_admin': True}))
        self.assertEqual(self.client.get('/api/me').json()['data']['user']['role'], 'tenant')
        self.assertEqual(self.client.get('/api/auth/users/').status_code, 403)

    def test_admin_in_app_metadata_is_not_honoured_at_provisioning(self):
        self.auth(make_supabase_token(app_metadata={'provider': 'email', 'role': 'admin'}))
        self.assertEqual(self.client.get('/api/me').json()['data']['user']['role'], 'tenant')
        self.assertEqual(self.client.get('/api/auth/users/').status_code, 403)

    def test_non_admin_app_metadata_role_is_honoured(self):
        self.auth(make_supabase_token(
            app_metadata={'provider': 'email', 'role': 'customer'},
            user_metadata={'role': 'admin'},
        ))
        self.assertEqual(self.client.get('/api/me').json()['data']['user']['role'], 'customer')

    def test_non_string_metadata_does_not_crash_auth(self):
        self.auth(make_supabase_token(user_metadata={'full_name': ['x'], 'role': {'$ne': None}}))
        resp = self.client.get('/api/me')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['data']['user']['role'], 'tenant')

    def test_forged_token_is_rejected(self):
        self.auth(make_supabase_token(user_metadata={'role': 'admin'}, secret='attacker-secret'))
        self.assertEqual(self.client.get('/api/auth/users/').status_code, 401)

    def test_expired_token_is_rejected(self):
        self.auth(make_supabase_token(exp_offset=-60))
        self.assertEqual(self.client.get('/api/me').status_code, 401)

    def test_unauthenticated_admin_endpoint_is_401(self):
        self.assertEqual(self.client.get('/api/auth/users/').status_code, 401)


class AdminRoleManagementTests(SupabaseAPITestCase):
    """Only an existing verified admin may elevate another user's role."""

    def setUp(self):
        super().setUp()
        self.admin_sub = str(uuid.uuid4())
        admin_user = User.objects.create(username=self.admin_sub, email='admin@example.com')
        Client.objects.create(user=admin_user, role='admin', mobile_no='', image='')

        self.target_sub = str(uuid.uuid4())
        self.target = User.objects.create(username=self.target_sub, email='target@example.com')
        Client.objects.create(user=self.target, role='tenant', mobile_no='', image='')

    def test_verified_admin_can_access_admin_endpoints(self):
        # Even if the admin's own user_metadata says otherwise, the DB role wins.
        self.auth(make_supabase_token(sub=self.admin_sub, user_metadata={'role': 'customer'}))
        for method, path in [('get', '/api/auth/users/'), ('get', '/api/admin/stats')]:
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path).status_code, 200)

    def test_verified_admin_can_promote_user(self):
        self.auth(make_supabase_token(sub=self.admin_sub))
        resp = self.call('post', '/api/auth/manage-role/', {'user_id': self.target.id, 'role': 'admin'})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.target.client.refresh_from_db()
        self.assertEqual(self.target.client.role, 'admin')

        self.auth(make_supabase_token(sub=self.target_sub))
        self.assertEqual(self.client.get('/api/auth/users/').status_code, 200)

    def test_manage_role_rejects_invalid_role(self):
        self.auth(make_supabase_token(sub=self.admin_sub))
        resp = self.call('post', '/api/auth/manage-role/', {'user_id': self.target.id, 'role': 'superadmin'})
        self.assertEqual(resp.status_code, 400)

    def test_staff_user_is_admin(self):
        staff_sub = str(uuid.uuid4())
        User.objects.create(username=staff_sub, is_staff=True)
        self.auth(make_supabase_token(sub=staff_sub))
        self.assertEqual(self.client.get('/api/auth/users/').status_code, 200)
        self.assertEqual(self.client.get('/api/me').json()['data']['user']['role'], 'admin')


class RoleHelperUnitTests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def _user(self, role=None, **kwargs):
        user = User.objects.create(username=str(uuid.uuid4()), **kwargs)
        if role is not None:
            Client.objects.create(user=user, role=role, mobile_no='', image='')
        return user

    def test_get_user_role(self):
        self.assertIsNone(get_user_role(None))
        self.assertIsNone(get_user_role(AnonymousUser()))
        self.assertEqual(get_user_role(self._user()), 'customer')  # no profile
        self.assertEqual(get_user_role(self._user('tenant')), 'tenant')
        self.assertEqual(get_user_role(self._user('admin')), 'admin')
        self.assertEqual(get_user_role(self._user('bogus')), 'customer')
        self.assertEqual(get_user_role(self._user('tenant', is_staff=True)), 'admin')
        self.assertEqual(get_user_role(self._user(is_superuser=True)), 'admin')

    def test_resolve_initial_role_never_returns_admin(self):
        self.assertEqual(resolve_initial_role({'role': 'admin'}), 'tenant')
        self.assertEqual(resolve_initial_role({'role': 'customer'}), 'customer')
        self.assertEqual(resolve_initial_role({'role': 'tenant'}), 'tenant')
        self.assertEqual(resolve_initial_role({}), 'tenant')
        self.assertEqual(resolve_initial_role(None), 'tenant')
        self.assertEqual(resolve_initial_role('admin'), 'tenant')

    @override_settings(ACCOUNTS_DEFAULT_ROLE='admin')
    def test_default_role_setting_cannot_be_admin(self):
        self.assertEqual(get_default_signup_role(), 'tenant')
        self.assertEqual(resolve_initial_role({}), 'tenant')

    @override_settings(ACCOUNTS_DEFAULT_ROLE='customer')
    def test_default_role_setting_customer(self):
        self.assertEqual(resolve_initial_role({}), 'customer')

    def test_assign_role_requires_admin_actor(self):
        target = self._user('tenant')
        with self.assertRaises(PermissionDenied):
            assign_role(target, 'admin', actor=self._user('tenant'))
        with self.assertRaises(PermissionDenied):
            assign_role(target, 'admin', actor=None)
        with self.assertRaises(PermissionDenied):
            assign_role(target, 'admin', actor=target)
        target.client.refresh_from_db()
        self.assertEqual(target.client.role, 'tenant')

        assign_role(target, 'admin', actor=self._user('admin'))
        target.client.refresh_from_db()
        self.assertEqual(target.client.role, 'admin')

    def test_assign_role_validates_role(self):
        with self.assertRaises(ValueError):
            assign_role(self._user('tenant'), 'root', actor=self._user('admin'))

    def test_is_owner_or_admin(self):
        owner = self._user('tenant')
        other = self._user('tenant')
        admin = self._user('admin')

        class Obj:
            def __init__(self, tenant):
                self.tenant = tenant
                self.tenant_id = tenant.pk if tenant else None

        obj = Obj(owner)
        self.assertTrue(is_owner_or_admin(owner, obj, 'tenant'))
        self.assertFalse(is_owner_or_admin(other, obj, 'tenant'))
        self.assertTrue(is_owner_or_admin(admin, obj, 'tenant'))
        self.assertFalse(is_owner_or_admin(other, Obj(None), 'tenant'))
        self.assertFalse(is_owner_or_admin(AnonymousUser(), obj, 'tenant'))
        self.assertTrue(is_admin(admin))

    def test_permission_classes(self):
        factory = APIRequestFactory()
        tenant, customer, admin = self._user('tenant'), self._user('customer'), self._user('admin')

        def req(user):
            r = factory.get('/')
            r.user = user
            return r

        cases = [
            (IsAdminUserRole, {admin: True, tenant: False, customer: False}),
            (IsTenantRole, {admin: False, tenant: True, customer: False}),
            (IsAdminOrTenantRole, {admin: True, tenant: True, customer: False}),
        ]
        for perm_cls, expected in cases:
            for user, allowed in expected.items():
                with self.subTest(perm=perm_cls.__name__, role=user.client.role):
                    self.assertEqual(perm_cls().has_permission(req(user), None), allowed)
            self.assertFalse(perm_cls().has_permission(req(AnonymousUser()), None))

        class View:
            owner_fields = ('tenant',)

        class Obj:
            tenant_id = tenant.pk

        perm = IsOwnerOrAdmin()
        self.assertTrue(perm.has_object_permission(req(tenant), View(), Obj()))
        self.assertTrue(perm.has_object_permission(req(admin), View(), Obj()))
        self.assertFalse(perm.has_object_permission(req(customer), View(), Obj()))
        self.assertFalse(perm.has_permission(req(AnonymousUser()), View()))


class OwnershipEnforcementAPITests(SupabaseAPITestCase):
    """Views refactored onto is_owner_or_admin keep tenant data isolated."""

    def setUp(self):
        super().setUp()
        from bookings_app.models import ChatChannel, TenancyAgreement

        self.owner_sub, self.other_sub, self.admin_sub = (str(uuid.uuid4()) for _ in range(3))
        self.owner = User.objects.create(username=self.owner_sub)
        Client.objects.create(user=self.owner, role='tenant', mobile_no='', image='')
        other = User.objects.create(username=self.other_sub)
        Client.objects.create(user=other, role='tenant', mobile_no='', image='')
        admin = User.objects.create(username=self.admin_sub)
        Client.objects.create(user=admin, role='admin', mobile_no='', image='')

        self.channel = ChatChannel.objects.create(tenant=self.owner, property_name='Flat 1')
        self.agreement = TenancyAgreement.objects.create(
            channel=self.channel, tenant=self.owner, property_name='Flat 1',
            agreement_text='# Agreement', status='draft',
        )

    def test_other_tenant_cannot_read_channel_or_agreement(self):
        self.auth(make_supabase_token(sub=self.other_sub, user_metadata={'role': 'admin'}))
        self.assertEqual(self.client.get(f'/api/bookings/channels/{self.channel.id}/messages/').status_code, 403)
        self.assertEqual(self.client.get(f'/api/bookings/agreements/{self.agreement.id}/').status_code, 403)

    def test_other_tenant_cannot_reject_someone_elses_agreement(self):
        self.auth(make_supabase_token(sub=self.other_sub))
        resp = self.call('patch', f'/api/bookings/agreements/{self.agreement.id}/', {'status': 'rejected'})
        self.assertEqual(resp.status_code, 403)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.status, 'draft')

    def test_owner_and_admin_can_access(self):
        for sub in (self.owner_sub, self.admin_sub):
            with self.subTest(sub=sub):
                self.auth(make_supabase_token(sub=sub))
                self.assertEqual(self.client.get(f'/api/bookings/channels/{self.channel.id}/messages/').status_code, 200)
                self.assertEqual(self.client.get(f'/api/bookings/agreements/{self.agreement.id}/').status_code, 200)


class UserRolesCommandTests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def test_operator_can_bootstrap_admin(self):
        user = User.objects.create(username=str(uuid.uuid4()), email='ops@example.com')
        Client.objects.create(user=user, role='tenant', mobile_no='', image='')
        out = io.StringIO()
        call_command('user_roles', 'set', 'ops@example.com', 'admin', stdout=out)
        self.assertIn('role set to admin', out.getvalue())
        user.client.refresh_from_db()
        self.assertEqual(user.client.role, 'admin')
