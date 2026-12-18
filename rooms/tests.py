"""
Security tests for document storage IDOR prevention and upload hardening.

Run ONLY against the isolated in-memory database:

    python manage.py test rooms --settings=bookings.settings_test
"""

import os
import re
import tempfile
import uuid
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import Client
from accounts.tests import make_supabase_token
from core.models import Notification
from core.storage_backends import supabase_storage
from rooms.models import BookingInterest, PropertyDocument


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


def _make_mock_supabase_client(public_url_prefix='https://test-project.supabase.co/storage/v1/object/public/documents'):
    """Build a mock Supabase client capturing storage uploads, removes, and signed URLs."""
    mock_client = MagicMock()
    bucket_proxy = MagicMock()

    def _get_public_url(path):
        return f"{public_url_prefix}/{path}"

    def _create_signed_url(path, expires_in):
        return {'signedURL': f"https://test-project.supabase.co/storage/v1/object/sign/documents/{path}?token=abc"}

    bucket_proxy.get_public_url.side_effect = _get_public_url
    bucket_proxy.create_signed_url.side_effect = _create_signed_url
    mock_client.storage.from_.return_value = bucket_proxy
    return mock_client, bucket_proxy


class DocumentStorageSecurityTests(TestCase):
    """High Security Issue #4: storage IDOR prevention and upload fallback removal."""

    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        cache.clear()
        self.client = APIClient()

        self.tenant_a_sub = str(uuid.uuid4())
        self.tenant_b_sub = str(uuid.uuid4())
        self.admin_sub = str(uuid.uuid4())

        self.tenant_a = User.objects.create(username=self.tenant_a_sub, email='tenanta@neoscape.test')
        Client.objects.create(user=self.tenant_a, role='tenant', mobile_no='', image='')

        self.tenant_b = User.objects.create(username=self.tenant_b_sub, email='tenantb@neoscape.test')
        Client.objects.create(user=self.tenant_b, role='tenant', mobile_no='', image='')

        self.admin = User.objects.create(username=self.admin_sub, email='admin@neoscape.test')
        Client.objects.create(user=self.admin, role='admin', mobile_no='', image='')

    def _auth(self, sub):
        token = make_supabase_token(sub=sub)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    def _pdf_file(self, name='lease.pdf', content=b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n', content_type='application/pdf'):
        return SimpleUploadedFile(name, content, content_type=content_type)

    def test_tenant_cannot_inject_foreign_file_url_on_create_or_update(self):
        self._auth(self.tenant_a_sub)
        foreign_url = (
            f"https://test-project.supabase.co/storage/v1/object/public/documents/"
            f"documents/{self.tenant_b.id}/secret.pdf"
        )
        foreign_path = f"documents/{self.tenant_b.id}/secret.pdf"

        before = PropertyDocument.objects.count()
        create_resp = self.client.post(
            '/api/rooms/documents/',
            {
                'name': 'Forged Doc',
                'type': 'id',
                'fileUrl': foreign_url,
                'storagePath': foreign_path,
            },
            format='json',
        )
        self.assertEqual(create_resp.status_code, 400, create_resp.content)
        self.assertEqual(PropertyDocument.objects.count(), before)

        ok_resp = self.client.post(
            '/api/rooms/documents/',
            {'name': 'Plain Doc', 'type': 'id'},
            format='json',
        )
        self.assertEqual(ok_resp.status_code, 201, ok_resp.content)
        doc_id = ok_resp.json()['data']['id']
        doc = PropertyDocument.objects.get(pk=doc_id)

        patch_resp = self.client.patch(
            f'/api/rooms/documents/{doc_id}/',
            {
                'name': 'Updated Doc',
                'fileUrl': foreign_url,
                'storagePath': foreign_path,
            },
            format='json',
        )
        self.assertEqual(patch_resp.status_code, 400, patch_resp.content)
        doc.refresh_from_db()
        self.assertEqual(doc.name, 'Plain Doc')
        self.assertEqual(doc.file_url, '')
        self.assertEqual(doc.storage_path, '')

    def test_multipart_document_create_scopes_storage_path_to_user(self):
        self._auth(self.tenant_a_sub)
        mock_client, bucket_proxy = _make_mock_supabase_client()
        foreign_url = (
            f"https://test-project.supabase.co/storage/v1/object/public/documents/"
            f"documents/{self.tenant_b.id}/victim.pdf"
        )

        with patch.object(supabase_storage, '_client', mock_client), \
                patch.object(supabase_storage, '_ensured_buckets', {'documents'}):
            resp = self.client.post(
                '/api/rooms/documents/',
                {
                    'name': 'Tenant A Passport',
                    'type': 'id',
                    'file': self._pdf_file('passport.pdf'),
                    'fileUrl': foreign_url,
                    'storagePath': f'documents/{self.tenant_b.id}/victim.pdf',
                },
                format='multipart',
            )

        self.assertEqual(resp.status_code, 201, resp.content)
        doc = PropertyDocument.objects.get(pk=resp.json()['data']['id'])
        pattern = rf'^documents/{self.tenant_a.id}/[0-9a-f]{{32}}\.pdf$'
        self.assertRegex(doc.storage_path, pattern)
        self.assertIn(doc.storage_path, doc.file_url)
        self.assertNotIn('victim.pdf', doc.storage_path)
        self.assertFalse(doc.storage_path.startswith(f'documents/{self.tenant_b.id}/'))
        upload_kwargs = bucket_proxy.upload.call_args.kwargs
        self.assertRegex(upload_kwargs['path'], pattern)

    def test_deleting_own_document_never_deletes_foreign_storage_path(self):
        self._auth(self.tenant_a_sub)
        mock_client, bucket_proxy = _make_mock_supabase_client()

        with patch.object(supabase_storage, '_client', mock_client), \
                patch.object(supabase_storage, '_ensured_buckets', {'documents'}):
            # 1. Inject foreign fileUrl on create -> rejected, remove must NOT be called
            injected_resp = self.client.post(
                '/api/rooms/documents/',
                {
                    'name': 'Injected',
                    'type': 'id',
                    'fileUrl': (
                        f"https://test-project.supabase.co/storage/v1/object/public/documents/"
                        f"documents/{self.tenant_b.id}/secret.pdf"
                    ),
                },
                format='json',
            )
            # The foreign link is refused outright, so no record exists to delete later.
            self.assertEqual(injected_resp.status_code, 400)
            self.assertFalse(PropertyDocument.objects.filter(name='Injected').exists())
            bucket_proxy.remove.assert_not_called()

            # 2. Corrupted/legacy DB docs owned by tenant_a pointing outside tenant_a's prefix
            bad_targets = [
                (
                    f"https://test-project.supabase.co/storage/v1/object/public/documents/"
                    f"documents/{self.tenant_b.id}/secret.pdf",
                    f"documents/{self.tenant_b.id}/secret.pdf",
                ),
                (
                    '',
                    f"documents/{self.tenant_a.id}/../{self.tenant_b.id}/secret.pdf",
                ),
                (
                    '',
                    f"documents/{self.tenant_a.id}0/secret.pdf",
                ),
            ]
            for idx, (bad_url, bad_path) in enumerate(bad_targets):
                corrupted = PropertyDocument.objects.create(
                    property_id='Prop-1',
                    tenant=self.tenant_a,
                    uploaded_by=self.tenant_a,
                    name=f'Corrupted {idx}',
                    type='other',
                    file_url=bad_url,
                    storage_path=bad_path,
                    status='pending',
                )
                del_resp = self.client.delete(f'/api/rooms/documents/{corrupted.id}/')
                self.assertEqual(del_resp.status_code, 200)
                bucket_proxy.remove.assert_not_called()
                self.assertFalse(PropertyDocument.objects.filter(pk=corrupted.id).exists())

            # 3. Tenant A attempting to delete Tenant B's document -> 403, no storage delete
            tenant_b_path = f"documents/{self.tenant_b.id}/{uuid.uuid4().hex}.pdf"
            tenant_b_doc = PropertyDocument.objects.create(
                property_id='Prop-1',
                tenant=self.tenant_b,
                uploaded_by=self.tenant_b,
                name='Tenant B Doc',
                type='id',
                file_url=f"https://test-project.supabase.co/storage/v1/object/public/documents/{tenant_b_path}",
                storage_path=tenant_b_path,
                status='pending',
            )
            cross_del = self.client.delete(f'/api/rooms/documents/{tenant_b_doc.id}/')
            self.assertEqual(cross_del.status_code, 403)
            bucket_proxy.remove.assert_not_called()
            self.assertTrue(PropertyDocument.objects.filter(pk=tenant_b_doc.id).exists())

            # 4. Tenant A deleting own properly scoped document -> removes exact path
            own_path = f"documents/{self.tenant_a.id}/{uuid.uuid4().hex}.pdf"
            own_doc = PropertyDocument.objects.create(
                property_id='Prop-1',
                tenant=self.tenant_a,
                uploaded_by=self.tenant_a,
                name='Own Valid Doc',
                type='id',
                file_url=f"https://test-project.supabase.co/storage/v1/object/public/documents/{own_path}",
                storage_path=own_path,
                status='pending',
            )
            own_del = self.client.delete(f'/api/rooms/documents/{own_doc.id}/')
            self.assertEqual(own_del.status_code, 200)
            bucket_proxy.remove.assert_called_once_with([own_path])
            self.assertFalse(PropertyDocument.objects.filter(pk=own_doc.id).exists())

    def test_supabase_upload_failure_returns_503_and_does_not_write_local_disk(self):
        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                mock_client = MagicMock()
                mock_client.storage.from_.return_value.upload.side_effect = RuntimeError("Supabase down")

                with patch.object(supabase_storage, '_client', mock_client), \
                        patch.object(supabase_storage, '_ensured_buckets', {'documents'}), \
                        patch('django.core.files.storage.default_storage.save') as mock_local_save:
                    # Public referencing upload failure -> 503, no local disk write
                    self.client.credentials()
                    ref_resp = self.client.post(
                        '/api/bookings/referencing/upload/',
                        {'file': self._pdf_file('payslip.pdf')},
                        format='multipart',
                    )
                    self.assertEqual(ref_resp.status_code, 503, ref_resp.content)
                    self.assertFalse(ref_resp.json()['success'])
                    mock_local_save.assert_not_called()
                    self.assertEqual(os.listdir(tmp_media), [])

                    # Authenticated document upload endpoint failure -> 503, no local disk write
                    self._auth(self.tenant_a_sub)
                    doc_upload_resp = self.client.post(
                        '/api/rooms/documents/upload/',
                        {'file': self._pdf_file('id.pdf')},
                        format='multipart',
                    )
                    self.assertEqual(doc_upload_resp.status_code, 503, doc_upload_resp.content)
                    self.assertFalse(doc_upload_resp.json()['success'])
                    mock_local_save.assert_not_called()
                    self.assertEqual(os.listdir(tmp_media), [])

                    # Multipart document creation failure -> 503, no DB record or local disk write
                    before_count = PropertyDocument.objects.count()
                    doc_create_resp = self.client.post(
                        '/api/rooms/documents/',
                        {
                            'name': 'Failing Upload',
                            'type': 'id',
                            'file': self._pdf_file('id2.pdf'),
                        },
                        format='multipart',
                    )
                    self.assertEqual(doc_create_resp.status_code, 503, doc_create_resp.content)
                    self.assertEqual(PropertyDocument.objects.count(), before_count)
                    mock_local_save.assert_not_called()
                    self.assertEqual(os.listdir(tmp_media), [])

    def test_upload_validation_rejects_bad_extension_mime_size_and_magic_bytes(self):
        mock_client, bucket_proxy = _make_mock_supabase_client()
        endpoints = [
            '/api/bookings/referencing/upload/',
            '/api/rooms/documents/upload/',
        ]

        with patch.object(supabase_storage, '_client', mock_client), \
                patch.object(supabase_storage, '_ensured_buckets', {'documents'}):
            for endpoint in endpoints:
                if endpoint.startswith('/api/rooms/'):
                    self._auth(self.tenant_a_sub)
                else:
                    self.client.credentials()

                # Invalid extension (.exe)
                r_ext = self.client.post(
                    endpoint,
                    {'file': SimpleUploadedFile('malware.exe', b'MZ\x90\x00', content_type='application/octet-stream')},
                    format='multipart',
                )
                self.assertEqual(r_ext.status_code, 400, f"{endpoint}: {r_ext.content}")

                # Missing extension ("pdf")
                r_noext = self.client.post(
                    endpoint,
                    {'file': self._pdf_file(name='pdf')},
                    format='multipart',
                )
                self.assertEqual(r_noext.status_code, 400, f"{endpoint}: {r_noext.content}")

                # Mismatched MIME type (.pdf with text/html)
                r_mime = self.client.post(
                    endpoint,
                    {'file': self._pdf_file(name='badmime.pdf', content_type='text/html')},
                    format='multipart',
                )
                self.assertEqual(r_mime.status_code, 400, f"{endpoint}: {r_mime.content}")

                # Invalid magic bytes (MZ executable disguised as .pdf)
                r_magic = self.client.post(
                    endpoint,
                    {'file': self._pdf_file(name='fake.pdf', content=b'MZ\x90\x00\x03\x00\x00\x00')},
                    format='multipart',
                )
                self.assertEqual(r_magic.status_code, 400, f"{endpoint}: {r_magic.content}")

                # Oversized file (> max_size)
                with override_settings(MAX_FILE_SIZE=16):
                    big_content = b'%PDF-1.4\n' + b'A' * 100
                    big_file = self._pdf_file(name='big.pdf', content=big_content)
                    if endpoint.startswith('/api/bookings/'):
                        big_file = self._pdf_file(name='big.pdf', content=b'%PDF-1.4\n' + b'A' * (10 * 1024 * 1024 + 1))
                    r_size = self.client.post(endpoint, {'file': big_file}, format='multipart')
                    self.assertEqual(r_size.status_code, 400, f"{endpoint}: {r_size.content}")

                bucket_proxy.upload.assert_not_called()

    def test_two_step_upload_then_create_accepts_own_scoped_url_and_deletes_cleanly(self):
        self._auth(self.tenant_a_sub)
        mock_client, bucket_proxy = _make_mock_supabase_client()

        with patch.object(supabase_storage, '_client', mock_client), \
                patch.object(supabase_storage, '_ensured_buckets', {'documents'}):
            upload_resp = self.client.post(
                '/api/rooms/documents/upload/',
                {'file': self._pdf_file('passport.pdf')},
                format='multipart',
            )
            self.assertEqual(upload_resp.status_code, 200, upload_resp.content)
            upload_data = upload_resp.json()['data']
            uploaded_url = upload_data['url']
            uploaded_path = upload_data['storagePath']

            create_resp = self.client.post(
                '/api/rooms/documents/',
                {
                    'name': 'Two-Step Passport',
                    'type': 'id',
                    'fileUrl': uploaded_url,
                },
                format='json',
            )
            self.assertEqual(create_resp.status_code, 201, create_resp.content)
            doc = PropertyDocument.objects.get(pk=create_resp.json()['data']['id'])
            self.assertEqual(doc.file_url, uploaded_url)
            self.assertEqual(doc.storage_path, uploaded_path)

            del_resp = self.client.delete(f'/api/rooms/documents/{doc.id}/')
            self.assertEqual(del_resp.status_code, 200, del_resp.content)
            bucket_proxy.remove.assert_called_once_with([uploaded_path])

    def test_external_https_url_saved_without_storage_path_and_never_triggers_storage_delete(self):
        self._auth(self.tenant_a_sub)
        mock_client, bucket_proxy = _make_mock_supabase_client()
        external_url = 'https://example.com/shared-lease.pdf'

        with patch.object(supabase_storage, '_client', mock_client), \
                patch.object(supabase_storage, '_ensured_buckets', {'documents'}):
            create_resp = self.client.post(
                '/api/rooms/documents/',
                {
                    'name': 'External Lease Link',
                    'type': 'contract',
                    'fileUrl': external_url,
                },
                format='json',
            )
            self.assertEqual(create_resp.status_code, 201, create_resp.content)
            doc = PropertyDocument.objects.get(pk=create_resp.json()['data']['id'])
            self.assertEqual(doc.file_url, external_url)
            self.assertEqual(doc.storage_path, '')

            del_resp = self.client.delete(f'/api/rooms/documents/{doc.id}/')
            self.assertEqual(del_resp.status_code, 200, del_resp.content)
            bucket_proxy.remove.assert_not_called()

    def test_disallowed_schemes_and_other_supabase_buckets_are_rejected(self):
        self._auth(self.tenant_a_sub)
        bad_urls = [
            'javascript:alert(1)',
            'https://test-project.supabase.co/storage/v1/object/public/images/profiles/admin.png',
        ]
        before = PropertyDocument.objects.count()
        for idx, bad_url in enumerate(bad_urls):
            resp = self.client.post(
                '/api/rooms/documents/',
                {
                    'name': f'Bad URL {idx}',
                    'type': 'other',
                    'fileUrl': bad_url,
                },
                format='json',
            )
            self.assertEqual(resp.status_code, 400, resp.content)
            self.assertFalse(resp.json()['success'])
        self.assertEqual(PropertyDocument.objects.count(), before)

    def test_blank_file_url_still_creates_document_without_file(self):
        self._auth(self.tenant_a_sub)
        resp = self.client.post(
            '/api/rooms/documents/',
            {'name': 'No file yet', 'type': 'other', 'fileUrl': '   '},
            format='json',
        )
        self.assertEqual(resp.status_code, 201, resp.content)


class PublicEndpointThrottlingTests(TestCase):
    """Medium Security Issue #12: DRF throttling & public inquiry spam protection."""

    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        cache.clear()
        self.client = APIClient()

        self.admin_sub = str(uuid.uuid4())
        self.tenant_sub = str(uuid.uuid4())

        self.admin = User.objects.create(username=self.admin_sub, email='admin-throttle@neoscape.test')
        Client.objects.create(user=self.admin, role='admin', mobile_no='', image='')

        self.tenant = User.objects.create(username=self.tenant_sub, email='tenant-throttle@neoscape.test')
        Client.objects.create(user=self.tenant, role='tenant', mobile_no='', image='')

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def _inquiry_payload(self, idx):
        return {
            'name': f'Prospective Tenant {idx}',
            'email': f'prospect{idx}@example.com',
            'phone': '07700900000',
            'message': 'Interested in viewing this room.',
            'property_name': 'NeoScape Central',
        }

    def test_default_throttle_classes_and_rates_configured(self):
        drf = settings.REST_FRAMEWORK
        self.assertIn('rest_framework.throttling.AnonRateThrottle', drf['DEFAULT_THROTTLE_CLASSES'])
        self.assertIn('rest_framework.throttling.UserRateThrottle', drf['DEFAULT_THROTTLE_CLASSES'])
        self.assertIn('rest_framework.throttling.ScopedRateThrottle', drf['DEFAULT_THROTTLE_CLASSES'])
        self.assertIn('public_inquiry', drf['DEFAULT_THROTTLE_RATES'])
        self.assertIn('public_referencing', drf['DEFAULT_THROTTLE_RATES'])

    def test_public_inquiry_throttles_after_limit_and_prevents_admin_notification_flood(self):
        for i in range(5):
            resp = self.client.post('/api/rooms/public/interest/', self._inquiry_payload(i), format='json')
            self.assertEqual(resp.status_code, 201, resp.content)

        self.assertEqual(BookingInterest.objects.count(), 5)
        self.assertEqual(Notification.objects.filter(user=self.admin).count(), 5)

        throttled_resp = self.client.post('/api/rooms/public/interest/', self._inquiry_payload(5), format='json')
        self.assertEqual(throttled_resp.status_code, 429, throttled_resp.content)
        self.assertIn('Retry-After', throttled_resp.headers)
        self.assertEqual(BookingInterest.objects.count(), 5)
        self.assertEqual(Notification.objects.filter(user=self.admin).count(), 5)

    def test_spoofed_x_forwarded_for_does_not_reset_public_throttle(self):
        # Render appends the real client IP, so with NUM_PROXIES=1 only the
        # last hop counts and a made-up first value must not give a new bucket.
        self.assertEqual(settings.REST_FRAMEWORK['NUM_PROXIES'], 1)
        for i in range(5):
            resp = self.client.post(
                '/api/rooms/public/interest/',
                self._inquiry_payload(i),
                format='json',
                HTTP_X_FORWARDED_FOR=f'10.9.9.{i}, 203.0.113.7',
            )
            self.assertEqual(resp.status_code, 201, resp.content)

        resp = self.client.post(
            '/api/rooms/public/interest/',
            self._inquiry_payload(99),
            format='json',
            HTTP_X_FORWARDED_FOR='10.9.9.200, 203.0.113.7',
        )
        self.assertEqual(resp.status_code, 429, resp.content)

    def test_public_referencing_scoped_throttle_enforced(self):
        for _ in range(15):
            resp = self.client.get('/api/bookings/referencing/public/nonexistent-token/')
            self.assertEqual(resp.status_code, 404, resp.content)

        throttled_resp = self.client.get('/api/bookings/referencing/public/nonexistent-token/')
        self.assertEqual(throttled_resp.status_code, 429, throttled_resp.content)

    def test_authenticated_requests_unaffected_by_public_inquiry_throttle(self):
        for i in range(5):
            resp = self.client.post('/api/rooms/public/interest/', self._inquiry_payload(i), format='json')
            self.assertEqual(resp.status_code, 201, resp.content)

        throttled_resp = self.client.post('/api/rooms/public/interest/', self._inquiry_payload(5), format='json')
        self.assertEqual(throttled_resp.status_code, 429, throttled_resp.content)

        token = make_supabase_token(sub=self.tenant_sub)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

        for url in ('/api/me', '/api/notifications/', '/api/rooms/documents/'):
            auth_resp = self.client.get(url)
            self.assertEqual(auth_resp.status_code, 200, f"{url}: {auth_resp.content}")
