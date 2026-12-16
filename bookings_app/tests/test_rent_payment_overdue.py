"""
Unit and API tests for dynamic RentPayment overdue status detection (Bug #11).

Run ONLY against the isolated in-memory database:

    uv run --offline --link-mode=copy --python 3.12 --with-requirements requirements.txt python manage.py test --settings=bookings.settings_test
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Client
from accounts.tests import make_supabase_token
from bookings_app.models import RentPayment, RentSchedule


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


class RentPaymentEffectiveStatusTests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        self.schedule = RentSchedule.objects.create(
            room_name='Room 201',
            tenant_name='Bob Tenant',
            tenant_email='bob@example.com',
            monthly_rent=Decimal('1000.00'),
            due_day=15,
            start_date=date(2026, 1, 1),
            status='active',
        )

    def test_due_today_and_future_pending_payments_report_pending(self):
        today = date(2026, 5, 15)
        due_today = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=today,
            amount=Decimal('1000.00'),
            status='pending',
        )
        due_future = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=today + timedelta(days=10),
            amount=Decimal('1000.00'),
            status='pending',
        )

        with patch('django.utils.timezone.localdate', return_value=today):
            self.assertEqual(due_today.effective_status, 'pending')
            self.assertEqual(due_future.effective_status, 'pending')
            self.assertCountEqual(
                list(RentPayment.objects.pending().values_list('id', flat=True)),
                [due_today.id, due_future.id],
            )
            self.assertCountEqual(
                list(RentPayment.objects.with_status('pending').values_list('id', flat=True)),
                [due_today.id, due_future.id],
            )
            self.assertEqual(RentPayment.objects.overdue().count(), 0)
            self.assertEqual(RentPayment.objects.with_status('overdue').count(), 0)

    def test_past_due_pending_payment_reports_overdue_and_filters_accurately(self):
        today = date(2026, 5, 16)
        past_pending = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 5, 15),
            amount=Decimal('1000.00'),
            status='pending',
        )
        future_pending = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 6, 15),
            amount=Decimal('1000.00'),
            status='pending',
        )

        with patch('django.utils.timezone.localdate', return_value=today):
            self.assertEqual(past_pending.effective_status, 'overdue')
            self.assertEqual(str(past_pending), 'Payment 2026-05-15 - overdue')
            self.assertEqual(future_pending.effective_status, 'pending')
            self.assertEqual(
                list(RentPayment.objects.overdue().values_list('id', flat=True)),
                [past_pending.id],
            )
            self.assertEqual(
                list(RentPayment.objects.with_status('overdue').values_list('id', flat=True)),
                [past_pending.id],
            )
            self.assertEqual(
                list(RentPayment.objects.pending().values_list('id', flat=True)),
                [future_pending.id],
            )
            self.assertEqual(
                list(RentPayment.objects.with_status('pending').values_list('id', flat=True)),
                [future_pending.id],
            )

    def test_paid_and_partial_payments_keep_status_when_due_date_is_past(self):
        today = date(2026, 5, 20)
        past_paid = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 4, 15),
            paid_date=date(2026, 4, 15),
            amount=Decimal('1000.00'),
            paid_amount=Decimal('1000.00'),
            status='paid',
        )
        past_partial = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 5, 15),
            amount=Decimal('1000.00'),
            paid_amount=Decimal('400.00'),
            status='partial',
        )

        with patch('django.utils.timezone.localdate', return_value=today):
            self.assertEqual(past_paid.effective_status, 'paid')
            self.assertEqual(past_partial.effective_status, 'partial')
            self.assertEqual(RentPayment.objects.overdue().count(), 0)
            self.assertEqual(RentPayment.objects.pending().count(), 0)
            self.assertEqual(
                list(RentPayment.objects.with_status('paid').values_list('id', flat=True)),
                [past_paid.id],
            )
            self.assertEqual(
                list(RentPayment.objects.with_status('partial').values_list('id', flat=True)),
                [past_partial.id],
            )

    def test_advancing_date_transitions_existing_pending_without_corrupting_paid(self):
        due_day = date(2026, 5, 15)
        unpaid = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=due_day,
            amount=Decimal('1000.00'),
            status='pending',
        )
        paid = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 4, 15),
            paid_date=date(2026, 4, 14),
            amount=Decimal('1000.00'),
            paid_amount=Decimal('1000.00'),
            status='paid',
        )

        with patch('django.utils.timezone.localdate', return_value=due_day):
            self.assertEqual(unpaid.effective_status, 'pending')
            self.assertEqual(paid.effective_status, 'paid')

        with patch('django.utils.timezone.localdate', return_value=due_day + timedelta(days=1)):
            self.assertEqual(unpaid.effective_status, 'overdue')
            self.assertEqual(paid.effective_status, 'paid')


class RentPaymentOverdueAPITests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        self.client = APIClient()
        self.admin_sub = str(uuid.uuid4())
        self.tenant_sub = str(uuid.uuid4())

        self.admin = User.objects.create(username=self.admin_sub, email='admin@example.com')
        Client.objects.create(user=self.admin, role='admin', mobile_no='', image='')

        self.tenant = User.objects.create(username=self.tenant_sub, email='tenant@example.com')
        Client.objects.create(user=self.tenant, role='tenant', mobile_no='', image='')

        self.admin_token = make_supabase_token(sub=self.admin_sub, email='admin@example.com')
        self.tenant_token = make_supabase_token(sub=self.tenant_sub, email='tenant@example.com')

        self.today = date(2026, 5, 15)
        self.schedule = RentSchedule.objects.create(
            room_name='Room 301',
            tenant_name='Tenant User',
            tenant_email='tenant@example.com',
            tenant_user=self.tenant,
            monthly_rent=Decimal('950.00'),
            due_day=15,
            start_date=date(2026, 2, 1),
            status='active',
        )

        # Past-due paid payment (should stay 'paid')
        self.past_paid = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 2, 15),
            paid_date=date(2026, 2, 15),
            amount=Decimal('950.00'),
            paid_amount=Decimal('950.00'),
            status='paid',
        )
        # Past-due payment still stored as 'pending' (stale string)
        self.past_stale_pending = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 3, 15),
            amount=Decimal('950.00'),
            status='pending',
        )
        # Past-due payment already stored as 'overdue'
        self.past_stored_overdue = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 4, 15),
            amount=Decimal('950.00'),
            status='overdue',
        )
        # Due today (should report 'pending')
        self.due_today_pending = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=self.today,
            amount=Decimal('950.00'),
            status='pending',
        )
        # Future due date (should report 'pending')
        self.future_pending = RentPayment.objects.create(
            schedule=self.schedule,
            due_date=date(2026, 6, 15),
            amount=Decimal('950.00'),
            status='pending',
        )

    def test_admin_schedule_list_and_detail_report_effective_statuses(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.admin_token}')
        with patch('django.utils.timezone.localdate', return_value=self.today):
            list_res = self.client.get('/api/bookings/rent-schedules/')
            detail_res = self.client.get(f'/api/bookings/rent-schedules/{self.schedule.id}/')

        self.assertEqual(list_res.status_code, 200)
        self.assertEqual(detail_res.status_code, 200)

        for payload in (list_res.json()['data'][0], detail_res.json()['data']):
            status_by_id = {p['id']: p['status'] for p in payload['payment_history']}
            self.assertEqual(status_by_id[self.past_paid.id], 'paid')
            self.assertEqual(status_by_id[self.past_stale_pending.id], 'overdue')
            self.assertEqual(status_by_id[self.past_stored_overdue.id], 'overdue')
            self.assertEqual(status_by_id[self.due_today_pending.id], 'pending')
            self.assertEqual(status_by_id[self.future_pending.id], 'pending')

    def test_admin_schedule_payment_status_filter(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.admin_token}')
        with patch('django.utils.timezone.localdate', return_value=self.today):
            overdue_res = self.client.get('/api/bookings/rent-schedules/?payment_status=overdue')
            pending_res = self.client.get('/api/bookings/rent-schedules/?payment_status=pending')

        self.assertEqual(overdue_res.status_code, 200)
        overdue_ids = [p['id'] for p in overdue_res.json()['data'][0]['payment_history']]
        self.assertCountEqual(overdue_ids, [self.past_stale_pending.id, self.past_stored_overdue.id])

        self.assertEqual(pending_res.status_code, 200)
        pending_ids = [p['id'] for p in pending_res.json()['data'][0]['payment_history']]
        self.assertCountEqual(pending_ids, [self.due_today_pending.id, self.future_pending.id])

    def test_admin_payments_endpoint_filtering(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.admin_token}')
        url = f'/api/bookings/rent-schedules/{self.schedule.id}/payments/'
        with patch('django.utils.timezone.localdate', return_value=self.today):
            all_res = self.client.get(url)
            overdue_res = self.client.get(f'{url}?status=overdue')
            pending_res = self.client.get(f'{url}?status=pending')
            paid_res = self.client.get(f'{url}?status=paid')
            invalid_res = self.client.get(f'{url}?status=unknown')

        self.assertEqual(all_res.status_code, 200)
        self.assertEqual(len(all_res.json()['data']), 5)

        self.assertEqual(overdue_res.status_code, 200)
        overdue_data = overdue_res.json()['data']
        self.assertCountEqual(
            [p['id'] for p in overdue_data],
            [self.past_stale_pending.id, self.past_stored_overdue.id],
        )
        self.assertTrue(all(p['status'] == 'overdue' for p in overdue_data))

        self.assertEqual(pending_res.status_code, 200)
        pending_data = pending_res.json()['data']
        self.assertCountEqual(
            [p['id'] for p in pending_data],
            [self.due_today_pending.id, self.future_pending.id],
        )
        self.assertTrue(all(p['status'] == 'pending' for p in pending_data))

        self.assertEqual(paid_res.status_code, 200)
        self.assertEqual([p['id'] for p in paid_res.json()['data']], [self.past_paid.id])

        self.assertEqual(invalid_res.status_code, 400)

    def test_tenant_my_rent_schedules_reports_overdue_and_preserves_paid(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.tenant_token}')
        with patch('django.utils.timezone.localdate', return_value=self.today):
            res = self.client.get('/api/bookings/my-rent-schedules/')
            overdue_res = self.client.get('/api/bookings/my-rent-schedules/?payment_status=overdue')
            pending_res = self.client.get('/api/bookings/my-rent-schedules/?payment_status=pending')

        self.assertEqual(res.status_code, 200)
        status_by_id = {p['id']: p['status'] for p in res.json()['data'][0]['payment_history']}
        self.assertEqual(status_by_id[self.past_paid.id], 'paid')
        self.assertEqual(status_by_id[self.past_stale_pending.id], 'overdue')
        self.assertEqual(status_by_id[self.past_stored_overdue.id], 'overdue')
        self.assertEqual(status_by_id[self.due_today_pending.id], 'pending')
        self.assertEqual(status_by_id[self.future_pending.id], 'pending')

        # Ensure stale DB row was also synced without altering the paid record
        self.past_stale_pending.refresh_from_db()
        self.past_paid.refresh_from_db()
        self.assertEqual(self.past_stale_pending.status, 'overdue')
        self.assertEqual(self.past_paid.status, 'paid')

        self.assertEqual(overdue_res.status_code, 200)
        self.assertCountEqual(
            [p['id'] for p in overdue_res.json()['data'][0]['payment_history']],
            [self.past_stale_pending.id, self.past_stored_overdue.id],
        )
        self.assertEqual(pending_res.status_code, 200)
        self.assertCountEqual(
            [p['id'] for p in pending_res.json()['data'][0]['payment_history']],
            [self.due_today_pending.id, self.future_pending.id],
        )
