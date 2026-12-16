from datetime import timedelta
from decimal import Decimal
import os
import tempfile
from unittest.mock import patch
import uuid

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from django.contrib.auth.models import User
from rest_framework.test import APIClient

from accounts.models import Client
from accounts.tests import make_supabase_token
from rooms.models import Room
from bookings_app.models import ReferencingApplication, TenantAssignment


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


class TenantReferencingTests(TestCase):
    def setUp(self):
        self.landlord = User.objects.create_user(username='landlord', email='landlord@neoscape.com', password='password')
        self.room = Room.objects.create(
            name='Room 101',
            type='villa',
            price=1200.00,
            location='NeoScape House',
            max_guests=4,
            bedrooms=2,
            bathrooms=2,
            size=120,
            available=True
        )

    def test_referencing_creation_and_defaults(self):
        """Test default values on creation of referencing application."""
        app = ReferencingApplication.objects.create(
            token='test_token_123',
            property_room=self.room,
            landlord_user=self.landlord,
            applicant_name='John Doe',
            applicant_email='john@example.com'
        )
        self.assertEqual(app.status, 'invited')
        self.assertEqual(app.decision, 'pending')
        self.assertFalse(app.ccj_iva_found)
        self.assertEqual(app.missed_payments, 0)
        self.assertFalse(app.is_archived_or_deleted)

    def test_gdpr_purge_logic(self):
        """Verify that eligible data is deleted and active/recent disputes are retained."""
        from bookings_app.management.commands.purge_referencing_data import Command as PurgeCommand

        now = timezone.now()
        
        # App 1: Tenancy ended 13 months ago (Eligible for deletion)
        app_ended_long_ago = ReferencingApplication.objects.create(
            token='token_ended_long_ago',
            property_room=self.room,
            landlord_user=self.landlord,
            applicant_name='Old Tenant',
            applicant_email='old@example.com',
            tenancy_end_date=(now - timedelta(days=395)).date(),
            legal_dispute_active=False
        )

        # App 2: Tenancy ended 3 months ago (Should NOT be deleted)
        app_ended_recent = ReferencingApplication.objects.create(
            token='token_ended_recent',
            property_room=self.room,
            landlord_user=self.landlord,
            applicant_name='Recent Tenant',
            applicant_email='recent@example.com',
            tenancy_end_date=(now - timedelta(days=90)).date(),
            legal_dispute_active=False
        )

        # App 3: Tenancy ended 13 months ago but has active legal dispute (Should NOT be deleted)
        app_active_dispute = ReferencingApplication.objects.create(
            token='token_active_dispute',
            property_room=self.room,
            landlord_user=self.landlord,
            applicant_name='Dispute Tenant',
            applicant_email='dispute@example.com',
            tenancy_end_date=(now - timedelta(days=395)).date(),
            legal_dispute_active=True
        )

        # App 4: Legal dispute resolved 7 months ago (Eligible for deletion)
        app_dispute_resolved = ReferencingApplication.objects.create(
            token='token_dispute_resolved',
            property_room=self.room,
            landlord_user=self.landlord,
            applicant_name='Resolved Tenant',
            applicant_email='resolved@example.com',
            legal_dispute_active=False,
            resolved_at=now - timedelta(days=210)
        )

        # App 5: Legal dispute resolved 2 months ago (Should NOT be deleted)
        app_dispute_resolved_recent = ReferencingApplication.objects.create(
            token='token_dispute_resolved_recent',
            property_room=self.room,
            landlord_user=self.landlord,
            applicant_name='Resolved Recent Tenant',
            applicant_email='resolved_recent@example.com',
            legal_dispute_active=False,
            resolved_at=now - timedelta(days=60)
        )

        # Run purge command
        cmd = PurgeCommand()
        cmd.handle()

        # Check outcomes
        self.assertFalse(ReferencingApplication.objects.filter(id=app_ended_long_ago.id).exists())
        self.assertTrue(ReferencingApplication.objects.filter(id=app_ended_recent.id).exists())
        self.assertTrue(ReferencingApplication.objects.filter(id=app_active_dispute.id).exists())
        self.assertFalse(ReferencingApplication.objects.filter(id=app_dispute_resolved.id).exists())
        self.assertTrue(ReferencingApplication.objects.filter(id=app_dispute_resolved_recent.id).exists())


