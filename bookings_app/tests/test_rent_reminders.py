"""
Unit, management-command, and API tests for month-boundary and short-month
rent reminder calculation (Bug #10).

Run ONLY against the isolated in-memory database:

    uv run --offline --link-mode=copy --python 3.12 --with-requirements requirements.txt python manage.py test --settings=bookings.settings_test
"""

import uuid
from datetime import date
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import Client
from accounts.tests import make_supabase_token
from bookings_app.models import RentPayment, RentSchedule
from bookings_app.services.rent_reminders import (
    get_candidate_due_dates,
    get_clamped_due_date,
    is_cycle_paid,
)


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


class RentReminderHelperTests(SimpleTestCase):
    def test_clamped_due_date_short_months_and_leap_years(self):
        self.assertEqual(get_clamped_due_date(2025, 2, 31), date(2025, 2, 28))
        self.assertEqual(get_clamped_due_date(2024, 2, 31), date(2024, 2, 29))
        self.assertEqual(get_clamped_due_date(2026, 4, 31), date(2026, 4, 30))
        self.assertEqual(get_clamped_due_date(2025, 2, 29), date(2025, 2, 28))
        self.assertEqual(get_clamped_due_date(2024, 2, 29), date(2024, 2, 29))
        self.assertEqual(get_clamped_due_date(2026, 4, 30), date(2026, 4, 30))
        self.assertEqual(get_clamped_due_date(2026, 1, 0), date(2026, 1, 1))

    def test_candidate_due_dates_across_year_boundaries(self):
        # Dec -> Jan rollover
        self.assertEqual(
            get_candidate_due_dates(1, date(2025, 12, 27)),
            [date(2025, 11, 1), date(2025, 12, 1), date(2026, 1, 1)],
        )
        # Jan -> Dec rollover
        self.assertEqual(
            get_candidate_due_dates(31, date(2026, 1, 1)),
            [date(2025, 12, 31), date(2026, 1, 31), date(2026, 2, 28)],
        )


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class SendRentRemindersCommandTests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        mail.outbox.clear()

    def _create_schedule(self, **overrides):
        defaults = {
            'room_name': 'Room 101',
            'tenant_name': 'Alice Tenant',
            'tenant_email': 'alice@example.com',
            'monthly_rent': Decimal('850.00'),
            'due_day': 1,
            'start_date': date(2023, 1, 1),
            'status': 'active',
        }
        defaults.update(overrides)
        return RentSchedule.objects.create(**defaults)

    def _run_command_on(self, mock_today):
        stdout = StringIO()
        with patch('django.utils.timezone.localdate', return_value=mock_today):
            call_command('send_rent_reminders', stdout=stdout)
        return stdout.getvalue()

    def test_due_on_1st_and_2nd_triggers_due_soon_before_month_end(self):
        self._create_schedule(room_name='Room 1', due_day=1, tenant_email='due1@example.com')
        self._create_schedule(room_name='Room 2', due_day=2, tenant_email='due2@example.com')

        # 5 days before Feb 1 (Jan 27) -> Room 1 gets 5-day upcoming reminder
        self._run_command_on(date(2026, 1, 27))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['due1@example.com'])
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('February 01, 2026', mail.outbox[0].body)

        # 5 days before Feb 2 (Jan 28) -> Room 2 gets 5-day upcoming reminder
        mail.outbox.clear()
        self._run_command_on(date(2026, 1, 28))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['due2@example.com'])
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('February 02, 2026', mail.outbox[0].body)

        # 1 day before Feb 1 (Jan 31) -> Room 1 gets 1-day upcoming reminder
        mail.outbox.clear()
        self._run_command_on(date(2026, 1, 31))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['due1@example.com'])
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('February 01, 2026', mail.outbox[0].body)

    def test_dec_to_jan_year_rollover_upcoming_reminders(self):
        self._create_schedule(room_name='Room Dec1', due_day=1, tenant_email='dec1@example.com')
        self._create_schedule(room_name='Room Dec2', due_day=2, tenant_email='dec2@example.com')

        # Dec 27 -> 5 days before Jan 1 of next year
        self._run_command_on(date(2025, 12, 27))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['dec1@example.com'])
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('January 01, 2026', mail.outbox[0].body)

        # Dec 28 -> 5 days before Jan 2 of next year
        mail.outbox.clear()
        self._run_command_on(date(2025, 12, 28))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['dec2@example.com'])
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('January 02, 2026', mail.outbox[0].body)

        # Dec 31 -> 1 day before Jan 1 of next year
        mail.outbox.clear()
        self._run_command_on(date(2025, 12, 31))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['dec1@example.com'])
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('January 01, 2026', mail.outbox[0].body)

    def test_due_on_31st_triggers_overdue_on_1st_of_next_month(self):
        self._create_schedule(room_name='Room 31', due_day=31, tenant_email='due31@example.com')

        # Feb 1 -> Jan 31 is 1 day overdue
        self._run_command_on(date(2026, 2, 1))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('[OVERDUE]', mail.outbox[0].subject)
        self.assertIn('January 31, 2026', mail.outbox[0].body)

        # Jan 1 -> Dec 31 of previous year is 1 day overdue
        mail.outbox.clear()
        self._run_command_on(date(2026, 1, 1))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('[OVERDUE]', mail.outbox[0].subject)
        self.assertIn('December 31, 2025', mail.outbox[0].body)

    def test_short_month_clamping_non_leap_feb_leap_feb_and_april(self):
        self._create_schedule(room_name='Room Clamped', due_day=31, tenant_email='clamp@example.com')

        # Non-leap Feb 2025 (clamped to Feb 28)
        self._run_command_on(date(2025, 2, 23))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('February 28, 2025', mail.outbox[0].body)

        mail.outbox.clear()
        self._run_command_on(date(2025, 3, 1))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('[OVERDUE]', mail.outbox[0].subject)
        self.assertIn('February 28, 2025', mail.outbox[0].body)

        # Leap Feb 2024 (clamped to Feb 29)
        mail.outbox.clear()
        self._run_command_on(date(2024, 2, 24))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('February 29, 2024', mail.outbox[0].body)

        mail.outbox.clear()
        self._run_command_on(date(2024, 3, 1))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('[OVERDUE]', mail.outbox[0].subject)
        self.assertIn('February 29, 2024', mail.outbox[0].body)

        # April 2026 (clamped to Apr 30)
        mail.outbox.clear()
        self._run_command_on(date(2026, 4, 25))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('[UPCOMING]', mail.outbox[0].subject)
        self.assertIn('April 30, 2026', mail.outbox[0].body)

        mail.outbox.clear()
        self._run_command_on(date(2026, 5, 1))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('[OVERDUE]', mail.outbox[0].subject)
        self.assertIn('April 30, 2026', mail.outbox[0].body)

    def test_already_paid_cycle_suppresses_only_that_cycle(self):
        schedule_feb_paid = self._create_schedule(
            room_name='Room Feb Paid',
            due_day=1,
            tenant_email='febpaid@example.com',
        )
        RentPayment.objects.create(
            schedule=schedule_feb_paid,
            due_date=date(2026, 2, 1),
            amount=Decimal('850.00'),
            paid_amount=Decimal('850.00'),
            status='paid',
        )

        # Paid Jan cycle must NOT suppress unpaid Feb 1 reminder
        schedule_jan_paid = self._create_schedule(
            room_name='Room Jan Paid',
            due_day=1,
            tenant_email='janpaid@example.com',
        )
        RentPayment.objects.create(
            schedule=schedule_jan_paid,
            due_date=date(2026, 1, 1),
            amount=Decimal('850.00'),
            paid_amount=Decimal('850.00'),
            status='paid',
        )

        # Pending/partial payment for Feb cycle must NOT suppress reminder
        schedule_partial = self._create_schedule(
            room_name='Room Partial',
            due_day=1,
            tenant_email='partial@example.com',
        )
        RentPayment.objects.create(
            schedule=schedule_partial,
            due_date=date(2026, 2, 1),
            amount=Decimal('850.00'),
            paid_amount=Decimal('200.00'),
            status='partial',
        )

        self._run_command_on(date(2026, 1, 27))
        recipients = sorted(msg.to[0] for msg in mail.outbox)
        self.assertEqual(recipients, ['janpaid@example.com', 'partial@example.com'])

    def test_already_paid_previous_month_suppresses_overdue_reminder(self):
        schedule = self._create_schedule(
            room_name='Room 31 Paid',
            due_day=31,
            tenant_email='paid31@example.com',
        )
        RentPayment.objects.create(
            schedule=schedule,
            due_date=date(2026, 1, 31),
            amount=Decimal('850.00'),
            paid_amount=Decimal('850.00'),
            status='paid',
        )

        self._run_command_on(date(2026, 2, 1))
        self.assertEqual(len(mail.outbox), 0)

    def test_respects_schedule_bounds_active_status_and_no_duplicates(self):
        # Start date is Feb 1 -> Jan 31 due date is before start_date and must be skipped
        self._create_schedule(
            room_name='Room Not Started',
            due_day=31,
            start_date=date(2026, 2, 1),
            tenant_email='notstarted@example.com',
        )
        # End date is Jan 15 -> Jan 31 due date is after end_date and must be skipped
        self._create_schedule(
            room_name='Room Ended',
            due_day=31,
            start_date=date(2025, 1, 1),
            end_date=date(2026, 1, 15),
            tenant_email='ended@example.com',
        )
        # Inactive schedule -> skipped
        self._create_schedule(
            room_name='Room Inactive',
            due_day=31,
            status='ended',
            tenant_email='inactive@example.com',
        )
        # Active schedule -> receives exactly 1 email
        self._create_schedule(
            room_name='Room Active',
            due_day=31,
            tenant_email='active@example.com',
        )

        self._run_command_on(date(2026, 2, 1))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['active@example.com'])


