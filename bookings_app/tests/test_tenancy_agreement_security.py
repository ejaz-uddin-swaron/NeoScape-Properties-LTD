"""
Security tests for TenancyAgreement list, detail, status-transition, and signing endpoints.

Run ONLY against the isolated in-memory database:

    uv run --offline --link-mode=copy --python 3.12 --with-requirements requirements.txt python manage.py test --settings=bookings.settings_test
"""

import uuid

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Client
from accounts.tests import make_supabase_token
from bookings_app.models import ChatChannel, TenancyAgreement

VALID_SIGNATURE_SVG = '<svg viewBox="0 0 200 80"><path d="M10 10 L100 50" stroke="#000" fill="none"/></svg>'


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


class TenancyAgreementSecurityAPITests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        self.client = APIClient()
        self.owner_sub = str(uuid.uuid4())
        self.other_tenant_sub = str(uuid.uuid4())
        self.customer_sub = str(uuid.uuid4())
        self.admin_sub = str(uuid.uuid4())

        self.owner = User.objects.create(username=self.owner_sub)
        Client.objects.create(user=self.owner, role='tenant', mobile_no='', image='')

        self.other_tenant = User.objects.create(username=self.other_tenant_sub)
        Client.objects.create(user=self.other_tenant, role='tenant', mobile_no='', image='')

        self.customer = User.objects.create(username=self.customer_sub)
        Client.objects.create(user=self.customer, role='customer', mobile_no='', image='')

        self.admin = User.objects.create(username=self.admin_sub)
        Client.objects.create(user=self.admin, role='admin', mobile_no='', image='')

        self.channel = ChatChannel.objects.create(tenant=self.owner, property_name='Flat 1')
        self.agreement = TenancyAgreement.objects.create(
            channel=self.channel,
            tenant=self.owner,
            property_name='Flat 1',
            agreement_text='# Tenancy Agreement',
            status='draft',
        )

        self.list_url = '/api/bookings/agreements/'
        self.detail_url = f'/api/bookings/agreements/{self.agreement.id}/'
        self.sign_url = f'/api/bookings/agreements/{self.agreement.id}/sign/'

    def _auth(self, sub, user_metadata=None):
        token = make_supabase_token(sub=sub, user_metadata=user_metadata)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    def test_unauthenticated_requests_rejected(self):
        self.client.credentials()
        for method, url, payload in (
            ('get', self.list_url, None),
            ('get', self.detail_url, None),
            ('patch', self.detail_url, {'status': 'rejected'}),
            ('put', self.detail_url, {'agreement_text': '# Tampered'}),
            ('delete', self.detail_url, None),
        ):
            with self.subTest(method=method, url=url):
                fn = getattr(self.client, method)
                resp = fn(url, payload, format='json') if payload is not None else fn(url)
                self.assertIn(resp.status_code, (401, 403), resp.content)

    def test_non_owner_users_forbidden_across_all_methods_and_transitions(self):
        non_owners = [
            ('other_tenant', self.other_tenant_sub, None),
            ('other_tenant_forged_admin_metadata', self.other_tenant_sub, {'role': 'admin'}),
            ('customer', self.customer_sub, None),
        ]

        for label, sub, metadata in non_owners:
            self._auth(sub, user_metadata=metadata)

            with self.subTest(actor=label, check='detail_get'):
                resp = self.client.get(self.detail_url)
                self.assertEqual(resp.status_code, 403, resp.content)

            for patch_payload in (
                {'status': 'rejected'},
                {'status': 'signed'},
                {'status': 'draft'},
                {'agreement_text': '# Tampered text'},
                {'status': 'rejected', 'agreement_text': '# Tampered text'},
            ):
                with self.subTest(actor=label, check='detail_patch', payload=patch_payload):
                    resp = self.client.patch(self.detail_url, patch_payload, format='json')
                    self.assertEqual(resp.status_code, 403, resp.content)

            with self.subTest(actor=label, check='detail_put'):
                resp = self.client.put(
                    self.detail_url,
                    {'agreement_text': '# Replaced by attacker', 'status': 'draft'},
                    format='json',
                )
                self.assertEqual(resp.status_code, 403, resp.content)

            with self.subTest(actor=label, check='detail_delete'):
                resp = self.client.delete(self.detail_url)
                self.assertEqual(resp.status_code, 403, resp.content)

            with self.subTest(actor=label, check='channel_list_query'):
                resp = self.client.get(f'{self.list_url}?channel_id={self.channel.id}')
                self.assertEqual(resp.status_code, 403, resp.content)

        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.status, 'draft')
        self.assertEqual(self.agreement.agreement_text, '# Tenancy Agreement')

    def test_other_tenant_list_does_not_leak_owner_agreement(self):
        self._auth(self.other_tenant_sub)
        resp = self.client.get(self.list_url)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['data'], [])

    def test_owner_tenant_allowed_reads_and_reject_only_on_draft(self):
        self._auth(self.owner_sub)

        resp_detail = self.client.get(self.detail_url)
        self.assertEqual(resp_detail.status_code, 200, resp_detail.content)
        self.assertEqual(resp_detail.json()['data']['id'], self.agreement.id)

        resp_list = self.client.get(self.list_url)
        self.assertEqual(resp_list.status_code, 200, resp_list.content)
        self.assertEqual([item['id'] for item in resp_list.json()['data']], [self.agreement.id])

        resp_channel_list = self.client.get(f'{self.list_url}?channel_id={self.channel.id}')
        self.assertEqual(resp_channel_list.status_code, 200, resp_channel_list.content)
        self.assertEqual([item['id'] for item in resp_channel_list.json()['data']], [self.agreement.id])

        resp_reject = self.client.patch(self.detail_url, {'status': 'rejected'}, format='json')
        self.assertEqual(resp_reject.status_code, 200, resp_reject.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.status, 'rejected')

        # Owner tenant cannot re-open a rejected agreement back to draft.
        resp_reopen = self.client.patch(self.detail_url, {'status': 'draft'}, format='json')
        self.assertEqual(resp_reopen.status_code, 403, resp_reopen.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.status, 'rejected')

    def test_owner_tenant_cannot_reject_signed_agreement(self):
        self.agreement.status = 'signed'
        self.agreement.tenant_signed = True
        self.agreement.admin_signed = True
        self.agreement.save()

        self._auth(self.owner_sub)
        resp = self.client.patch(self.detail_url, {'status': 'rejected'}, format='json')
        self.assertEqual(resp.status_code, 400, resp.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.status, 'signed')

    def test_owner_tenant_forbidden_from_admin_actions_and_forging_fields(self):
        self._auth(self.owner_sub)

        for payload in (
            {'status': 'signed'},
            {'agreement_text': '# Lower rent to £1'},
            {'status': 'rejected', 'agreement_text': '# Lower rent to £1'},
            {'status': 'rejected', 'admin_signed': True},
            {'tenant_signed': True},
        ):
            with self.subTest(payload=payload):
                resp = self.client.patch(self.detail_url, payload, format='json')
                self.assertEqual(resp.status_code, 403, resp.content)
                self.agreement.refresh_from_db()
                self.assertEqual(self.agreement.status, 'draft')
                self.assertEqual(self.agreement.agreement_text, '# Tenancy Agreement')
                self.assertFalse(self.agreement.admin_signed)
                self.assertFalse(self.agreement.tenant_signed)

        resp_put = self.client.put(
            self.detail_url,
            {'agreement_text': '# Tenant overwrote terms', 'status': 'draft'},
            format='json',
        )
        self.assertEqual(resp_put.status_code, 403, resp_put.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.agreement_text, '# Tenancy Agreement')

        resp_delete = self.client.delete(self.detail_url)
        self.assertEqual(resp_delete.status_code, 403, resp_delete.content)
        self.assertTrue(TenancyAgreement.objects.filter(pk=self.agreement.id).exists())

    def test_signing_rejected_agreement_returns_400_for_owner_and_403_for_non_owner(self):
        self.agreement.status = 'rejected'
        self.agreement.save(update_fields=['status'])

        self._auth(self.other_tenant_sub)
        resp_other = self.client.post(
            self.sign_url,
            {'signature_svg': VALID_SIGNATURE_SVG},
            format='json',
        )
        self.assertEqual(resp_other.status_code, 403, resp_other.content)

        self._auth(self.owner_sub)
        resp_owner = self.client.post(
            self.sign_url,
            {'signature_svg': VALID_SIGNATURE_SVG},
            format='json',
        )
        self.assertEqual(resp_owner.status_code, 400, resp_owner.content)
        self.agreement.refresh_from_db()
        self.assertFalse(self.agreement.tenant_signed)
        self.assertEqual(self.agreement.status, 'rejected')

    def test_verified_admin_can_read_patch_put_and_delete(self):
        self._auth(self.admin_sub)

        resp_list = self.client.get(self.list_url)
        self.assertEqual(resp_list.status_code, 200, resp_list.content)
        self.assertEqual([item['id'] for item in resp_list.json()['data']], [self.agreement.id])

        resp_detail = self.client.get(self.detail_url)
        self.assertEqual(resp_detail.status_code, 200, resp_detail.content)

        resp_patch_text = self.client.patch(
            self.detail_url,
            {'agreement_text': '# Updated terms'},
            format='json',
        )
        self.assertEqual(resp_patch_text.status_code, 200, resp_patch_text.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.agreement_text, '# Updated terms')

        resp_patch_reject = self.client.patch(self.detail_url, {'status': 'rejected'}, format='json')
        self.assertEqual(resp_patch_reject.status_code, 200, resp_patch_reject.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.status, 'rejected')

        resp_patch_reopen = self.client.patch(self.detail_url, {'status': 'draft'}, format='json')
        self.assertEqual(resp_patch_reopen.status_code, 200, resp_patch_reopen.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.status, 'draft')

        resp_patch_invalid = self.client.patch(self.detail_url, {'status': 'bogus'}, format='json')
        self.assertEqual(resp_patch_invalid.status_code, 400, resp_patch_invalid.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.status, 'draft')

        resp_put = self.client.put(
            self.detail_url,
            {'agreement_text': '# Replaced terms', 'status': 'draft'},
            format='json',
        )
        self.assertEqual(resp_put.status_code, 200, resp_put.content)
        self.agreement.refresh_from_db()
        self.assertEqual(self.agreement.agreement_text, '# Replaced terms')
        self.assertEqual(self.agreement.status, 'draft')

        resp_delete = self.client.delete(self.detail_url)
        self.assertEqual(resp_delete.status_code, 200, resp_delete.content)
        self.assertFalse(TenancyAgreement.objects.filter(pk=self.agreement.id).exists())
