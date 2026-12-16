"""
Security tests for tenant/admin SVG signature sanitization and ownership enforcement.

Run ONLY against the isolated in-memory database:

    python manage.py test bookings_app --settings=bookings.settings_test
"""

import uuid

from django.conf import settings
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from accounts.models import Client
from accounts.tests import make_supabase_token
from bookings_app.models import ChatChannel, TenancyAgreement
from bookings_app.serializers import SignAgreementSerializer, TenancyAgreementSerializer
from bookings_app.services.svg_sanitizer import (
    MAX_SVG_DEPTH,
    MAX_SVG_ELEMENTS,
    MAX_SVG_SIZE_BYTES,
    _parse_with_stdlib_expat,
    sanitize_signature_svg,
)

VALID_SIGNATURE_SVG = '<svg viewBox="0 0 200 80"><path d="M10 10 L100 50" stroke="#000" fill="none"/></svg>'


def _assert_test_database():
    """Guard rail: refuse to run against anything but in-memory SQLite."""
    db = settings.DATABASES['default']
    assert db['ENGINE'] == 'django.db.backends.sqlite3', db['ENGINE']
    assert str(db['NAME']) == ':memory:' or 'memory' in str(db['NAME']), db['NAME']


class SvgSanitizerUnitTests(SimpleTestCase):
    def test_valid_minimal_svg_signature(self):
        cleaned = sanitize_signature_svg(VALID_SIGNATURE_SVG)
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', cleaned)
        self.assertIn('viewBox="0 0 200 80"', cleaned)
        self.assertIn('<path ', cleaned)
        self.assertIn('d="M10 10 L100 50"', cleaned)
        self.assertIn('stroke="#000"', cleaned)
        self.assertIn('fill="none"', cleaned)

    def test_valid_rich_svg_signature_preserves_safe_elements_and_strips_comments(self):
        rich_svg = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            'width="300" height="120" viewBox="0 0 300 120" preserveAspectRatio="xMidYMid meet">'
            '<!-- signature strokes -->'
            '<g transform="translate(10, 20) scale(1.5)" opacity="0.9">'
            '<path d="M10 10 C 20 20, 40 20, 50 10" stroke="rgb(0, 0, 0)" stroke-width="2.5" '
            'stroke-linecap="round" stroke-linejoin="round" fill="none"/>'
            '<line x1="0" y1="50" x2="100" y2="50" stroke="#112233"/>'
            '<polyline points="0,0 10,20 20,10" fill="none" stroke="black"/>'
            '<polygon points="5,5 15,5 10,15" fill="#000"/>'
            '<rect x="1" y="2" width="10" height="5" rx="1" ry="1" fill="none" stroke="#000"/>'
            '<circle cx="25" cy="25" r="2" fill="#000"/>'
            '<ellipse cx="40" cy="40" rx="3" ry="1.5" fill="#000"/>'
            '</g>'
            '</svg>'
        )
        cleaned = sanitize_signature_svg(rich_svg)
        self.assertNotIn('signature strokes', cleaned)
        for tag in ('<g ', '<path ', '<line ', '<polyline ', '<polygon ', '<rect ', '<circle ', '<ellipse '):
            self.assertIn(tag, cleaned)

    def test_rejects_dangerous_elements(self):
        payloads = [
            '<svg><script>alert(1)</script></svg>',
            '<svg><ScRiPt>alert(1)</ScRiPt></svg>',
            '<svg><foreignObject width="100" height="100"><body xmlns="http://www.w3.org/1999/xhtml"><script>alert(1)</script></body></foreignObject></svg>',
            '<svg><iframe src="https://evil.example"/></svg>',
            '<svg><object data="https://evil.example"/></svg>',
            '<svg><embed src="https://evil.example"/></svg>',
            '<svg><use href="#x"/></svg>',
            '<svg><animate attributeName="href" values="javascript:alert(1)"/></svg>',
            '<svg><animateTransform attributeName="transform" type="rotate"/></svg>',
            '<svg><set attributeName="onmouseover" to="alert(1)"/></svg>',
            '<svg><style>body{background:url(javascript:alert(1))}</style></svg>',
            '<svg><a href="javascript:alert(1)"><path d="M0 0"/></a></svg>',
            '<svg><image href="https://evil.example/x.png"/></svg>',
            '<svg><svg><path d="M0 0"/></svg></svg>',
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    sanitize_signature_svg(payload)

    def test_rejects_event_handler_attributes(self):
        payloads = [
            '<svg onload="alert(1)"><path d="M0 0"/></svg>',
            '<svg onLoad="alert(1)"><path d="M0 0"/></svg>',
            '<svg><path d="M0 0" onclick="alert(1)"/></svg>',
            '<svg><g onmouseover="alert(1)"><path d="M0 0"/></g></svg>',
            '<svg><rect x="0" y="0" width="10" height="10" onerror="alert(1)"/></svg>',
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    sanitize_signature_svg(payload)

    def test_rejects_dangerous_attributes_namespaces_and_uris(self):
        payloads = [
            '<a href="javascript:alert(1)">click</a>',
            '<svg><path d="M0 0" href="javascript:alert(1)"/></svg>',
            '<svg xmlns:xlink="http://www.w3.org/1999/xlink"><path d="M0 0" xlink:href="javascript:alert(1)"/></svg>',
            '<svg><path d="M0 0" style="background:url(javascript:alert(1))"/></svg>',
            '<svg id="sig"><path d="M0 0"/></svg>',
            '<svg class="sig"><path d="M0 0"/></svg>',
            '<div xmlns="http://www.w3.org/1999/xhtml"><p>hi</p></div>',
            '<svg xmlns="http://www.w3.org/1999/xhtml"><path d="M0 0"/></svg>',
            '<svg><path d="M0 0" fill="javascript:alert(1)"/></svg>',
            '<svg><path d="M0 0" stroke="url(#evil)"/></svg>',
            '<svg><path d="M0 0" fill="data:text/html,<script>alert(1)</script>"/></svg>',
            '<svg><path d="M0 0" stroke="expression(alert(1))"/></svg>',
            '<svg><path d="M0 0" fill="&#106;avascript:alert(1)"/></svg>',
            '<svg><path d="M0 0" transform="translate(10) expression(alert(1))"/></svg>',
            '<svg><path d="M0 0" viewBox="0 0 10 10"/></svg>',
            '<svg>alert(1)</svg>',
            '<svg><path d="M0 0"/>trailing text</svg>',
            '<svg><path d="M0 0"',
            '<svg>\x00<path d="M0 0"/></svg>',
            '',
            '   ',
            None,
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    sanitize_signature_svg(payload)

    def test_rejects_xxe_billion_laughs_doctype_pi_and_cdata(self):
        payloads = [
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg>&xxe;</svg>',
            '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><svg>&lol2;</svg>',
            '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd"><svg/>',
            '<?xml-stylesheet type="text/xsl" href="evil.xsl"?><svg><path d="M0 0"/></svg>',
            '<svg><![CDATA[<script>alert(1)</script>]]></svg>',
        ]
        for payload in payloads:
            with self.subTest(parser='sanitize_signature_svg', payload=payload):
                with self.assertRaises(ValueError):
                    sanitize_signature_svg(payload)
            with self.subTest(parser='stdlib_expat', payload=payload):
                with self.assertRaises(ValueError):
                    _parse_with_stdlib_expat(payload)

    def test_enforces_size_element_count_and_depth_limits(self):
        oversized = '<svg>' + ('<path d="M0 0 L1 1"/>' * 6000) + '</svg>'
        self.assertGreater(len(oversized.encode('utf-8')), MAX_SVG_SIZE_BYTES)
        with self.assertRaises(ValueError):
            sanitize_signature_svg(oversized)

        too_many_elements = '<svg>' + ('<path d="M0 0"/>' * MAX_SVG_ELEMENTS) + '</svg>'
        self.assertLessEqual(len(too_many_elements.encode('utf-8')), MAX_SVG_SIZE_BYTES)
        with self.assertRaises(ValueError):
            sanitize_signature_svg(too_many_elements)

        deep_open = '<g>' * MAX_SVG_DEPTH
        deep_close = '</g>' * MAX_SVG_DEPTH
        too_deep = f'<svg>{deep_open}<path d="M0 0"/>{deep_close}</svg>'
        with self.assertRaises(ValueError):
            sanitize_signature_svg(too_deep)


class SignAgreementSerializerTests(SimpleTestCase):
    def test_sign_agreement_serializer_rejects_missing_blank_and_malicious_svgs(self):
        for data in ({}, {'signature_svg': ''}, {'signature_svg': '   '}, {'signature_svg': '<svg onload="alert(1)">'}):
            with self.subTest(data=data):
                serializer = SignAgreementSerializer(data=data)
                self.assertFalse(serializer.is_valid())
                self.assertIn('signature_svg', serializer.errors)

    def test_sign_agreement_serializer_accepts_valid_svg(self):
        serializer = SignAgreementSerializer(data={'signature_svg': VALID_SIGNATURE_SVG})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIn('<path ', serializer.validated_data['signature_svg'])

    def test_tenancy_agreement_serializer_rejects_malicious_signature_fields(self):
        for field in ('tenant_signature_svg', 'admin_signature_svg'):
            with self.subTest(field=field):
                serializer = TenancyAgreementSerializer(
                    data={field: '<svg><script>alert(1)</script></svg>'},
                    partial=True,
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn(field, serializer.errors)


class SignAgreementSecurityAPITests(TestCase):
    @classmethod
    def setUpClass(cls):
        _assert_test_database()
        super().setUpClass()

    def setUp(self):
        self.client = APIClient()
        self.tenant_sub = str(uuid.uuid4())
        self.other_tenant_sub = str(uuid.uuid4())
        self.customer_sub = str(uuid.uuid4())
        self.admin_sub = str(uuid.uuid4())

        self.tenant = User.objects.create(username=self.tenant_sub)
        Client.objects.create(user=self.tenant, role='tenant', mobile_no='', image='')

        self.other_tenant = User.objects.create(username=self.other_tenant_sub)
        Client.objects.create(user=self.other_tenant, role='tenant', mobile_no='', image='')

        self.customer = User.objects.create(username=self.customer_sub)
        Client.objects.create(user=self.customer, role='customer', mobile_no='', image='')

        self.admin = User.objects.create(username=self.admin_sub)
        Client.objects.create(user=self.admin, role='admin', mobile_no='', image='')

        self.channel = ChatChannel.objects.create(tenant=self.tenant, property_name='Flat 1')
        self.agreement = TenancyAgreement.objects.create(
            channel=self.channel,
            tenant=self.tenant,
            property_name='Flat 1',
            agreement_text='# Tenancy Agreement',
            status='draft',
        )
        self.sign_url = f'/api/bookings/agreements/{self.agreement.id}/sign/'

    def _auth(self, sub, user_metadata=None):
        token = make_supabase_token(sub=sub, user_metadata=user_metadata)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    def test_malicious_svgs_rejected_with_400_and_not_persisted(self):
        self._auth(self.tenant_sub)
        malicious_payloads = [
            '<svg onload="alert(1)">',
            '<svg onload="alert(1)"><path d="M0 0"/></svg>',
            '<svg><script>alert(1)</script></svg>',
            '<svg><foreignObject width="100" height="100"><div xmlns="http://www.w3.org/1999/xhtml"><script>alert(1)</script></div></foreignObject></svg>',
            '<a href="javascript:alert(1)">',
            '<svg><a href="javascript:alert(1)"><path d="M0 0"/></a></svg>',
            '<svg xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="javascript:alert(1)"/></svg>',
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg>&xxe;</svg>',
            '<svg>' + ('<path d="M0 0 L1 1"/>' * 6000) + '</svg>',
        ]

        for svg in malicious_payloads:
            with self.subTest(svg=svg[:60]):
                resp = self.client.post(self.sign_url, {'signature_svg': svg}, format='json')
                self.assertEqual(resp.status_code, 400, resp.content)
                self.agreement.refresh_from_db()
                self.assertFalse(self.agreement.tenant_signed)
                self.assertIsNone(self.agreement.tenant_signature_svg)
                self.assertEqual(self.agreement.status, 'draft')

    def test_valid_svg_signature_succeeds_for_tenant_and_admin(self):
        self._auth(self.tenant_sub)
        resp = self.client.post(self.sign_url, {'signature_svg': VALID_SIGNATURE_SVG}, format='json')
        self.assertEqual(resp.status_code, 200, resp.content)

        self.agreement.refresh_from_db()
        self.assertTrue(self.agreement.tenant_signed)
        self.assertIsNotNone(self.agreement.tenant_signature_svg)
        self.assertIn('<path ', self.agreement.tenant_signature_svg)
        self.assertEqual(self.agreement.status, 'draft')

        self._auth(self.admin_sub)
        resp_admin = self.client.post(self.sign_url, {'signature_svg': VALID_SIGNATURE_SVG}, format='json')
        self.assertEqual(resp_admin.status_code, 200, resp_admin.content)

        self.agreement.refresh_from_db()
        self.assertTrue(self.agreement.admin_signed)
        self.assertEqual(self.agreement.status, 'signed')

    def test_other_tenant_cannot_sign_even_with_forged_metadata(self):
        self._auth(self.other_tenant_sub, user_metadata={'role': 'admin'})
        resp = self.client.post(self.sign_url, {'signature_svg': VALID_SIGNATURE_SVG}, format='json')
        self.assertEqual(resp.status_code, 403, resp.content)
        self.agreement.refresh_from_db()
        self.assertFalse(self.agreement.tenant_signed)
        self.assertFalse(self.agreement.admin_signed)

    def test_customer_role_cannot_sign(self):
        self._auth(self.customer_sub)
        resp = self.client.post(self.sign_url, {'signature_svg': VALID_SIGNATURE_SVG}, format='json')
        self.assertEqual(resp.status_code, 403, resp.content)

    def test_unauthenticated_cannot_sign(self):
        self.client.credentials()
        resp = self.client.post(self.sign_url, {'signature_svg': VALID_SIGNATURE_SVG}, format='json')
        self.assertIn(resp.status_code, (401, 403), resp.content)

    def test_admin_malicious_svg_rejected_with_400(self):
        self._auth(self.admin_sub)
        resp = self.client.post(
            self.sign_url,
            {'signature_svg': '<svg><script>alert(1)</script></svg>'},
            format='json',
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.agreement.refresh_from_db()
        self.assertFalse(self.agreement.admin_signed)
        self.assertIsNone(self.agreement.admin_signature_svg)
