"""
Tests for storage configuration, health check endpoint, and safe error responses.

Run ONLY against the isolated in-memory database:

    uv run --offline --link-mode=copy --python 3.12 --with-requirements requirements.txt python manage.py test --settings=bookings.settings_test
"""

import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import stripe
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

import bookings.settings as base_settings
from accounts.models import Client
from accounts.tests import make_supabase_token
from bookings_app.models import (
    ChatChannel,
    ReferencingApplication,
    RentPayment,
    RentSchedule,
)
from rooms.models import Room


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


class DeploymentReadinessTests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def test_storage_settings_use_modern_storages_without_legacy_conflicts(self):
        self.assertFalse(hasattr(base_settings, 'STATICFILES_STORAGE'))
        self.assertFalse(hasattr(base_settings, 'DEFAULT_FILE_STORAGE'))
        self.assertIn('default', base_settings.STORAGES)
        self.assertIn('staticfiles', base_settings.STORAGES)

    def test_health_endpoints_return_200_without_auth_and_without_redirect(self):
        self.client.credentials()
        for path in ('/health', '/health/'):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200, resp.content)
                data = resp.json()
                self.assertEqual(data.get('status'), 'ok')
                self.assertIn('timestamp', data)

    @override_settings(
        SECURE_SSL_REDIRECT=True,
        SECURE_REDIRECT_EXEMPT=[r'^health/?$'],
    )
    def test_health_endpoints_exempt_from_ssl_redirect(self):
        self.client.credentials()
        for path in ('/health', '/health/'):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(resp.json().get('status'), 'ok')

    def test_health_endpoint_not_throttled(self):
        self.client.credentials()
        for _ in range(40):
            resp = self.client.get('/health')
            self.assertEqual(resp.status_code, 200)


class SafeErrorHandlingTests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        cache.clear()
        self.client = APIClient()

        self.admin_sub = str(uuid.uuid4())
        self.admin = User.objects.create(username=self.admin_sub, email='admin@neoscape.test')
        Client.objects.create(user=self.admin, role='admin', mobile_no='', image='')

        self.tenant_sub = str(uuid.uuid4())
        self.tenant = User.objects.create(username=self.tenant_sub, email='tenant@neoscape.test')
        Client.objects.create(user=self.tenant, role='tenant', mobile_no='', image='')

        self.room = Room.objects.create(
            name='Room 101',
            type='apartment',
            price=Decimal('900.00'),
            location='NeoScape Court',
            max_guests=2,
            bedrooms=1,
            bathrooms=1,
            size=40,
            available=True,
        )
        self.channel = ChatChannel.objects.create(
            tenant=self.tenant,
            admin=self.admin,
            property_name='NeoScape Court',
        )
        self.application = ReferencingApplication.objects.create(
            token='safe-err-token-123',
            property_room=self.room,
            landlord_user=self.admin,
            applicant_name='Jane Doe',
            applicant_email='jane@example.com',
            status='submitted',
        )
        self.schedule = RentSchedule.objects.create(
            room_name='Room 101',
            tenant_name='Tenant',
            tenant_email='tenant@neoscape.test',
            monthly_rent=Decimal('900.00'),
            start_date=date(2026, 1, 1),
            tenant_user=self.tenant,
        )
        self.payment = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 2, 1),
            amount=Decimal('900.00'),
            status='pending',
        )

    def _auth(self, sub):
        token = make_supabase_token(sub=sub)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    @override_settings(NEOSCAPE_API_KEY='test-groq-key')
    def test_generate_agreement_hides_raw_exception(self):
        self._auth(self.admin_sub)
        mock_client = MagicMock()
        mock_client.chat.completions.create.side_effect = RuntimeError('INTERNAL_AI_SECRET_123')
        with patch('openai.OpenAI', return_value=mock_client):
            with self.assertLogs('bookings_app.views', level='ERROR') as logs:
                resp = self.client.post(
                    '/api/bookings/generate-agreement/',
                    {'channel_id': self.channel.id},
                    format='json',
                )
        self.assertEqual(resp.status_code, 500)
        body = resp.content.decode('utf-8')
        self.assertNotIn('INTERNAL_AI_SECRET_123', body)
        self.assertTrue(any('INTERNAL_AI_SECRET_123' in entry for entry in logs.output))

    def test_generate_referencing_report_hides_raw_exception(self):
        self._auth(self.admin_sub)
        with patch(
            'bookings_app.services.report_generator.generate_referencing_report_pdf',
            side_effect=RuntimeError('INTERNAL_PDF_SECRET_456'),
        ):
            with self.assertLogs('bookings_app.views', level='ERROR') as logs:
                resp = self.client.post(
                    f'/api/bookings/referencing/{self.application.id}/report/',
                    {},
                    format='json',
                )
        self.assertEqual(resp.status_code, 500)
        body = resp.content.decode('utf-8')
        self.assertNotIn('INTERNAL_PDF_SECRET_456', body)
        self.assertTrue(any('INTERNAL_PDF_SECRET_456' in entry for entry in logs.output))

    def test_stripe_checkout_hides_raw_exception(self):
        self._auth(self.tenant_sub)
        with patch(
            'bookings_app.services.stripe_services.create_checkout_session',
            side_effect=RuntimeError('INTERNAL_STRIPE_SECRET_789'),
        ):
            with self.assertLogs('bookings_app.views', level='ERROR') as logs:
                resp = self.client.post(
                    '/api/bookings/stripe/checkout/',
                    {'payment_id': self.payment.id},
                    format='json',
                )
        self.assertEqual(resp.status_code, 500)
        body = resp.content.decode('utf-8')
        self.assertNotIn('INTERNAL_STRIPE_SECRET_789', body)
        self.assertTrue(any('INTERNAL_STRIPE_SECRET_789' in entry for entry in logs.output))

    @override_settings(STRIPE_SECRET_KEY='sk_test_123')
    def test_stripe_payment_success_hides_raw_stripe_and_unexpected_errors(self):
        self._auth(self.tenant_sub)

        with patch(
            'stripe.checkout.Session.retrieve',
            side_effect=stripe.error.InvalidRequestError('No such session cs_secret_param', param='id'),
        ):
            with self.assertLogs('bookings_app.views', level='WARNING') as logs:
                resp_400 = self.client.get('/api/bookings/stripe/success/?session_id=cs_bad')
        self.assertEqual(resp_400.status_code, 400)
        self.assertNotIn('cs_secret_param', resp_400.content.decode('utf-8'))
        self.assertTrue(any('cs_bad' in entry for entry in logs.output))

        with patch(
            'stripe.checkout.Session.retrieve',
            side_effect=RuntimeError('INTERNAL_STRIPE_CRASH_999'),
        ):
            with self.assertLogs('bookings_app.views', level='ERROR') as logs:
                resp_500 = self.client.get('/api/bookings/stripe/success/?session_id=cs_bad')
        self.assertEqual(resp_500.status_code, 500)
        self.assertNotIn('INTERNAL_STRIPE_CRASH_999', resp_500.content.decode('utf-8'))
        self.assertTrue(any('INTERNAL_STRIPE_CRASH_999' in entry for entry in logs.output))

    def test_invalid_bearer_token_does_not_leak_pyjwt_details(self):
        self.client.credentials(HTTP_AUTHORIZATION='Bearer not.a.valid-jwt')
        with self.assertLogs('accounts.authentication', level='WARNING'):
            resp = self.client.get('/api/me')
        self.assertEqual(resp.status_code, 401)
        detail = str(resp.json().get('detail', ''))
        self.assertEqual(detail, 'Invalid token header.')