class ReferencingAccessControlAPITests(TestCase):
    """High Security Issue #3: strict admin/capability access control on referencing."""

    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        cache.clear()
        self.client = APIClient()

        self.admin_sub = str(uuid.uuid4())
        self.staff_sub = str(uuid.uuid4())
        self.tenant_sub = str(uuid.uuid4())
        self.customer_sub = str(uuid.uuid4())
        self.applicant_user_sub = str(uuid.uuid4())

        self.admin = User.objects.create(username=self.admin_sub, email='admin@neoscape.test')
        Client.objects.create(user=self.admin, role='admin', mobile_no='', image='')

        self.staff_admin = User.objects.create(
            username=self.staff_sub, email='staff@neoscape.test', is_staff=True
        )

        self.tenant = User.objects.create(username=self.tenant_sub, email='tenant@neoscape.test')
        Client.objects.create(user=self.tenant, role='tenant', mobile_no='', image='')

        self.customer = User.objects.create(username=self.customer_sub, email='customer@neoscape.test')
        Client.objects.create(user=self.customer, role='customer', mobile_no='', image='')

        self.applicant_user = User.objects.create(
            username=self.applicant_user_sub, email='applicant@example.com'
        )
        Client.objects.create(user=self.applicant_user, role='tenant', mobile_no='', image='')

        self.room = Room.objects.create(
            name='Suite 202',
            type='villa',
            price=Decimal('1200.00'),
            location='NeoScape House',
            max_guests=2,
            bedrooms=1,
            bathrooms=1,
            size=60,
            available=True,
        )

        self.app = ReferencingApplication.objects.create(
            token='submitted-token-123456',
            property_room=self.room,
            landlord_user=self.admin,
            applicant_name='Alice Applicant',
            applicant_email='applicant@example.com',
            applicant_phone='+447700900001',
            application_data={
                'annual_salary': '55000',
                'employer_name': 'Acme Corp',
                'passport_number': 'P1234567',
            },
            uploaded_documents=[{'file_url': 'https://example.com/id.pdf', 'file_name': 'id.pdf'}],
            credit_score=720,
            ccj_iva_found=False,
            missed_payments=0,
            ai_raw_check_result={'credit_score': 720, 'explanation': 'Strong credit profile'},
            report_pdf_url='referencing_reports/test_report.pdf',
            decision='pending',
            landlord_override_notes='Internal admin note',
            status='submitted',
        )

        self.invited_app = ReferencingApplication.objects.create(
            token='invited-token-654321',
            property_room=self.room,
            landlord_user=self.admin,
            applicant_name='Bob Invited',
            applicant_email='bob@example.com',
            applicant_phone='+447700900002',
            landlord_override_notes='Private landlord invite note',
            status='invited',
        )

        self.list_url = '/api/bookings/referencing/'
        self.detail_url = f'/api/bookings/referencing/{self.app.id}/'
        self.report_url = f'/api/bookings/referencing/{self.app.id}/report/'
        self.download_url = f'/api/bookings/referencing/{self.app.id}/report/download/'
        self.public_submitted_url = f'/api/bookings/referencing/public/{self.app.token}/'
        self.public_invited_url = f'/api/bookings/referencing/public/{self.invited_app.token}/'

    def _auth(self, sub, user_metadata=None):
        token = make_supabase_token(sub=sub, user_metadata=user_metadata)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    def test_unauthenticated_requests_rejected_on_admin_referencing_endpoints(self):
        self.client.credentials()
        cases = [
            ('get', self.list_url, None),
            ('post', self.list_url, {'room_id': self.room.id, 'applicant_name': 'X', 'applicant_email': 'x@example.com'}),
            ('get', self.detail_url, None),
            ('patch', self.detail_url, {'decision': 'approve'}),
            ('post', self.report_url, None),
            ('get', self.download_url, None),
        ]
        for method, url, payload in cases:
            with self.subTest(method=method, url=url):
                resp = getattr(self.client, method)(url, payload or {}, format='json')
                self.assertEqual(resp.status_code, 401, resp.content)

    def test_non_admin_users_receive_403_on_all_admin_referencing_endpoints(self):
        non_admins = [
            ('tenant', self.tenant_sub, None),
            ('customer', self.customer_sub, None),
            ('tenant_forged_metadata', self.tenant_sub, {'role': 'admin'}),
            ('applicant_matching_email', self.applicant_user_sub, None),
        ]
        initial_app_count = ReferencingApplication.objects.count()

        for label, sub, metadata in non_admins:
            self._auth(sub, user_metadata=metadata)

            with self.subTest(actor=label, action='list'):
                resp = self.client.get(self.list_url)
                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertNotIn('Alice Applicant', resp.content.decode('utf-8', errors='ignore'))

            with self.subTest(actor=label, action='create_invite'):
                resp = self.client.post(
                    self.list_url,
                    {
                        'room_id': self.room.id,
                        'applicant_name': 'Unauthorized Invite',
                        'applicant_email': 'unauth@example.com',
                    },
                    format='json',
                )
                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertEqual(ReferencingApplication.objects.count(), initial_app_count)

            with self.subTest(actor=label, action='detail'):
                resp = self.client.get(self.detail_url)
                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertNotIn('P1234567', resp.content.decode('utf-8', errors='ignore'))

            for patch_payload in (
                {'decision': 'approve'},
                {'decision': 'decline'},
                {'status': 'completed', 'landlord_override_notes': 'Hacked'},
            ):
                with self.subTest(actor=label, action='patch', payload=patch_payload):
                    resp = self.client.patch(self.detail_url, patch_payload, format='json')
                    self.assertEqual(resp.status_code, 403, resp.content)
                    self.app.refresh_from_db()
                    self.assertEqual(self.app.decision, 'pending')
                    self.assertEqual(self.app.status, 'submitted')
                    self.assertEqual(self.app.landlord_override_notes, 'Internal admin note')
                    self.assertEqual(TenantAssignment.objects.count(), 0)

            with self.subTest(actor=label, action='generate_report'):
                with patch('bookings_app.services.report_generator.generate_referencing_report_pdf') as mock_gen:
                    resp = self.client.post(self.report_url, {}, format='json')
                    self.assertEqual(resp.status_code, 403, resp.content)
                    mock_gen.assert_not_called()

            with self.subTest(actor=label, action='download_report'):
                with patch('core.storage_backends.supabase_storage.create_signed_url') as mock_sign:
                    resp = self.client.get(self.download_url)
                    self.assertEqual(resp.status_code, 403, resp.content)
                    mock_sign.assert_not_called()

    def test_verified_admin_and_staff_can_list_view_invite_and_approve_or_decline(self):
        for label, sub in (('db_admin', self.admin_sub), ('staff_admin', self.staff_sub)):
            with self.subTest(actor=label):
                self._auth(sub)

                list_resp = self.client.get(self.list_url)
                self.assertEqual(list_resp.status_code, 200, list_resp.content)
                self.assertGreaterEqual(len(list_resp.json()['data']), 2)

                detail_resp = self.client.get(self.detail_url)
                self.assertEqual(detail_resp.status_code, 200, detail_resp.content)
                self.assertEqual(detail_resp.json()['data']['applicant_email'], 'applicant@example.com')
                self.assertEqual(detail_resp.json()['data']['credit_score'], 720)

        # Admin invite creation (mock email sending to avoid background thread/SMTP)
        self._auth(self.admin_sub)
        with patch('bookings_app.views.send_mail') as mock_mail:
            create_resp = self.client.post(
                self.list_url,
                {
                    'room_id': self.room.id,
                    'applicant_name': 'Charlie Candidate',
                    'applicant_email': 'charlie@example.com',
                    'applicant_phone': '+447700900003',
                },
                format='json',
            )
        self.assertEqual(create_resp.status_code, 200, create_resp.content)
        created_id = create_resp.json()['data']['id']
        self.assertTrue(ReferencingApplication.objects.filter(id=created_id, status='invited').exists())
        self.assertLessEqual(mock_mail.call_count, 1)

        # Admin approve transitions status and creates pending TenantAssignment
        approve_resp = self.client.patch(
            self.detail_url,
            {'decision': 'approve', 'landlord_override_notes': 'Verified manually'},
            format='json',
        )
        self.assertEqual(approve_resp.status_code, 200, approve_resp.content)
        self.app.refresh_from_db()
        self.assertEqual(self.app.decision, 'approve')
        self.assertEqual(self.app.status, 'completed')
        self.assertIsNotNone(self.app.resolved_at)
        self.assertEqual(self.app.landlord_override_notes, 'Verified manually')
        self.assertTrue(
            TenantAssignment.objects.filter(tenant=self.applicant_user, room=self.room).exists()
        )

        # Admin decline on another application
        decline_resp = self.client.patch(
            f'/api/bookings/referencing/{created_id}/',
            {'decision': 'decline'},
            format='json',
        )
        self.assertEqual(decline_resp.status_code, 200, decline_resp.content)
        declined_app = ReferencingApplication.objects.get(id=created_id)
        self.assertEqual(declined_app.decision, 'decline')
        self.assertEqual(declined_app.status, 'failed')

    def test_verified_admin_can_generate_and_download_reports(self):
        self._auth(self.admin_sub)

        with tempfile.TemporaryDirectory() as tmp_dir:
            with override_settings(MEDIA_ROOT=tmp_dir):
                gen_resp = self.client.post(self.report_url, {}, format='json')
                self.assertEqual(gen_resp.status_code, 200, gen_resp.content)
                self.app.refresh_from_db()
                self.assertTrue(self.app.report_pdf_url.startswith(settings.MEDIA_URL))

                dl_local = self.client.get(self.download_url)
                try:
                    self.assertEqual(dl_local.status_code, 200)
                    self.assertEqual(dl_local['Content-Type'], 'application/pdf')
                    self.assertIn(f'referencing_report_{self.app.id}.pdf', dl_local['Content-Disposition'])
                    body = b''.join(dl_local.streaming_content)
                    self.assertTrue(body.startswith(b'%PDF'))
                finally:
                    dl_local.close()

        # Also verify Supabase-stored report download path
        self.app.report_pdf_url = 'referencing_reports/supabase_report.pdf'
        self.app.save(update_fields=['report_pdf_url'])
        with patch(
            'core.storage_backends.supabase_storage.create_signed_url',
            return_value='https://signed.example/report.pdf',
        ) as mock_sign:
            dl_supa = self.client.get(self.download_url)
        self.assertEqual(dl_supa.status_code, 200, dl_supa.content)
        self.assertEqual(dl_supa.json()['download_url'], 'https://signed.example/report.pdf')
        mock_sign.assert_called_once()

    def test_public_token_endpoint_hides_internal_fields_and_locks_post_submission(self):
        self.client.credentials()

        # Unknown token returns 404
        not_found = self.client.get('/api/bookings/referencing/public/nonexistent-token/')
        self.assertEqual(not_found.status_code, 404)

        # Valid token GET omits confidential landlord assessment fields
        get_resp = self.client.get(self.public_submitted_url)
        self.assertEqual(get_resp.status_code, 200, get_resp.content)
        payload = get_resp.json()['data']
        self.assertEqual(payload['applicant_name'], 'Alice Applicant')
        for forbidden_field in (
            'credit_score',
            'ccj_iva_found',
            'missed_payments',
            'ai_raw_check_result',
            'report_pdf_url',
            'decision',
            'decision_display',
            'landlord_override_notes',
            'tenancy_end_date',
            'resolved_at',
            'legal_dispute_active',
            'is_archived_or_deleted',
        ):
            self.assertNotIn(forbidden_field, payload)

        # Submitting an invited application succeeds and ignores forged decision/notes
        with patch('bookings_app.services.document_extractor.process_referencing_checks') as mock_checks:
            submit_resp = self.client.post(
                self.public_invited_url,
                {
                    'application_data': {'annual_salary': '48000', 'employer_name': 'Beta Ltd'},
                    'uploaded_documents': [],
                    'decision': 'approve',
                    'landlord_override_notes': 'Forged note',
                },
                format='json',
            )
        self.assertEqual(submit_resp.status_code, 200, submit_resp.content)
        mock_checks.assert_called_once()
        self.invited_app.refresh_from_db()
        self.assertEqual(self.invited_app.status, 'submitted')
        self.assertEqual(self.invited_app.decision, 'pending')
        self.assertEqual(self.invited_app.landlord_override_notes, 'Private landlord invite note')

        # Re-submitting an already submitted application is rejected with 400
        resubmit_resp = self.client.post(
            self.public_invited_url,
            {'application_data': {'annual_salary': '999999'}, 'uploaded_documents': []},
            format='json',
        )
        self.assertEqual(resubmit_resp.status_code, 400, resubmit_resp.content)
        self.invited_app.refresh_from_db()
        self.assertEqual(self.invited_app.application_data['annual_salary'], '48000')