class RentReminderAPIMonthBoundaryTests(TestCase):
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

    def test_admin_and_tenant_reminder_views_across_month_boundary(self):
        schedule = RentSchedule.objects.create(
            room_name='Room Boundary',
            tenant_name='Tenant User',
            tenant_email='tenant@example.com',
            tenant_user=self.tenant,
            monthly_rent=Decimal('900.00'),
            due_day=1,
            start_date=date(2025, 1, 1),
            status='active',
        )
        # Mark Dec 2025 paid so only Jan 1, 2026 is returned on Dec 27, 2025
        RentPayment.objects.create(
            schedule=schedule,
            due_date=date(2025, 12, 1),
            amount=Decimal('900.00'),
            paid_amount=Decimal('900.00'),
            status='paid',
        )

        with patch('django.utils.timezone.localdate', return_value=date(2025, 12, 27)):
            self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.admin_token}')
            admin_res = self.client.get('/api/bookings/rent-reminders/')
            self.assertEqual(admin_res.status_code, 200)
            admin_data = admin_res.json()['data']
            self.assertEqual(len(admin_data), 1)
            self.assertEqual(admin_data[0]['dueDate'], '2026-01-01')
            self.assertEqual(admin_data[0]['id'], f'rent-{schedule.id}-2026-01')

            self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.tenant_token}')
            tenant_res = self.client.get('/api/bookings/my-rent-reminders/')
            self.assertEqual(tenant_res.status_code, 200)
            tenant_data = tenant_res.json()['data']
            self.assertEqual(len(tenant_data), 1)
            self.assertEqual(tenant_data[0]['dueDate'], '2026-01-01')
            self.assertEqual(tenant_data[0]['daysUntilDue'], 5)
            self.assertFalse(tenant_data[0]['isOverdue'])
