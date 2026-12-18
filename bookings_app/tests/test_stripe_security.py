"""
Security tests for Stripe webhook signature verification, rent payment ownership,
duplicate-payment rejection, and server-side checkout redirect URLs.

Run ONLY against the isolated in-memory database:

    uv run --offline --link-mode=copy --python 3.12 --with-requirements requirements.txt python manage.py test --settings=bookings.settings_test
"""

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import stripe
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import Client
from accounts.tests import make_supabase_token
from bookings_app.models import RentPayment, RentSchedule, TenantAssignment
from rooms.models import Room


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


class StripeSecurityAPITests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        self.client = APIClient()
        self.tenant_a_sub = str(uuid.uuid4())
        self.tenant_b_sub = str(uuid.uuid4())
        self.admin_sub = str(uuid.uuid4())

        self.tenant_a = User.objects.create(username=self.tenant_a_sub)
        Client.objects.create(user=self.tenant_a, role='tenant', mobile_no='', image='')

        self.tenant_b = User.objects.create(username=self.tenant_b_sub)
        Client.objects.create(user=self.tenant_b, role='tenant', mobile_no='', image='')

        self.admin = User.objects.create(username=self.admin_sub)
        Client.objects.create(user=self.admin, role='admin', mobile_no='', image='')

        self.schedule_b = RentSchedule.objects.create(
            room_name='Room 101',
            tenant_name='Tenant B',
            tenant_email='tenantb@example.com',
            monthly_rent=Decimal('950.00'),
            start_date=date(2026, 1, 1),
            tenant_user=self.tenant_b,
        )
        self.payment_b = RentPayment.objects.create(
            schedule=self.schedule_b,
            due_date=date(2026, 2, 1),
            amount=Decimal('950.00'),
            status='pending',
        )

        self.room = Room.objects.create(
            name='Studio 2',
            type='apartment',
            price=Decimal('800.00'),
            location='London',
            max_guests=2,
            bedrooms=1,
            bathrooms=1,
            size=35,
        )
        self.assignment_b = TenantAssignment.objects.create(
            tenant=self.tenant_b,
            room=self.room,
            property_name='London',
            start_date=date(2026, 1, 1),
            monthly_rent=Decimal('800.00'),
        )
        self.assignment_schedule_b = RentSchedule.objects.create(
            room_name='Studio 2',
            tenant_name='Tenant B',
            monthly_rent=Decimal('800.00'),
            start_date=date(2026, 1, 1),
            tenant_user=None,
            assignment=self.assignment_b,
        )
        self.assignment_payment_b = RentPayment.objects.create(
            schedule=self.assignment_schedule_b,
            due_date=date(2026, 2, 1),
            amount=Decimal('800.00'),
            status='pending',
        )

        self.unowned_schedule = RentSchedule.objects.create(
            room_name='Orphan Room',
            tenant_name='Unknown',
            tenant_email='',
            monthly_rent=Decimal('700.00'),
            start_date=date(2026, 1, 1),
            tenant_user=None,
            assignment=None,
        )
        self.unowned_payment = RentPayment.objects.create(
            schedule=self.unowned_schedule,
            due_date=date(2026, 2, 1),
            amount=Decimal('700.00'),
            status='pending',
        )

        self.checkout_url = '/api/bookings/stripe/checkout/'
        self.webhook_url = '/api/bookings/stripe/webhook/'
        self.success_url = '/api/bookings/stripe/success/'

    def _auth(self, sub, user_metadata=None):
        token = make_supabase_token(sub=sub, user_metadata=user_metadata)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    # ── Webhook Signature Security (#7) ───────────────────────────────────

    def test_webhook_missing_or_blank_secret_fails_closed_500(self):
        self.client.credentials()
        for secret in ('', '   ', None):
            with self.subTest(secret=secret), override_settings(STRIPE_WEBHOOK_SECRET=secret):
                with self.assertLogs('bookings_app.views', level='CRITICAL') as logs:
                    resp = self.client.post(
                        self.webhook_url,
                        data=b'{"type":"checkout.session.completed","data":{"object":{"client_reference_id":"'
                        + str(self.payment_b.id).encode()
                        + b'"}}}',
                        content_type='application/json',
                    )
                self.assertEqual(resp.status_code, 500, resp.content)
                self.assertTrue(any('STRIPE_WEBHOOK_SECRET' in msg for msg in logs.output))
                self.payment_b.refresh_from_db()
                self.assertEqual(self.payment_b.status, 'pending')

    @override_settings(STRIPE_WEBHOOK_SECRET='whsec_test_secret')
    def test_webhook_missing_signature_returns_400(self):
        self.client.credentials()
        resp = self.client.post(
            self.webhook_url,
            data=b'{"type":"checkout.session.completed"}',
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.payment_b.refresh_from_db()
        self.assertEqual(self.payment_b.status, 'pending')

    @override_settings(STRIPE_WEBHOOK_SECRET='whsec_test_secret')
    @patch('stripe.Webhook.construct_event')
    def test_webhook_invalid_signature_returns_400(self, mock_construct):
        mock_construct.side_effect = stripe.error.SignatureVerificationError('bad sig', 't=1,v1=bad')
        self.client.credentials()
        resp = self.client.post(
            self.webhook_url,
            data=b'{"type":"checkout.session.completed"}',
            content_type='application/json',
            HTTP_STRIPE_SIGNATURE='t=1,v1=bad',
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.payment_b.refresh_from_db()
        self.assertEqual(self.payment_b.status, 'pending')

    @override_settings(STRIPE_WEBHOOK_SECRET='whsec_test_secret')
    @patch('stripe.Webhook.construct_event')
    def test_webhook_invalid_payload_returns_400(self, mock_construct):
        mock_construct.side_effect = ValueError('Invalid JSON payload')
        self.client.credentials()
        resp = self.client.post(
            self.webhook_url,
            data=b'not-json',
            content_type='application/json',
            HTTP_STRIPE_SIGNATURE='t=1,v1=sig',
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.payment_b.refresh_from_db()
        self.assertEqual(self.payment_b.status, 'pending')

    @override_settings(STRIPE_WEBHOOK_SECRET='whsec_test_secret')
    @patch('stripe.Webhook.construct_event')
    def test_webhook_valid_signature_marks_payment_paid(self, mock_construct):
        raw_payload = b'{"id":"evt_1","type":"checkout.session.completed"}'
        mock_construct.return_value = SimpleNamespace(
            type='checkout.session.completed',
            data=SimpleNamespace(
                object=SimpleNamespace(
                    client_reference_id=str(self.payment_b.id),
                    metadata={'payment_id': str(self.payment_b.id)},
                    payment_intent='pi_test_123',
                )
            ),
        )
        self.client.credentials()
        resp = self.client.post(
            self.webhook_url,
            data=raw_payload,
            content_type='application/json',
            HTTP_STRIPE_SIGNATURE='t=12345,v1=validsig',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        mock_construct.assert_called_once_with(raw_payload, 't=12345,v1=validsig', 'whsec_test_secret')

        self.payment_b.refresh_from_db()
        self.assertEqual(self.payment_b.status, 'paid')
        self.assertEqual(self.payment_b.paid_amount, self.payment_b.amount)
        self.assertEqual(self.payment_b.payment_method, 'stripe')
        self.assertEqual(self.payment_b.stripe_payment_intent_id, 'pi_test_123')

    # ── Checkout & Payment Success Ownership / Redirects (#8) ─────────────

    def test_unauthenticated_checkout_and_success_rejected(self):
        self.client.credentials()
        checkout_resp = self.client.post(self.checkout_url, {'payment_id': self.payment_b.id}, format='json')
        self.assertIn(checkout_resp.status_code, (401, 403), checkout_resp.content)

        success_resp = self.client.get(f'{self.success_url}?session_id=cs_test_1')
        self.assertIn(success_resp.status_code, (401, 403), success_resp.content)

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    @patch('stripe.checkout.Session.create')
    def test_other_user_cannot_checkout_someone_elses_rent(self, mock_create):
        for metadata in (None, {'role': 'admin'}):
            with self.subTest(metadata=metadata):
                self._auth(self.tenant_a_sub, user_metadata=metadata)
                resp = self.client.post(
                    self.checkout_url,
                    {'payment_id': self.payment_b.id},
                    format='json',
                )
                self.assertEqual(resp.status_code, 403, resp.content)
                mock_create.assert_not_called()

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    @patch('stripe.checkout.Session.retrieve')
    def test_other_user_cannot_confirm_someone_elses_payment_success(self, mock_retrieve):
        mock_retrieve.return_value = SimpleNamespace(
            payment_status='paid',
            client_reference_id=str(self.payment_b.id),
            metadata={'payment_id': str(self.payment_b.id)},
            payment_intent='pi_other_user',
        )
        for metadata in (None, {'role': 'admin'}):
            with self.subTest(metadata=metadata):
                self._auth(self.tenant_a_sub, user_metadata=metadata)
                resp = self.client.get(f'{self.success_url}?session_id=cs_test_other')
                self.assertEqual(resp.status_code, 403, resp.content)
                self.payment_b.refresh_from_db()
                self.assertEqual(self.payment_b.status, 'pending')

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    @patch('stripe.checkout.Session.create')
    def test_unowned_rent_record_rejected_for_non_admin(self, mock_create):
        self._auth(self.tenant_a_sub)
        resp = self.client.post(
            self.checkout_url,
            {'payment_id': self.unowned_payment.id},
            format='json',
        )
        self.assertEqual(resp.status_code, 403, resp.content)
        mock_create.assert_not_called()

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    @patch('stripe.checkout.Session.create')
    def test_already_paid_rent_rejected_at_checkout(self, mock_create):
        self.payment_b.status = 'paid'
        self.payment_b.save(update_fields=['status'])

        self._auth(self.tenant_b_sub)
        resp = self.client.post(
            self.checkout_url,
            {'payment_id': self.payment_b.id},
            format='json',
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        mock_create.assert_not_called()

    @override_settings(
        FRONTEND_URL='https://trusted.neoscape.test/',
        STRIPE_SECRET_KEY='sk_test_123',
    )
    @patch('stripe.checkout.Session.create')
    def test_client_supplied_redirect_urls_ignored_and_frontend_url_used(self, mock_create):
        mock_create.return_value = SimpleNamespace(
            id='cs_test_owner',
            url='https://checkout.stripe.com/c/pay/cs_test_owner',
        )
        self._auth(self.tenant_b_sub)
        resp = self.client.post(
            self.checkout_url,
            {
                'payment_id': self.payment_b.id,
                'success_url': 'https://evil.example/ok',
                'cancel_url': 'https://evil.example/cancel',
            },
            format='json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        mock_create.assert_called_once()
        kwargs = mock_create.call_args.kwargs
        self.assertTrue(kwargs['success_url'].startswith('https://trusted.neoscape.test/'))
        self.assertTrue(kwargs['cancel_url'].startswith('https://trusted.neoscape.test/'))
        self.assertNotIn('evil.example', kwargs['success_url'])
        self.assertNotIn('evil.example', kwargs['cancel_url'])

    @override_settings(
        FRONTEND_URL='https://trusted.neoscape.test/',
        STRIPE_SECRET_KEY='sk_test_123',
    )
    @patch('stripe.checkout.Session.create')
    def test_assignment_owner_can_checkout_own_rent(self, mock_create):
        mock_create.return_value = SimpleNamespace(
            id='cs_test_assign',
            url='https://checkout.stripe.com/c/pay/cs_test_assign',
        )
        self._auth(self.tenant_b_sub)
        resp = self.client.post(
            self.checkout_url,
            {'payment_id': self.assignment_payment_b.id},
            format='json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        mock_create.assert_called_once()

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    @patch('stripe.checkout.Session.retrieve')
    def test_owner_can_confirm_own_payment_success(self, mock_retrieve):
        mock_retrieve.return_value = SimpleNamespace(
            payment_status='paid',
            client_reference_id=str(self.payment_b.id),
            metadata={'payment_id': str(self.payment_b.id)},
            payment_intent='pi_owner_ok',
        )
        self._auth(self.tenant_b_sub)
        resp = self.client.get(f'{self.success_url}?session_id=cs_test_ok')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.payment_b.refresh_from_db()
        self.assertEqual(self.payment_b.status, 'paid')
        self.assertEqual(self.payment_b.stripe_payment_intent_id, 'pi_owner_ok')

    @override_settings(
        FRONTEND_URL='https://trusted.neoscape.test',
        STRIPE_SECRET_KEY='sk_test_123',
    )
    @patch('stripe.checkout.Session.retrieve')
    @patch('stripe.checkout.Session.create')
    def test_verified_admin_can_checkout_and_confirm_payment(self, mock_create, mock_retrieve):
        mock_create.return_value = SimpleNamespace(
            id='cs_test_admin',
            url='https://checkout.stripe.com/c/pay/cs_test_admin',
        )
        mock_retrieve.return_value = SimpleNamespace(
            payment_status='paid',
            client_reference_id=str(self.payment_b.id),
            metadata={'payment_id': str(self.payment_b.id)},
            payment_intent='pi_admin_ok',
        )
        self._auth(self.admin_sub)
        checkout_resp = self.client.post(
            self.checkout_url,
            {'payment_id': self.payment_b.id},
            format='json',
        )
        self.assertEqual(checkout_resp.status_code, 200, checkout_resp.content)

        success_resp = self.client.get(f'{self.success_url}?session_id=cs_test_admin')
        self.assertEqual(success_resp.status_code, 200, success_resp.content)
        self.payment_b.refresh_from_db()
        self.assertEqual(self.payment_b.status, 'paid')


class EmailLinkedTenantPaymentTests(TestCase):
    """A schedule linked to a tenant only by email must still be payable by that tenant."""

    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        self.client = APIClient()
        self.sub = str(uuid.uuid4())
        self.email = 'emailonly@example.com'
        self.user = User.objects.create(username=self.sub, email=self.email)
        Client.objects.create(user=self.user, role='tenant', mobile_no='', image='')

        self.other_sub = str(uuid.uuid4())
        self.other = User.objects.create(username=self.other_sub, email='someone-else@example.com')
        Client.objects.create(user=self.other, role='tenant', mobile_no='', image='')

        self.schedule = RentSchedule.objects.create(
            room_name='Room 5',
            tenant_name='Email Only',
            tenant_email='EmailOnly@Example.com',
            monthly_rent=Decimal('600.00'),
            start_date=date(2026, 1, 1),
            tenant_user=None,
        )
        self.payment = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 2, 1),
            amount=Decimal('600.00'),
            status='pending',
        )
        self.checkout_url = '/api/bookings/stripe/checkout/'

    def _auth(self, sub, email):
        token = make_supabase_token(sub=sub, email=email)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    @patch('stripe.checkout.Session.create')
    def test_tenant_matched_by_email_can_start_checkout(self, mock_create):
        mock_create.return_value = SimpleNamespace(id='cs_test_email', url='https://checkout.stripe.com/c/pay/cs_test_email')
        self._auth(self.sub, self.email)
        resp = self.client.post(self.checkout_url, {'payment_id': self.payment.id}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)
        mock_create.assert_called_once()

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    @patch('stripe.checkout.Session.create')
    def test_other_tenant_still_blocked(self, mock_create):
        self._auth(self.other_sub, 'someone-else@example.com')
        resp = self.client.post(self.checkout_url, {'payment_id': self.payment.id}, format='json')
        self.assertEqual(resp.status_code, 403, resp.content)
        mock_create.assert_not_called()

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    @patch('stripe.checkout.Session.create')
    def test_email_match_ignored_when_schedule_has_a_linked_user(self, mock_create):
        self.schedule.tenant_user = self.other
        self.schedule.save(update_fields=['tenant_user'])
        self._auth(self.sub, self.email)
        resp = self.client.post(self.checkout_url, {'payment_id': self.payment.id}, format='json')
        self.assertEqual(resp.status_code, 403, resp.content)
        mock_create.assert_not_called()
