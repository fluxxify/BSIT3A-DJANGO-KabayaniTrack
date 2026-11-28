import os
import tempfile
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import JsonResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.core.management import call_command
from django.core.management.base import CommandError
from openpyxl import load_workbook

from apps.core.validators import validate_phone_number
from apps.ofw.forms import (
    CheckInForm,
    ConcernForm,
    EmergencyContactForm,
    FamilyContactForm,
    MonitoringReportForm,
    OFWPortalProfileForm,
    SafeLocationSuggestionForm,
)
from apps.ofw.hotlines import (
    COUNTRY_HOTLINES,
    PHILIPPINE_HOTLINES,
    automatic_local_hotlines,
)
from apps.ofw.locations import COUNTRY_ALIASES, COUNTRY_CHOICES, canonical_country
from apps.ofw.middleware import OFWActivityMiddleware
from apps.ofw.models import (
    AuditLog,
    CheckIn,
    Concern,
    ConcernProof,
    EmergencyAlert,
    EmergencyContact,
    LocationTracker,
    MonitoringReport,
    Notification,
    OFWActivity,
    OFWLocationSharing,
    OFWProfile,
    PoliceReport,
    SafeLocation,
    WelfareAssessment,
    WelfareStatus,
)
from apps.ofw.roles import mark_as_ofw
from apps.ofw.ratelimit import rate_limit
from apps.users.forms import AgencyForm

User = get_user_model()

TEMP_MEDIA_DIR = tempfile.mkdtemp(prefix='kabayani_test_media_')


class OFWCrudTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='officer', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(self.user)
        self.ofw = OFWProfile.objects.create(
            user=self.user,
            first_name='Juan',
            last_name='Dela Cruz',
            country='Saudi Arabia',
            employer_name='ACME Corp',
        )

    def test_list_pages_render(self):
        for name in ['profile_list', 'assessment_list', 'checkin_list',
                     'concern_list', 'contact_list', 'report_list']:
            with self.subTest(name=name):
                response = self.client.get(reverse(f'ofw:{name}'))
                self.assertEqual(response.status_code, 200)

    def test_dashboard_renders(self):
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Registered OFWs')

    def test_create_profile_via_ajax(self):
        response = self.client.post(reverse('ofw:profile_save_ajax'), {
            'first_name': 'Maria',
            'last_name': 'Santos',
            'country': 'Qatar',
            'welfare_status': 'active',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        self.assertTrue(OFWProfile.objects.filter(first_name='Maria', user=self.user).exists())

    def test_create_checkin_via_ajax(self):
        response = self.client.post(reverse('ofw:checkin_save_ajax'), {
            'ofw': self.ofw.pk,
            'checkin_date': '2026-10-01T10:30',
            'method': 'call',
            'condition': 'safe',
            'contact_person': 'Ate Joy',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CheckIn.objects.count(), 1)
        self.assertEqual(CheckIn.objects.get().contact_person, 'Ate Joy')

    def test_save_rejects_invalid_data(self):
        response = self.client.post(reverse('ofw:profile_save_ajax'), {
            'first_name': '',
            'last_name': '',
            'country': '',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('error', response.json())

    def test_edit_keeps_a_legacy_staff_link(self):
        profile = OFWProfile.objects.create(
            user=self.user, first_name='Legacy', last_name='Record',
        )
        response = self.client.post(reverse('ofw:profile_save_ajax'), {
            'id': profile.pk,
            'user': self.user.pk,
            'first_name': 'Legacy',
            'last_name': 'Record',
            'country': 'Qatar',
            'welfare_status': 'active',
        })
        self.assertEqual(response.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.user_id, self.user.pk)

    def test_edit_profile_updates_the_existing_record(self):
        ofw_user = User.objects.create_user(
            username='ofw-edit', password='Passw0rd!23'
        )
        profile = OFWProfile.objects.create(
            user=ofw_user, first_name='Ana', last_name='Reyes', country='Dubai',
        )
        total_before = OFWProfile.objects.count()
        response = self.client.post(reverse('ofw:profile_save_ajax'), {
            'id': profile.pk,
            'user': ofw_user.pk,
            'first_name': 'Ana',
            'last_name': 'Reyes',
            'country': 'Qatar',
            'welfare_status': 'active',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(OFWProfile.objects.count(), total_before)
        profile.refresh_from_db()
        self.assertEqual(profile.country, 'Qatar')
        self.assertEqual(profile.user_id, ofw_user.pk)

    def test_create_profile_rejects_an_account_that_already_has_one(self):
        ofw_user = User.objects.create_user(
            username='ofw-linked', password='Passw0rd!23'
        )
        OFWProfile.objects.create(
            user=ofw_user, first_name='Ana', last_name='Reyes',
        )
        response = self.client.post(reverse('ofw:profile_save_ajax'), {
            'user': ofw_user.pk,
            'first_name': 'Duplicate',
            'last_name': 'Attempt',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('already has an OFW profile', response.json()['error'])
        self.assertEqual(OFWProfile.objects.filter(user=ofw_user).count(), 1)

    def test_edit_modal_preserves_the_hidden_record_id(self):
        response = self.client.get(reverse('ofw:profile_list'))
        self.assertContains(response, "el.name === 'csrfmiddlewaretoken' || el.name === 'id'")

    def test_get_ajax_returns_record(self):
        response = self.client.get(reverse('ofw:profile_get_ajax', args=[self.ofw.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['first_name'], 'Juan')

    def test_delete_ajax_is_admin_only_for_profiles(self):
        response = self.client.post(reverse('ofw:profile_delete_ajax', args=[self.ofw.pk]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(OFWProfile.objects.filter(pk=self.ofw.pk).exists())

    def test_other_user_cannot_access_record(self):
        other = User.objects.create_user(username='other', password='Passw0rd!23')
        self.client.force_login(other)
        response = self.client.get(reverse('ofw:profile_get_ajax', args=[self.ofw.pk]))
        self.assertEqual(response.status_code, 403)

    def test_create_emergency_contact_via_ajax(self):
        response = self.client.post(reverse('ofw:contact_save_ajax'), {
            'name': 'Philippine Embassy — Riyadh',
            'contact_type': 'embassy',
            'country': 'Saudi Arabia',
            'city': 'Riyadh',
            'phone': '+966 11 488 8001',
            'email': 'riyadh.pe@dfa.gov.ph',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')
        self.assertTrue(
            EmergencyContact.objects.filter(name='Philippine Embassy — Riyadh', user=self.user).exists()
        )

    def test_contact_requires_phone(self):
        response = self.client.post(reverse('ofw:contact_save_ajax'), {
            'name': 'No Number',
            'contact_type': 'other',
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn('error', response.json())

    def test_excel_export_returns_xlsx_workbook(self):
        response = self.client.get(reverse('ofw:profile_export'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('.xlsx', response['Content-Disposition'])

        workbook = load_workbook(BytesIO(response.content))
        sheet = workbook.active
        values = [str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value is not None]
        self.assertTrue(any('Juan' in value for value in values))
        self.assertEqual(sheet.max_row, 2)

    def test_excel_export_respects_search(self):
        response = self.client.get(reverse('ofw:profile_export'), {'q': 'does-not-exist'})
        workbook = load_workbook(BytesIO(response.content))
        self.assertEqual(workbook.active.max_row, 1)

    def test_csv_export_still_available(self):
        response = self.client.get(reverse('ofw:profile_export'), {'format': 'csv'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertIn(b'Juan', response.content)

    def test_exports_neutralize_spreadsheet_formulas(self):
        self.ofw.first_name = '=HYPERLINK("http://evil.example","click")'
        self.ofw.last_name = '+1+1'
        self.ofw.save()

        csv_response = self.client.get(
            reverse('ofw:profile_export'), {'format': 'csv'}
        )
        content = csv_response.content.decode('utf-8')
        self.assertIn("'=HYPERLINK", content)
        self.assertIn("'+1+1", content)

        xlsx_response = self.client.get(reverse('ofw:profile_export'))
        workbook = load_workbook(BytesIO(xlsx_response.content))
        cells = [cell for row in workbook.active.iter_rows() for cell in row]
        self.assertFalse(any(cell.data_type == 'f' for cell in cells))
        self.assertTrue(any(str(cell.value).startswith("'=") for cell in cells))

    def test_list_page_has_excel_export_button(self):
        response = self.client.get(reverse('ofw:profile_list'))
        self.assertContains(response, 'Export Excel')
        self.assertContains(response, reverse('ofw:profile_export'))

    def test_all_export_endpoints_return_workbooks(self):
        for name in (
            'profile_export', 'assessment_export', 'checkin_export',
            'concern_export', 'contact_export', 'report_export',
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse(f'ofw:{name}'))
                self.assertEqual(response.status_code, 200)
                self.assertIn('.xlsx', response['Content-Disposition'])

    def test_checkin_export_handles_datetime_values(self):
        CheckIn.objects.create(
            ofw=self.ofw,
            user=self.user,
            checkin_date=timezone.now(),
            condition=CheckIn.Condition.SAFE,
        )
        response = self.client.get(reverse('ofw:checkin_export'))
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        self.assertEqual(workbook.active.max_row, 2)


class OFWPortalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='ofw1', password='Passw0rd!23')
        self.profile = OFWProfile.objects.create(
            user=self.user, first_name='Ana', last_name='Reyes', country='Dubai',
        )
        self.client.force_login(self.user)

    def test_portal_home_renders(self):
        response = self.client.get(reverse('ofw:portal'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'ofw/portal/home.html')
        self.assertContains(response, 'dh-dashboard-hero')

    def test_portal_pages_render(self):
        for name in ['portal', 'portal_profile', 'portal_checkins',
                     'portal_concerns', 'portal_contacts']:
            with self.subTest(name=name):
                response = self.client.get(reverse(f'ofw:{name}'))
                self.assertEqual(response.status_code, 200)

    def test_profile_page_has_country_and_city_choices(self):
        response = self.client.get(reverse('ofw:portal_profile'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="country-options"')
        self.assertContains(response, 'id="city-options"')
        self.assertContains(response, 'list="country-options"')
        self.assertContains(response, 'list="city-options"')
        self.assertContains(response, 'Saudi Arabia')

        cities = self.client.get(reverse('ofw:portal_cities'), {'country': 'Kuwait'})
        self.assertEqual(cities.status_code, 200)
        self.assertIn('Kuwait City', cities.json()['cities'])

    def test_profile_accepts_country_outside_choices(self):
        response = self.client.post(reverse('ofw:portal_profile'), {
            'first_name': 'Ana',
            'last_name': 'Reyes',
            'country': 'Somewhereland',
            'city_abroad': 'Imaginary City',
            'email': 'ana@example.com',
        })
        self.assertEqual(response.status_code, 302)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.country, 'Somewhereland')
        self.assertEqual(self.profile.city_abroad, 'Imaginary City')

    def test_profile_update_saves_to_own_profile(self):
        response = self.client.post(reverse('ofw:portal_profile'), {
            'first_name': 'Ana',
            'last_name': 'Reyes',
            'country': 'Dubai',
            'email': 'ana@example.com',
        })
        self.assertEqual(response.status_code, 302)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.email, 'ana@example.com')
        self.assertEqual(self.profile.user, self.user)

    def test_self_checkin_created_and_linked(self):
        response = self.client.post(reverse('ofw:portal_checkins'), {
            'method': 'call',
            'condition': 'safe',
            'contact_person': 'Kuya Ben',
            'notes': 'Doing well',
        })
        self.assertEqual(response.status_code, 302)
        checkin = CheckIn.objects.get(ofw=self.profile, user=self.user)
        self.assertEqual(checkin.notes, 'Doing well')
        self.assertEqual(checkin.contact_person, 'Kuya Ben')

    def test_self_concern_created_and_linked(self):
        response = self.client.post(reverse('ofw:portal_concerns'), {
            'category': 'salary',
            'severity': 'high',
            'description': 'Two months unpaid',
        })
        self.assertEqual(response.status_code, 302)
        concern = Concern.objects.filter(ofw=self.profile, user=self.user).first()
        self.assertIsNotNone(concern)
        self.assertEqual(concern.title, 'Two months unpaid')
        self.assertEqual(concern.status, Concern.Status.OPEN)

    def test_checkins_are_paginated(self):
        for index in range(12):
            CheckIn.objects.create(
                ofw=self.profile,
                user=self.user,
                checkin_date=timezone.now(),
                condition=CheckIn.Condition.SAFE,
                notes=f'Entry {index}',
            )

        first = self.client.get(reverse('ofw:portal_checkins'))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.context['page_obj'].paginator.num_pages, 2)
        self.assertEqual(len(first.context['checkin_rows']), 10)
        self.assertContains(first, 'Showing')
        self.assertContains(first, 'next')

        second = self.client.get(reverse('ofw:portal_checkins'), {'page': 2})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(second.context['checkin_rows']), 2)

    def test_concerns_are_paginated(self):
        for index in range(12):
            Concern.objects.create(
                ofw=self.profile,
                user=self.user,
                title=f'Concern {index}',
                category=Concern.Category.OTHER,
                severity=Concern.Severity.MEDIUM,
                reported_date=timezone.localdate(),
            )

        first = self.client.get(reverse('ofw:portal_concerns'))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.context['page_obj'].paginator.num_pages, 2)
        self.assertEqual(len(first.context['concern_rows']), 10)
        self.assertContains(first, 'Showing')

        second = self.client.get(reverse('ofw:portal_concerns'), {'page': 2})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(second.context['concern_rows']), 2)


@override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
class OFWProfilePictureTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='ofwphoto', password='Passw0rd!23'
        )
        self.profile = OFWProfile.objects.create(
            user=self.user, first_name='Mila', last_name='Santos', country='Kuwait',
        )
        self.client.force_login(self.user)

    def test_profile_picture_upload_and_display(self):
        picture = SimpleUploadedFile('me.jpg', b'\xff\xd8\xff fakejpg', 'image/jpeg')
        response = self.client.post(reverse('ofw:portal_profile'), {
            'first_name': 'Mila',
            'last_name': 'Santos',
            'country': 'Kuwait',
            'email': 'mila@example.com',
            'profile_picture': picture,
        })
        self.assertEqual(response.status_code, 302)
        self.profile.refresh_from_db()
        self.assertTrue(
            self.profile.profile_picture.name.startswith('ofw/profile_pictures/')
        )
        page = self.client.get(reverse('ofw:portal_profile'))
        self.assertContains(page, self.profile.profile_picture.url)

    def test_profile_picture_rejects_non_image(self):
        picture = SimpleUploadedFile('cv.txt', b'not an image', 'text/plain')
        response = self.client.post(reverse('ofw:portal_profile'), {
            'first_name': 'Mila',
            'last_name': 'Santos',
            'country': 'Kuwait',
            'profile_picture': picture,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Upload a JPG, PNG, WEBP or GIF image.')
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.profile_picture)

    def test_profile_list_shows_profile_picture(self):
        staff = User.objects.create_user(
            username='photostaff', password='Passw0rd!23', is_staff=True,
        )
        self.client.force_login(staff)
        self.profile.profile_picture.save(
            'me.jpg',
            SimpleUploadedFile('me.jpg', b'\xff\xd8\xff fakejpg', 'image/jpeg'),
        )
        response = self.client.get(reverse('ofw:profile_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.profile.profile_picture.url)
        self.assertContains(response, 'avatar avatar-sm rounded-circle')


@override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
class ConcernProofUploadTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='ofwproof', password='Passw0rd!23')
        self.profile = OFWProfile.objects.create(
            user=self.user, first_name='Lia', last_name='Cruz', country='Hong Kong',
        )
        self.client.force_login(self.user)

    def test_concern_with_photo_and_video_proof(self):
        photo = SimpleUploadedFile('proof.jpg', b'\xff\xd8\xff fakejpg', 'image/jpeg')
        video = SimpleUploadedFile('proof.mp4', b'\x00\x00\x00 fakemp4', 'video/mp4')
        response = self.client.post(reverse('ofw:portal_concerns'), {
            'category': 'abuse',
            'severity': 'critical',
            'description': 'Physically harmed at work',
            'proof_files': [photo, video],
        })
        self.assertEqual(response.status_code, 302)
        concern = Concern.objects.get(ofw=self.profile, description='Physically harmed at work')
        self.assertEqual(concern.title, 'Physically harmed at work')
        proofs = concern.proofs.all()
        self.assertEqual(proofs.count(), 2)
        self.assertTrue(any(p.is_image for p in proofs))
        self.assertTrue(any(p.is_video for p in proofs))
        for p in proofs:
            self.assertTrue(p.file.name.startswith('concern_proofs/'))
            self.assertTrue(p.file.storage.exists(p.file.name))

    def test_rejects_disallowed_file_type(self):
        bad = SimpleUploadedFile('notes.exe', b'MZ binary', 'application/octet-stream')
        response = self.client.post(reverse('ofw:portal_concerns'), {
            'category': 'other',
            'severity': 'low',
            'description': 'Agency asked for payment',
            'proof_files': [bad],
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'not an accepted file type')
        self.assertFalse(
            Concern.objects.filter(description='Agency asked for payment').exists()
        )

    def test_concern_without_proof_still_works(self):
        response = self.client.post(reverse('ofw:portal_concerns'), {
            'category': 'health',
            'severity': 'medium',
            'description': 'Just text',
        })
        self.assertEqual(response.status_code, 302)
        concern = Concern.objects.get(ofw=self.profile)
        self.assertEqual(concern.title, 'Just text')
        self.assertEqual(concern.proofs.count(), 0)

    def test_concern_without_description_uses_category_as_title(self):
        response = self.client.post(reverse('ofw:portal_concerns'), {
            'category': 'health',
            'severity': 'low',
            'description': '',
        })
        self.assertEqual(response.status_code, 302)
        concern = Concern.objects.get(ofw=self.profile)
        self.assertEqual(concern.title, 'Health / Medical concern')

    def test_portal_page_renders_with_proof_field(self):
        response = self.client.get(reverse('ofw:portal_concerns'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'enctype="multipart/form-data"')
        self.assertContains(response, 'name="proof_files"')
        self.assertContains(response, 'id="concern-camera-btn"')
        self.assertContains(response, 'id="concern-gallery-btn"')
        self.assertContains(response, 'id="concern-camera-input"')
        self.assertContains(response, 'capture="environment"')
        # The fallback device camera must allow both photos and videos.
        self.assertContains(response, 'accept="image/*,video/*"')
        self.assertContains(response, 'id="concernCameraModal"')
        # Tabler's bundled Bootstrap must be reachable as window.bootstrap
        # so the camera modal can actually open.
        self.assertContains(response, 'window.bootstrap = window.bootstrap')
        self.assertContains(response, 'id="concern-camera-video"')
        self.assertContains(response, 'id="concern-camera-shutter"')
        self.assertContains(response, 'id="concern-camera-record"')
        self.assertContains(response, 'id="concern-camera-timer"')
        self.assertContains(response, 'Record Video')
        self.assertContains(response, 'id="concern-proof-preview"')
        self.assertNotContains(response, 'name="title"')

    def test_management_detail_shows_proofs(self):
        concern = Concern.objects.create(
            ofw=self.profile, user=self.user, title='Abuse case',
            category='abuse', severity='high', status='open',
            reported_date=timezone.localdate(), description='Hurt by employer',
        )
        ConcernProof.objects.create(
            concern=concern,
            file=SimpleUploadedFile('evidence.png', b'\x89PNG fakepng', 'image/png'),
            original_name='evidence.png',
        )
        staff = User.objects.create_user(
            username='mgrproof', password='Passw0rd!23', is_staff=True
        )
        concern.user = staff
        concern.save(update_fields=['user'])
        self.client.force_login(staff)
        response = self.client.get(reverse('ofw:concern_detail', args=[concern.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Photo / Video Proof')
        self.assertContains(response, 'evidence.png')

    def test_management_user_redirected_from_portal(self):
        staff = User.objects.create_user(
            username='mgr', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(staff)
        response = self.client.get(reverse('ofw:portal'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('dashboard'))

    def test_admin_sees_ofw_submission_in_console(self):
        self.client.post(reverse('ofw:portal_concerns'), {
            'category': 'documents',
            'severity': 'critical',
            'description': 'Employer took my passport',
        })
        admin = User.objects.create_superuser(
            username='root', email='root@example.com', password='Passw0rd!23'
        )
        self.client.force_login(admin)
        response = self.client.get(reverse('ofw:concern_list'))
        self.assertContains(response, 'Employer took my passport')

    def test_admin_form_lists_ofw_owned_profiles(self):
        admin = User.objects.create_superuser(
            username='root2', email='root2@example.com', password='Passw0rd!23'
        )
        form = CheckInForm(user=admin)
        self.assertIn(self.profile, form.fields['ofw'].queryset)

    def test_admin_can_create_checkin_for_ofw_owned_profile(self):
        admin = User.objects.create_superuser(
            username='root3', email='root3@example.com', password='Passw0rd!23'
        )
        self.client.force_login(admin)
        response = self.client.post(reverse('ofw:checkin_save_ajax'), {
            'ofw': self.profile.pk,
            'checkin_date': '2026-10-01T10:30',
            'method': 'call',
            'condition': 'safe',
            'contact_person': 'Kuya Ben',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CheckIn.objects.get().contact_person, 'Kuya Ben')


@override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
class RecordCleanupTests(TestCase):
    """Deleting records must also remove their files and stale notifications."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='cleanup_ofw', password='Passw0rd!23'
        )
        self.staff = User.objects.create_user(
            username='cleanup_staff', password='Passw0rd!23', is_staff=True
        )
        self.profile = OFWProfile.objects.create(
            user=self.user,
            first_name='Cleanup',
            last_name='Test',
            country='Qatar',
        )

    def test_deleting_concern_removes_proof_files_and_notifications(self):
        concern = Concern.objects.create(
            ofw=self.profile,
            user=self.user,
            title='Concern with proof',
            category='other',
            severity='low',
            status='open',
            reported_date=timezone.localdate(),
        )
        proof = ConcernProof.objects.create(
            concern=concern,
            file=SimpleUploadedFile('proof.png', b'\x89PNG fakepng', 'image/png'),
            original_name='proof.png',
        )
        notification = Notification.objects.create(
            recipient=self.staff,
            title='New concern',
            url=reverse('ofw:concern_detail', args=[concern.pk]),
        )
        proof_path = proof.file.path
        self.assertTrue(os.path.exists(proof_path))

        concern.delete()

        self.assertFalse(os.path.exists(proof_path))
        self.assertFalse(Notification.objects.filter(pk=notification.pk).exists())

    def test_deleting_checkin_removes_notifications(self):
        checkin = CheckIn.objects.create(
            ofw=self.profile,
            user=self.user,
            checkin_date=timezone.now(),
            method=CheckIn.Method.APP,
            condition=CheckIn.Condition.SAFE,
        )
        notification = Notification.objects.create(
            recipient=self.staff,
            title='New check-in',
            url=reverse('ofw:checkin_detail', args=[checkin.pk]),
        )

        checkin.delete()

        self.assertFalse(Notification.objects.filter(pk=notification.pk).exists())

    def test_deleting_profile_removes_picture_and_notifications(self):
        self.profile.profile_picture.save(
            'profile.png',
            SimpleUploadedFile('profile.png', b'\x89PNG fakepng', 'image/png'),
        )
        picture_path = self.profile.profile_picture.path
        notification = Notification.objects.create(
            recipient=self.staff,
            title='New OFW',
            url=reverse('ofw:profile_detail', args=[self.profile.pk]),
        )
        self.assertTrue(os.path.exists(picture_path))

        self.profile.delete()

        self.assertFalse(os.path.exists(picture_path))
        self.assertFalse(Notification.objects.filter(pk=notification.pk).exists())

    def test_replacing_profile_picture_removes_old_file(self):
        self.profile.profile_picture.save(
            'old.png',
            SimpleUploadedFile('old.png', b'\x89PNG oldpng', 'image/png'),
        )
        old_path = self.profile.profile_picture.path
        self.assertTrue(os.path.exists(old_path))

        self.profile.profile_picture.save(
            'new.png',
            SimpleUploadedFile('new.png', b'\x89PNG newpng', 'image/png'),
        )
        new_path = self.profile.profile_picture.path

        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.exists(new_path))

    def test_deleting_report_removes_attachment(self):
        report = MonitoringReport.objects.create(
            user=self.user,
            title='Monthly report',
            period_start=timezone.localdate(),
            period_end=timezone.localdate(),
            attachment=SimpleUploadedFile('report.pdf', b'%PDF fake', 'application/pdf'),
        )
        attachment_path = report.attachment.path
        self.assertTrue(os.path.exists(attachment_path))

        report.delete()

        self.assertFalse(os.path.exists(attachment_path))


class StaffFullAccessTests(TestCase):
    """Staff accounts (non-superuser) see every OFW record, like an admin."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='stafffull', password='Passw0rd!23', is_staff=True
        )
        self.ofw_user = User.objects.create_user(
            username='ofwfull', password='Passw0rd!23'
        )
        self.profile = OFWProfile.objects.create(
            user=self.ofw_user, first_name='Nena', last_name='Diaz', country='Qatar',
        )
        self.concern = Concern.objects.create(
            ofw=self.profile, user=self.ofw_user, title='Withheld wages',
            category='salary', severity='high', status='open',
            reported_date=timezone.localdate(),
        )

    def test_staff_can_open_another_users_profile(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('ofw:profile_detail', args=[self.profile.pk]))
        self.assertEqual(response.status_code, 200)

    def test_staff_can_open_another_users_concern(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('ofw:concern_detail', args=[self.concern.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Withheld wages')

    def test_staff_list_ajax_includes_other_users_records(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('ofw:concern_list_ajax'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Withheld wages')

    def test_staff_form_queryset_lists_all_ofws(self):
        form = CheckInForm(user=self.staff)
        self.assertIn(self.profile, form.fields['ofw'].queryset)

    def test_staff_redirected_away_from_ofw_portal(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('ofw:portal'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('dashboard'))


class DashboardDrilldownTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username='officer2', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(self.staff)
        self.at_risk = OFWProfile.objects.create(
            user=self.staff, first_name='Risky', last_name='One',
            country='Kuwait', welfare_status='distressed',
        )
        self.safe = OFWProfile.objects.create(
            user=self.staff, first_name='Calm', last_name='Two',
            country='Japan', welfare_status='active',
        )
        Concern.objects.create(
            ofw=self.at_risk, user=self.staff, title='Open case',
            category='salary', severity='high', status='open',
            reported_date='2026-10-01',
        )
        Concern.objects.create(
            ofw=self.safe, user=self.staff, title='Closed case',
            category='other', severity='low', status='closed',
            reported_date='2026-09-01',
        )

    def test_dashboard_shows_drilldown_links(self):
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, reverse('ofw:profile_list'))
        self.assertContains(response, reverse('ofw:checkin_list'))
        self.assertContains(response, reverse('ofw:concern_list'))
        self.assertContains(response, reverse('ofw:contact_list'))
        self.assertContains(response, reverse('ofw:report_list'))

    def test_welfare_status_filter_limits_results(self):
        response = self.client.get(
            reverse('ofw:profile_list'),
            {'welfare_status': 'distressed,needs_support'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Risky')
        self.assertNotContains(response, 'Calm')
        self.assertContains(response, 'Filtered view')

    def test_dashboard_deployment_map_lists_countries(self):
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'OFW Deployment Map')
        self.assertContains(response, 'Assignments by Country')
        self.assertContains(response, 'Kuwait')
        self.assertContains(response, 'Japan')
        self.assertContains(
            response, reverse('ofw:profile_list') + '?country=Kuwait'
        )
        self.assertContains(response, 'deployment-map')

    def test_dashboard_map_data_is_valid_json(self):
        import json
        import re

        response = self.client.get(reverse('dashboard'))
        html = response.content.decode()
        regions = json.loads(re.search(r'var regions = (.*?);', html).group(1))
        ofws = json.loads(re.search(r'var ofws = (.*?);', html).group(1))
        self.assertEqual(regions['KW'], 1)
        kuwait = [o for o in ofws if o['country'] == 'Kuwait']
        self.assertTrue(kuwait)
        self.assertEqual(
            kuwait[0]['link'],
            reverse('ofw:profile_detail', args=[self.at_risk.pk]),
        )
        self.assertEqual(kuwait[0]['iso2'], 'KW')

    def test_country_filter_limits_results(self):
        response = self.client.get(
            reverse('ofw:profile_list'), {'country': 'Kuwait'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Risky')
        self.assertNotContains(response, 'Calm')

    def test_country_filter_is_case_insensitive(self):
        response = self.client.get(
            reverse('ofw:profile_list'), {'country': 'kuwait'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Risky')
        self.assertNotContains(response, 'Calm')

    def test_concern_status_filter_limits_results(self):
        response = self.client.get(
            reverse('ofw:concern_list'),
            {'status': 'open,in_progress,escalated'},
        )
        self.assertContains(response, 'Open case')
        self.assertNotContains(response, 'Closed case')

    def test_search_preserves_filter(self):
        response = self.client.get(
            reverse('ofw:profile_list'),
            {'welfare_status': 'distressed', 'q': 'Risky'},
        )
        self.assertContains(response, 'name="welfare_status"')

    def test_dashboard_renders_monitoring_charts(self):
        response = self.client.get(reverse('dashboard'))
        for chart_id in ('welfareChart', 'concernChart', 'checkinTrendChart'):
            with self.subTest(chart_id=chart_id):
                self.assertContains(response, f'id="{chart_id}"')
        self.assertContains(response, 'apexcharts.min.js')
        self.assertContains(response, 'welfare-chart-data')
        self.assertContains(response, 'concern-chart-data')
        self.assertContains(response, 'trend-chart-data')

    def test_dashboard_chart_data_matches_welfare_and_concerns(self):
        import json
        import re

        response = self.client.get(reverse('dashboard'))
        html = response.content.decode()

        welfare = json.loads(
            re.search(
                r'<script id="welfare-chart-data" type="application/json">(.*?)</script>',
                html,
            ).group(1)
        )
        labels = {item['label']: item['value'] for item in welfare}
        self.assertEqual(labels['Stable'], 1)
        self.assertEqual(labels['In Danger'], 1)

        concerns = json.loads(
            re.search(
                r'<script id="concern-chart-data" type="application/json">(.*?)</script>',
                html,
            ).group(1)
        )
        concern_labels = {item['label']: item['value'] for item in concerns}
        self.assertEqual(concern_labels['Salary / Compensation'], 1)


class WelfareStatusClarityTests(TestCase):
    """Welfare labels are plain-English and stale profile data is flagged."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='welfarestaff', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(self.staff)
        self.profile = OFWProfile.objects.create(
            user=self.staff, first_name='Mila', last_name='Santos',
            country='Qatar', welfare_status='active',
        )

    def test_welfare_status_labels_are_plain_english(self):
        labels = dict(WelfareStatus.choices)
        self.assertEqual(labels['active'], 'Stable')
        self.assertEqual(labels['needs_support'], 'Needs Assistance')
        self.assertEqual(labels['distressed'], 'In Danger')
        self.assertEqual(labels['repatriated'], 'Repatriated')
        self.assertEqual(labels['missing'], 'Unreachable')

    def test_profile_detail_warns_when_latest_assessment_disagrees(self):
        WelfareAssessment.objects.create(
            ofw=self.profile, user=self.staff, status='distressed',
            risk_level='high', assessment_date=timezone.localdate(),
        )
        # Simulate a profile whose status was changed by hand after the
        # assessment, which is exactly the drift the warning should catch.
        OFWProfile.objects.filter(pk=self.profile.pk).update(
            welfare_status='active'
        )
        response = self.client.get(
            reverse('ofw:profile_detail', args=[self.profile.pk])
        )
        self.assertContains(response, 'Welfare status may be out of date')
        self.assertContains(response, 'In Danger')

    def test_profile_detail_stays_quiet_when_assessment_matches(self):
        WelfareAssessment.objects.create(
            ofw=self.profile, user=self.staff, status='active',
            risk_level='low', assessment_date=timezone.localdate(),
        )
        response = self.client.get(
            reverse('ofw:profile_detail', args=[self.profile.pk])
        )
        self.assertNotContains(response, 'Welfare status may be out of date')

    def test_dashboard_groups_unreachable_with_needs_attention(self):
        for status in ('needs_support', 'distressed', 'missing'):
            OFWProfile.objects.create(
                user=self.staff, first_name=status, last_name='Case',
                country='Qatar', welfare_status=status,
            )
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'Needs attention')
        self.assertContains(
            response,
            '?welfare_status=needs_support,distressed,missing',
        )


class WelfareStatusAutomationTests(TestCase):
    """Safe automation may raise a status but never silently lowers it."""

    def setUp(self):
        self.ofw_user = User.objects.create_user(
            username='autoofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.ofw_user)
        self.profile = OFWProfile.objects.create(
            user=self.ofw_user, first_name='Ana', last_name='Cruz',
            country='Qatar',
        )

    def test_latest_assessment_sets_profile_status(self):
        WelfareAssessment.objects.create(
            ofw=self.profile, user=None, status='distressed',
            risk_level='high', assessment_date=timezone.localdate(),
        )
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.welfare_status, 'distressed')
        self.assertIsNotNone(self.profile.welfare_status_updated_at)

    def test_older_assessment_does_not_override_current_status(self):
        WelfareAssessment.objects.create(
            ofw=self.profile, user=None, status='active',
            risk_level='low', assessment_date=timezone.localdate(),
        )
        WelfareAssessment.objects.create(
            ofw=self.profile, user=None, status='distressed',
            risk_level='high',
            assessment_date=timezone.localdate() - timedelta(days=10),
        )
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.welfare_status, 'active')

    def test_matching_assessment_refreshes_the_review_clock(self):
        OFWProfile.objects.filter(pk=self.profile.pk).update(
            welfare_status_updated_at=timezone.now() - timedelta(days=45)
        )
        WelfareAssessment.objects.create(
            ofw=self.profile, user=None, status='active',
            risk_level='low', assessment_date=timezone.localdate(),
        )
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.welfare_status_is_stale)

    def test_checkin_escalates_status(self):
        CheckIn.objects.create(
            ofw=self.profile, user=None, checkin_date=timezone.now(),
            method='call', condition='distressed',
        )
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.welfare_status, 'distressed')

    def test_safe_checkin_does_not_clear_in_danger(self):
        self.profile.welfare_status = 'distressed'
        self.profile.save()
        CheckIn.objects.create(
            ofw=self.profile, user=None, checkin_date=timezone.now(),
            method='call', condition='safe',
        )
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.welfare_status, 'distressed')

    def test_safe_checkin_clears_unreachable(self):
        self.profile.welfare_status = 'missing'
        self.profile.save()
        CheckIn.objects.create(
            ofw=self.profile, user=None, checkin_date=timezone.now(),
            method='call', condition='safe',
        )
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.welfare_status, 'active')

    def test_login_clears_unreachable_only(self):
        self.profile.welfare_status = 'missing'
        self.profile.save()
        self.assertTrue(self.client.login(
            username='autoofw', password='Passw0rd!23'
        ))
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.welfare_status, 'active')

    def test_login_does_not_clear_in_danger(self):
        self.profile.welfare_status = 'distressed'
        self.profile.save()
        self.assertTrue(self.client.login(
            username='autoofw', password='Passw0rd!23'
        ))
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.welfare_status, 'distressed')

    def test_stale_status_is_flagged_for_review(self):
        OFWProfile.objects.filter(pk=self.profile.pk).update(
            welfare_status_updated_at=timezone.now() - timedelta(days=45)
        )
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.welfare_status_is_stale)
        self.client.force_login(self.ofw_user)
        response = self.client.get(
            reverse('ofw:profile_detail', args=[self.profile.pk])
        )
        self.assertContains(response, 'Needs review')

    def test_repatriated_status_is_not_flagged_stale(self):
        OFWProfile.objects.filter(pk=self.profile.pk).update(
            welfare_status='repatriated',
            welfare_status_updated_at=timezone.now() - timedelta(days=45),
        )
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.welfare_status_is_stale)

    def test_stale_filter_limits_profile_list(self):
        staff = User.objects.create_user(
            username='autostaff', password='Passw0rd!23', is_staff=True,
        )
        OFWProfile.objects.filter(pk=self.profile.pk).update(
            welfare_status_updated_at=timezone.now() - timedelta(days=45)
        )
        self.client.force_login(staff)
        response = self.client.get(
            reverse('ofw:profile_list'), {'stale': '1'}
        )
        self.assertContains(response, 'Ana')


class AuditLogTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='auditadmin', email='audit@example.com', password='Passw0rd!23'
        )
        self.staff = User.objects.create_user(
            username='auditstaff', password='Passw0rd!23', is_staff=True
        )
        self.ofw = OFWProfile.objects.create(
            user=self.staff, first_name='Lina', last_name='Reyes', country='Dubai',
        )
        self.client.force_login(self.staff)

    def test_creating_a_record_is_audited(self):
        response = self.client.post(reverse('ofw:profile_save_ajax'), {
            'first_name': 'Maria',
            'last_name': 'Santos',
            'country': 'Qatar',
            'welfare_status': 'active',
        })
        self.assertEqual(response.status_code, 200)
        log = AuditLog.objects.get(action=AuditLog.Action.CREATE)
        self.assertEqual(log.user, self.staff)
        self.assertIn('Profile', log.model_name)
        self.assertIn('Maria', log.object_repr)
        self.assertIn('first_name', log.changes)

    def test_updating_a_record_records_changed_fields(self):
        response = self.client.post(reverse('ofw:profile_save_ajax'), {
            'id': self.ofw.pk,
            'first_name': 'Lina',
            'last_name': 'Reyes',
            'country': 'Qatar',
            'welfare_status': 'active',
        })
        self.assertEqual(response.status_code, 200)
        log = AuditLog.objects.get(action=AuditLog.Action.UPDATE)
        self.assertEqual(log.object_id, str(self.ofw.pk))
        self.assertIn('country', log.changes)
        self.assertIn('country', log.change_summary())

    def test_deleting_a_record_is_audited(self):
        profile_id = self.ofw.pk
        self.client.force_login(self.admin)
        response = self.client.post(reverse('ofw:profile_delete_ajax', args=[profile_id]))
        self.assertEqual(response.status_code, 200)
        log = AuditLog.objects.get(action=AuditLog.Action.DELETE)
        self.assertEqual(log.object_id, str(profile_id))
        self.assertFalse(OFWProfile.objects.filter(pk=profile_id).exists())

    def test_export_is_audited(self):
        response = self.client.get(reverse('ofw:profile_export'))
        self.assertEqual(response.status_code, 200)
        log = AuditLog.objects.get(action=AuditLog.Action.EXPORT)
        self.assertIn('count', log.changes)
        self.assertIn('Excel', log.changes)

    def test_superuser_can_open_audit_log_page(self):
        AuditLog.objects.create(
            user=self.staff,
            action=AuditLog.Action.UPDATE,
            model_name='OFW profile',
            object_repr='Lina Reyes',
            changes='{"country": {"from": "Dubai", "to": "Qatar"}}',
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse('ofw:audit_log'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Lina Reyes')
        self.assertContains(response, 'Audit Log')
        self.assertContains(response, 'country')

    def test_staff_cannot_open_audit_log_page(self):
        response = self.client.get(reverse('ofw:audit_log'))
        self.assertEqual(response.status_code, 403)

    def test_audit_log_filters_by_action(self):
        AuditLog.objects.create(user=self.staff, action=AuditLog.Action.CREATE, object_repr='Created record')
        AuditLog.objects.create(user=self.staff, action=AuditLog.Action.DELETE, object_repr='Deleted record')
        self.client.force_login(self.admin)
        response = self.client.get(reverse('ofw:audit_log'), {'action': 'delete'})
        self.assertContains(response, 'Deleted record')
        self.assertNotContains(response, 'Created record')

    def test_audit_log_separates_account_and_ofw_entries(self):
        AuditLog.objects.create(
            user=self.staff, action=AuditLog.Action.CREATE,
            model_name='User', object_repr='new_user',
        )
        AuditLog.objects.create(
            user=self.staff, action=AuditLog.Action.UPDATE,
            model_name='Agency', object_repr='Alpha Agency',
        )
        AuditLog.objects.create(
            user=self.staff, action=AuditLog.Action.UPDATE,
            model_name='OFW profile', object_repr='Lina Reyes',
        )
        self.client.force_login(self.admin)

        users_page = self.client.get(
            reverse('ofw:audit_log'), {'category': 'users'}
        )
        self.assertContains(users_page, 'new_user')
        self.assertNotContains(users_page, 'Alpha Agency')
        self.assertNotContains(users_page, 'Lina Reyes')

        agencies_page = self.client.get(
            reverse('ofw:audit_log'), {'category': 'agencies'}
        )
        self.assertContains(agencies_page, 'Alpha Agency')
        self.assertNotContains(agencies_page, 'new_user')

        ofw_page = self.client.get(
            reverse('ofw:audit_log'), {'category': 'ofw'}
        )
        self.assertContains(ofw_page, 'Lina Reyes')
        self.assertNotContains(ofw_page, 'new_user')

        tabs = {tab['value']: tab for tab in users_page.context['category_tabs']}
        self.assertEqual(tabs['users']['count'], 1)
        self.assertEqual(tabs['agencies']['count'], 1)
        self.assertEqual(tabs['ofw']['count'], 1)
        self.assertTrue(tabs['users']['active'])

    def test_audit_log_link_only_for_superusers(self):
        self.client.force_login(self.staff)
        staff_response = self.client.get(reverse('dashboard'))
        self.assertNotContains(staff_response, reverse('ofw:audit_log'))

        self.client.force_login(self.admin)
        admin_response = self.client.get(reverse('dashboard'))
        self.assertContains(admin_response, reverse('ofw:audit_log'))


class CheckInDetailTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username='officer3', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(self.staff)
        self.profile = OFWProfile.objects.create(
            user=self.staff, first_name='Nora', last_name='Cruz', country='Qatar',
        )
        self.checkin = CheckIn.objects.create(
            ofw=self.profile, user=self.staff, checkin_date=timezone.now(),
            method='call', condition='safe', contact_person='Kuya Ben (manager)',
            notes='Checked in by phone; doing well and in good spirits.',
        )

    def test_detail_page_renders(self):
        response = self.client.get(reverse('ofw:checkin_detail', args=[self.checkin.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'ofw/checkin_detail.html')
        self.assertContains(response, 'Nora')
        self.assertContains(response, 'Checked in by phone')
        self.assertContains(response, 'Kuya Ben (manager)')

    def test_list_shows_view_action(self):
        response = self.client.get(reverse('ofw:checkin_list'))
        self.assertContains(
            response,
            reverse('ofw:checkin_detail', args=[self.checkin.pk]),
        )

    def test_other_user_cannot_view_detail(self):
        other = User.objects.create_user(username='other2', password='Passw0rd!23')
        self.client.force_login(other)
        response = self.client.get(reverse('ofw:checkin_detail', args=[self.checkin.pk]))
        self.assertEqual(response.status_code, 404)


class ConcernDetailTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username='officer4', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(self.staff)
        self.profile = OFWProfile.objects.create(
            user=self.staff, first_name='Rina', last_name='Lopez', country='Kuwait',
        )
        self.concern = Concern.objects.create(
            ofw=self.profile, user=self.staff, title='Unpaid overtime',
            category='salary', severity='high', status='open',
            reported_date=timezone.localdate(),
            description='Overtime hours were not paid for the last three months.',
        )

    def test_detail_page_renders(self):
        response = self.client.get(reverse('ofw:concern_detail', args=[self.concern.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'ofw/concern_detail.html')
        self.assertContains(response, 'Unpaid overtime')
        self.assertContains(response, 'Overtime hours were not paid')

    def test_detail_page_shows_identical_description_only_once(self):
        concern = Concern.objects.create(
            ofw=self.profile, user=self.staff,
            title='Wages not paid', description='Wages not paid',
            category='salary', severity='medium', status='open',
            reported_date=timezone.localdate(),
        )
        response = self.client.get(
            reverse('ofw:concern_detail', args=[concern.pk])
        )
        self.assertContains(response, 'Wages not paid')
        self.assertNotContains(response, '>Description</h3>')

    def test_detail_page_keeps_description_when_it_adds_detail(self):
        response = self.client.get(
            reverse('ofw:concern_detail', args=[self.concern.pk])
        )
        self.assertContains(response, '>Description</h3>')
        self.assertContains(response, 'Overtime hours were not paid')

    def test_detail_heading_truncates_a_long_title(self):
        long_title = (
            'Pang lampusan ko ni guro pala akon mga ka trabaho ay '
            'isa ka malawig nga istorya nga indi dapat maulohan '
            'sing bug-os nga teksto'
        )
        concern = Concern.objects.create(
            ofw=self.profile, user=self.staff,
            title=long_title, description=f'{long_title} plus more details.',
            category='work_environment', severity='medium', status='open',
            reported_date=timezone.localdate(),
        )
        response = self.client.get(
            reverse('ofw:concern_detail', args=[concern.pk])
        )
        self.assertContains(response, '…')
        self.assertContains(response, '>Description</h3>')

    def test_long_legacy_title_still_shows_the_full_description(self):
        text = ('A very long legacy concern title that was saved before the '
                'automatic short labels existed and therefore repeats itself.')
        concern = Concern.objects.create(
            ofw=self.profile, user=self.staff, title=text, description=text,
            category='other', severity='medium', status='open',
            reported_date=timezone.localdate(),
        )
        response = self.client.get(
            reverse('ofw:concern_detail', args=[concern.pk])
        )
        self.assertContains(response, '>Description</h3>')
        self.assertContains(response, text)

    def test_build_title_uses_the_first_sentence(self):
        concern = Concern(
            description='Wages are missing. The employer stopped paying.',
        )
        self.assertEqual(concern.build_title(), 'Wages are missing.')

    def test_extra_description_drops_the_repeated_first_sentence(self):
        concern = Concern(
            title='Wages are missing.',
            description='Wages are missing. The employer stopped paying.',
        )
        self.assertEqual(concern.extra_description, 'The employer stopped paying.')

    def test_list_shows_view_action(self):
        response = self.client.get(reverse('ofw:concern_list'))
        self.assertContains(
            response,
            reverse('ofw:concern_detail', args=[self.concern.pk]),
        )

    def test_list_does_not_repeat_the_description_column(self):
        response = self.client.get(reverse('ofw:concern_list'))
        self.assertContains(response, 'Concern')
        self.assertNotContains(response, '>Description</th>')
        # The concern label is shown once and links to the full details.
        self.assertContains(response, 'Unpaid overtime')

    def test_list_shows_category_under_the_label_and_keeps_severity_column(self):
        response = self.client.get(reverse('ofw:concern_list'))
        self.assertContains(response, 'Salary / Compensation')
        self.assertContains(response, '<th>Severity</th>')
        self.assertNotContains(response, '<th>Category</th>')
        self.assertContains(response, 'text-nowrap')

    def test_list_column_order_matches_the_ofw_portal(self):
        response = self.client.get(reverse('ofw:concern_list'))
        body = response.content.decode()
        headers = ['Concern', 'OFW', 'Severity', 'Status', 'Proof', 'Reported']
        positions = [body.index(f'<th>{label}</th>') for label in headers]
        self.assertEqual(positions, sorted(positions))
        # The decorative row number is dropped to keep the table narrow.
        self.assertNotContains(response, '<th>#</th>')

    def test_list_shows_a_proof_count(self):
        ConcernProof.objects.create(
            concern=self.concern,
            file=SimpleUploadedFile('proof.png', b'\x89PNG fakepng', 'image/png'),
            original_name='proof.png',
        )
        response = self.client.get(reverse('ofw:concern_list'))
        self.assertContains(response, '<th>Proof</th>')
        self.assertContains(response, 'fas fa-image')
        self.assertContains(response, '1 proof file')

    def test_other_user_cannot_view_detail(self):
        other = User.objects.create_user(username='other3', password='Passw0rd!23')
        self.client.force_login(other)
        response = self.client.get(reverse('ofw:concern_detail', args=[self.concern.pk]))
        self.assertEqual(response.status_code, 404)

    def test_staff_do_not_type_a_title(self):
        form = ConcernForm(user=self.staff)
        self.assertNotIn('title', form.fields)

        response = self.client.get(reverse('ofw:concern_list'))
        self.assertNotContains(response, 'name="title"')
        self.assertContains(response, 'labelled automatically')

    def test_staff_concern_gets_an_automatic_title(self):
        form = ConcernForm(
            data={
                'ofw': self.profile.pk,
                'category': 'salary',
                'severity': 'medium',
                'status': 'open',
                'reported_date': timezone.localdate().isoformat(),
                'description': '  Wages   not paid for two months  ',
            },
            user=self.staff,
        )
        self.assertTrue(form.is_valid(), form.errors)
        concern = form.save()
        self.assertEqual(concern.title, 'Wages not paid for two months')

    def test_staff_concern_without_description_uses_category(self):
        form = ConcernForm(
            data={
                'ofw': self.profile.pk,
                'category': 'health',
                'severity': 'medium',
                'status': 'open',
                'reported_date': timezone.localdate().isoformat(),
                'description': '',
            },
            user=self.staff,
        )
        self.assertTrue(form.is_valid(), form.errors)
        concern = form.save()
        self.assertEqual(concern.title, 'Health / Medical concern')


class EmergencyContactActionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='root4', email='root4@example.com', password='Passw0rd!23'
        )
        self.client.force_login(self.admin)
        self.owwa = EmergencyContact.objects.create(
            name='OWWA Hotline', contact_type='owwa', country='Philippines',
            phone='+63 2 8551 1545', email='owwa@owwa.gov.ph',
        )
        self.custom = EmergencyContact.objects.create(
            name='Partner Site', contact_type='other', phone='09171234567',
            website='https://example.com',
        )
        self.hospital = EmergencyContact.objects.create(
            name='City Clinic', contact_type='hospital', phone='09179999999',
        )

    def test_website_url_fallbacks(self):
        self.assertEqual(self.custom.website_url(), 'https://example.com')
        self.assertEqual(self.owwa.website_url(), 'https://owwa.gov.ph')
        self.assertEqual(self.hospital.website_url(), '')

    def test_contact_form_explains_country_and_city(self):
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertContains(response, 'Deployment country this contact applies to')
        self.assertContains(response, 'City / Area')
        self.assertContains(response, 'Shown to OFWs so offices in the same country')

    def test_contact_form_offers_country_and_city_suggestions(self):
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertContains(response, 'list="crud-country-options"')
        self.assertContains(response, 'list="crud-city-options"')
        self.assertContains(
            response,
            'data-cities-url="' + reverse('ofw:contact_cities') + '"',
        )
        self.assertContains(response, '<option value="Saudi Arabia">')

    def test_contact_form_hides_fields_that_do_not_apply(self):
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertContains(
            response,
            'data-public-types="emergency,embassy,polo,owwa,dmw,police,fire,hospital"',
        )
        self.assertContains(response, 'applyContactFieldVisibility')
        form = EmergencyContactForm()
        self.assertIn(
            'data-public-types', form.fields['contact_type'].widget.attrs
        )

    def test_contact_cities_returns_suggestions_for_country(self):
        response = self.client.get(
            reverse('ofw:contact_cities'), {'country': 'Saudi Arabia'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('Riyadh', response.json()['cities'])

    def test_contact_form_canonicalizes_country_aliases(self):
        form = EmergencyContactForm(
            data={
                'name': 'POLO Riyadh',
                'contact_type': 'polo',
                'country': 'KSA',
                'city': 'Riyadh',
                'phone': '+966 11 000 0000',
            },
            user=self.admin,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['country'], 'Saudi Arabia')

    def test_contact_form_assigns_owner_ofw(self):
        ofw_user = User.objects.create_user(
            username='owner1', password='Passw0rd!23'
        )
        mark_as_ofw(ofw_user)
        OFWProfile.objects.create(
            user=ofw_user, first_name='Liza', last_name='Santos',
            country='Saudi Arabia',
        )
        form = EmergencyContactForm(
            data={
                'name': 'Mama Santos',
                'contact_type': 'family',
                'user': ofw_user.pk,
                'relationship': 'Mother',
                'phone': '09171234567',
            },
            user=self.admin,
        )
        self.assertTrue(form.is_valid(), form.errors)
        contact = form.save()
        self.assertEqual(contact.user, ofw_user)
        self.assertEqual(contact.owner_label, 'Liza Santos')
        self.assertEqual(contact.visibility, 'private')

    def test_list_explains_owner_and_visibility(self):
        ofw_user = User.objects.create_user(
            username='owner2', password='Passw0rd!23'
        )
        mark_as_ofw(ofw_user)
        OFWProfile.objects.create(
            user=ofw_user, first_name='Liza', last_name='Santos',
            country='Saudi Arabia',
        )
        EmergencyContact.objects.create(
            user=ofw_user, name='Mama Santos', contact_type='family',
            phone='09171234567',
        )
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertContains(response, 'Owner')
        self.assertContains(response, 'Shown to OFWs')
        self.assertContains(response, 'Liza Santos')
        self.assertContains(response, '>Private</span>')
        self.assertContains(response, '>National</span>')
        self.assertContains(response, 'Shared hotline')
        self.assertContains(response, '>No country</span>')
        self.assertContains(response, 'Public hotlines (Emergency')

    def test_list_combines_city_and_country_into_location(self):
        EmergencyContact.objects.create(
            name='POLO Riyadh', contact_type='polo', country='KSA',
            city='Riyadh', phone='+966 11 000 0000',
        )
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertContains(response, '>Location</th>')
        self.assertContains(response, 'Riyadh, Saudi Arabia')
        self.assertNotContains(response, '>Country</th>')
        self.assertNotContains(response, '>City / Area</th>')
        self.assertEqual(
            EmergencyContact.objects.get(name='POLO Riyadh').location_label,
            'Riyadh, Saudi Arabia',
        )

    def test_delete_all_button_hidden_on_contacts(self):
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertNotContains(response, 'Delete All Records')

        staff = User.objects.create_user(
            username='staffcontacts', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(staff)
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertNotContains(response, 'Delete All Records')

    def test_local_hotline_visibility(self):
        contact = EmergencyContact.objects.create(
            name='POLO Riyadh', contact_type='polo',
            country='Saudi Arabia', phone='+966 11 000 0000',
        )
        self.assertEqual(contact.visibility, 'local')
        self.assertEqual(contact.visibility_label, 'Local')

    def test_blank_type_defaults_to_family_for_ofw_contact(self):
        ofw_user = User.objects.create_user(
            username='owner3', password='Passw0rd!23'
        )
        mark_as_ofw(ofw_user)
        OFWProfile.objects.create(
            user=ofw_user, first_name='Liza', last_name='Santos',
            country='Saudi Arabia',
        )
        contact = EmergencyContact.objects.create(
            user=ofw_user, name='Legacy contact', contact_type='',
            phone='09171234567',
        )
        self.assertEqual(contact.type_key, 'family')
        self.assertEqual(contact.type_label, 'Family / Next of Kin')
        self.assertEqual(contact.visibility, 'private')
        self.assertEqual(contact.owner_label, 'Liza Santos')

        response = self.client.get(reverse('ofw:contact_list'))
        self.assertContains(response, '>Family / Next of Kin</span>')
        self.assertContains(response, '>Private</span>')
        self.assertContains(response, 'Liza Santos')

    def test_list_shows_call_and_website_actions(self):
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertContains(response, 'tel:+63285511545')
        self.assertContains(response, 'https://owwa.gov.ph')
        self.assertContains(response, 'https://example.com')

    def test_list_hides_website_action_for_type_without_site(self):
        response = self.client.get(
            reverse('ofw:contact_list'), {'contact_type': 'hospital'}
        )
        self.assertNotContains(response, 'Open Website')
        self.assertNotContains(response, 'fa-globe')

    def test_list_can_open_website_in_new_tab(self):
        response = self.client.get(reverse('ofw:contact_list'))
        self.assertContains(response, 'target="_blank"')

    def test_portal_contacts_shows_call_and_website_actions(self):
        ofw = User.objects.create_user(username='ofw_contact', password='Passw0rd!23')
        mark_as_ofw(ofw)
        EmergencyContact.objects.create(
            name='OWWA Hotline', contact_type='owwa', country='Philippines',
            phone='+63 2 8551 1545', user=None,
        )
        self.client.force_login(ofw)
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'tel:+63285511545')
        self.assertContains(response, 'https://owwa.gov.ph')


class CountryHotlineDataTests(SimpleTestCase):
    """Bundled data must cover every country in the profile datalist."""

    def test_every_country_has_a_fallback_number(self):
        missing = [
            country for country in COUNTRY_CHOICES
            if not COUNTRY_HOTLINES.get(country)
        ]
        self.assertEqual(missing, [])

        for country, entries in COUNTRY_HOTLINES.items():
            with self.subTest(country=country):
                self.assertTrue(entries)
                numbers = [entry['phone'] for entry in entries]
                self.assertEqual(len(numbers), len(set(numbers)))
                valid_types = {
                    choice[0] for choice in EmergencyContact.ContactType.choices
                }
                for entry in entries:
                    self.assertTrue(entry['name'].strip())
                    self.assertTrue(entry['phone'].strip())
                    self.assertIn(entry['contact_type'], valid_types)

    def test_philippine_numbers_are_bundled(self):
        phones = {row['phone'] for row in PHILIPPINE_HOTLINES}
        self.assertIn('911', phones)
        self.assertIn('1348', phones)
        self.assertIn('+63 2 8551 1545', phones)

    def test_country_aliases_resolve(self):
        self.assertEqual(canonical_country('UAE'), 'United Arab Emirates')
        self.assertEqual(canonical_country('u.a.e.'), 'United Arab Emirates')
        self.assertEqual(canonical_country('KSA'), 'Saudi Arabia')
        self.assertEqual(canonical_country('qatar'), 'Qatar')

    def test_aliases_point_to_known_countries(self):
        unknown = {
            alias: country
            for alias, country in COUNTRY_ALIASES.items()
            if country not in COUNTRY_CHOICES
        }
        self.assertEqual(unknown, {})
        for country in COUNTRY_CHOICES:
            self.assertEqual(canonical_country(country), country)

    def test_philippines_is_not_duplicated_in_local_list(self):
        self.assertEqual(automatic_local_hotlines('Philippines'), [])


class LocationHotlineTests(TestCase):
    """The portal shows hotlines automatically for the OFW's deployment country."""

    def setUp(self):
        self.ofw = User.objects.create_user(
            username='hotline_ofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.ofw)
        self.profile = OFWProfile.objects.create(
            user=self.ofw, first_name='Ana', last_name='Cruz',
            country='Qatar', city_abroad='Doha',
        )
        EmergencyContact.objects.create(
            name='Philippine Embassy — Doha', contact_type='embassy',
            country='Qatar', city='Doha', phone='+974 4400 0000', user=None,
        )
        EmergencyContact.objects.create(
            name='POLO Doha', contact_type='polo',
            country='Qatar', city='Doha', phone='+974 4400 1111', user=None,
        )
        EmergencyContact.objects.create(
            name='DMW Action Center', contact_type='dmw',
            country='Philippines', city='Mandaluyong', phone='1348', user=None,
        )
        EmergencyContact.objects.create(
            name='Hong Kong Consulate', contact_type='embassy',
            country='Hong Kong', city='Central', phone='+852 2823 8500', user=None,
        )
        self.client.force_login(self.ofw)

    def test_location_hotlines_shown_automatically(self):
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'Hotlines for Qatar')
        self.assertContains(response, 'Philippine Embassy — Doha')
        self.assertContains(response, 'POLO Doha')

    def test_static_local_emergency_number_shown(self):
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'Qatar emergency hotline')
        self.assertContains(response, 'tel:999')
        self.assertContains(response, 'Police, fire, and medical emergencies.')

    def test_national_hotline_always_shown(self):
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'National Hotlines')
        self.assertContains(response, 'DMW Action Center')

    def test_philippine_hotlines_are_automatic(self):
        EmergencyContact.objects.filter(country='Philippines').delete()
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'Philippines National Emergency Hotline')
        self.assertContains(response, 'OWWA 24/7 Hotline')
        self.assertContains(response, 'Philippine Red Cross')
        self.assertContains(response, 'tel:911')

    def test_other_country_hotline_not_shown(self):
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertNotContains(response, 'Hong Kong Consulate')
        self.assertNotContains(response, 'Japan police')

    def test_country_alias_uses_canonical_hotlines(self):
        self.profile.country = 'UAE'
        self.profile.save(update_fields=['country'])
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'Hotlines for United Arab Emirates')
        self.assertContains(response, 'United Arab Emirates police')

    def test_philippines_uses_national_hotlines_without_empty_local_card(self):
        self.profile.country = 'Philippines'
        self.profile.city_abroad = 'Manila'
        self.profile.save(update_fields=['country', 'city_abroad'])
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'Philippines National Emergency Hotline')
        self.assertNotContains(response, 'Hotlines for Philippines')
        self.assertNotContains(response, 'No hotlines are on file for')

    def test_blank_country_still_shows_philippine_hotlines(self):
        self.profile.country = ''
        self.profile.save(update_fields=['country'])
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'Philippines National Emergency Hotline')
        self.assertContains(response, 'Set your')
        self.assertNotContains(response, 'Hotlines for Qatar')

    def test_personal_family_contact_hidden_from_hotlines(self):
        other = User.objects.create_user(username='other_ofw', password='Passw0rd!23')
        mark_as_ofw(other)
        EmergencyContact.objects.create(
            name='Other Family Member', contact_type='family',
            country='Qatar', phone='+63 917 000 0000',
            user=other,
        )
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertNotContains(response, 'Other Family Member')


class FamilyContactTests(TestCase):
    """OFWs add, edit and remove their own family emergency contacts directly."""

    def setUp(self):
        self.ofw = User.objects.create_user(
            username='req_ofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.ofw)
        self.profile = OFWProfile.objects.create(
            user=self.ofw, first_name='Rico', last_name='Bautista', country='Kuwait',
        )

    def _add_contact(self):
        self.client.force_login(self.ofw)
        return self.client.post(reverse('ofw:portal_contacts'), {
            'name': 'Liza Bautista',
            'relationship': 'Spouse',
            'phone': '+63 917 555 1234',
            'email': '',
            'address': '10 Rizal St., Cebu City',
            'notes': '',
        })

    def test_adding_a_family_contact_does_not_notify_managers(self):
        staff = User.objects.create_user(
            username='contactstaff', password='Passw0rd!23', is_staff=True
        )
        self._add_contact()
        self.assertFalse(Notification.objects.filter(recipient=staff).exists())

    def test_post_without_profile_redirects_instead_of_500(self):
        self.profile.delete()
        self.client.force_login(self.ofw)
        response = self.client.post(reverse('ofw:portal_contacts'), {
            'name': 'No Profile Contact',
            'relationship': 'Parent',
            'phone': '+63 917 000 1111',
            'email': '',
            'address': '',
            'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            EmergencyContact.objects.filter(user=self.ofw).exists()
        )

    def test_ofw_adds_family_contact_directly(self):
        response = self._add_contact()
        self.assertEqual(response.status_code, 302)
        contact = EmergencyContact.objects.get(user=self.ofw)
        self.assertEqual(contact.contact_type, 'family')
        self.assertEqual(contact.name, 'Liza Bautista')
        self.assertEqual(contact.relationship, 'Spouse')
        self.assertEqual(contact.phone, '+63 917 555 1234')

    def test_added_contact_appears_in_portal(self):
        self._add_contact()
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'Liza Bautista')
        self.assertContains(response, 'Spouse')
    def test_ofw_can_edit_own_contact(self):
        self._add_contact()
        contact = EmergencyContact.objects.get(user=self.ofw)
        response = self.client.post(
            reverse('ofw:portal_contact_edit', args=[contact.pk]),
            {
                'name': 'Liza Bautista-Santos',
                'relationship': 'Spouse',
                'phone': '+63 917 555 9999',
                'email': 'liza@example.com',
                'address': '10 Rizal St., Cebu City',
                'notes': '',
            },
        )
        self.assertEqual(response.status_code, 302)
        contact.refresh_from_db()
        self.assertEqual(contact.name, 'Liza Bautista-Santos')
        self.assertEqual(contact.phone, '+63 917 555 9999')

    def test_ofw_can_delete_own_contact(self):
        self._add_contact()
        contact = EmergencyContact.objects.get(user=self.ofw)
        response = self.client.post(
            reverse('ofw:portal_contact_delete', args=[contact.pk]),
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(EmergencyContact.objects.filter(user=self.ofw).exists())

    def test_delete_requires_post(self):
        self._add_contact()
        contact = EmergencyContact.objects.get(user=self.ofw)
        self.client.get(reverse('ofw:portal_contact_delete', args=[contact.pk]))
        self.assertTrue(EmergencyContact.objects.filter(pk=contact.pk).exists())

    def test_owned_public_hotline_not_listed_as_family_contact(self):
        EmergencyContact.objects.create(
            user=self.ofw, name='OWWA Hotline', phone='1348',
            contact_type=EmergencyContact.ContactType.OWWA, country='Philippines',
        )
        self.client.force_login(self.ofw)
        response = self.client.get(reverse('ofw:portal_contacts'))
        body = response.content.decode()
        family_start = body.find('My Family Emergency Contacts')
        family_end = body.find('Add a Family Emergency Contact', family_start)
        family_section = body[family_start:family_end]
        self.assertNotIn('OWWA Hotline', family_section)

    def test_ofw_can_delete_non_family_personal_contact(self):
        employer = EmergencyContact.objects.create(
            user=self.ofw, name='Al Noor Construction HR', phone='+966 11 000 0000',
            contact_type='employer',
        )
        self.client.force_login(self.ofw)
        response = self.client.post(
            reverse('ofw:portal_contact_delete', args=[employer.pk]),
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(EmergencyContact.objects.filter(pk=employer.pk).exists())

    def test_ofw_cannot_edit_or_delete_others_contact(self):
        other = User.objects.create_user(username='other_ofw', password='Passw0rd!23')
        mark_as_ofw(other)
        other_contact = EmergencyContact.objects.create(
            user=other, name='Other Contact', contact_type='family', phone='09171112222',
        )
        self.client.force_login(self.ofw)
        edit = self.client.get(
            reverse('ofw:portal_contact_edit', args=[other_contact.pk])
        )
        self.assertEqual(edit.status_code, 404)
        delete = self.client.post(
            reverse('ofw:portal_contact_delete', args=[other_contact.pk])
        )
        self.assertEqual(delete.status_code, 404)
        self.assertTrue(EmergencyContact.objects.filter(pk=other_contact.pk).exists())

    def test_contact_form_renders(self):
        self.client.force_login(self.ofw)
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'Add a Family Emergency Contact')
        self.assertContains(response, 'No family contacts yet')
        self.assertContains(response, 'addContactPanel')
        self.assertNotContains(response, 'Request a Family Emergency Contact')


class ContactLayoutRegressionTests(TestCase):
    """Hotlines and family contacts stay readable on small screens.

    Both pages share ``ofw/portal/_contact_item.html`` instead of tables so the
    "National hotlines" and family contact details never scatter into columns
    or force a horizontal scroll on phones.
    """

    def setUp(self):
        self.ofw = User.objects.create_user(
            username='layout_ofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.ofw)
        self.profile = OFWProfile.objects.create(
            user=self.ofw, first_name='Mia', last_name='Santos', country='Kuwait',
            city_abroad='Kuwait City',
        )
        EmergencyContact.objects.create(
            user=self.ofw, name='Liza Santos', contact_type='family',
            relationship='Mother', phone='+63 917 555 1234',
            address='10 Rizal St., Cebu City',
        )
        self.client.force_login(self.ofw)

    def test_sos_page_uses_shared_contact_cards(self):
        response = self.client.get(reverse('ofw:portal_sos'))
        self.assertContains(response, 'kt-contact-list')
        self.assertContains(response, 'kt-contact-item')
        self.assertContains(response, 'National Hotlines')
        self.assertContains(response, 'Liza Santos')
        self.assertContains(response, 'tel:+639175551234')
        # The old hotline table row partial is gone from the page.
        self.assertNotContains(response, 'sos-number')
        self.assertNotContains(response, '<th>Office</th>')

    def test_manage_contacts_page_uses_shared_contact_cards(self):
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'kt-contact-list')
        self.assertContains(response, 'kt-contact-item')
        self.assertContains(response, 'Need help now?')
        self.assertContains(response, 'National Hotlines')
        self.assertContains(response, 'Liza Santos')
        self.assertContains(response, 'Mother')
        self.assertContains(response, 'title="Edit"')
        self.assertContains(response, 'title="Remove"')
        self.assertNotContains(response, '<th>Office</th>')

    def test_contact_pages_do_not_fall_back_to_tables(self):
        for url_name in ('ofw:portal_sos', 'ofw:portal_contacts'):
            with self.subTest(page=url_name):
                response = self.client.get(reverse(url_name))
                self.assertNotContains(response, 'table-responsive')


class EmergencySosTests(TestCase):
    """The one-tap SOS page and the Call / WhatsApp / Viber deep links."""

    def setUp(self):
        self.ofw = User.objects.create_user(username='sos_ofw', password='Passw0rd!23')
        mark_as_ofw(self.ofw)
        self.profile = OFWProfile.objects.create(
            user=self.ofw, first_name='Nico', last_name='Cruz', country='United Arab Emirates',
        )
        self.client.force_login(self.ofw)

    def test_sos_page_renders(self):
        response = self.client.get(reverse('ofw:portal_sos'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'ofw/portal/sos.html')
        self.assertContains(response, 'In an emergency, call right away')

    def test_portal_home_links_to_sos(self):
        response = self.client.get(reverse('ofw:portal'))
        self.assertContains(response, reverse('ofw:portal_sos'))

    def test_sos_lists_local_and_national_hotlines(self):
        EmergencyContact.objects.create(
            user=self.ofw, name='Philippine Embassy — Abu Dhabi', phone='+971 2 419 2000',
            contact_type='embassy', country='United Arab Emirates',
        )
        EmergencyContact.objects.create(
            user=self.ofw, name='OWWA Hotline', phone='1348',
            contact_type='owwa', country='Philippines',
        )
        response = self.client.get(reverse('ofw:portal_sos'))
        self.assertContains(response, 'Philippine Embassy — Abu Dhabi')
        self.assertContains(response, 'OWWA Hotline')

    def test_dial_and_messaging_links_are_clean(self):
        contact = EmergencyContact.objects.create(
            user=self.ofw, name='Mama', phone='+63 917 555 1234',
            contact_type='family',
        )
        self.assertEqual(contact.dial_number, '+639175551234')
        self.assertEqual(contact.whatsapp_url, 'https://wa.me/639175551234')
        self.assertEqual(contact.viber_url, 'viber://chat?number=%2B639175551234')

        response = self.client.get(reverse('ofw:portal_sos'))
        self.assertContains(response, 'tel:+639175551234')
        self.assertContains(response, 'https://wa.me/639175551234')
        self.assertContains(response, 'viber://chat?number=%2B639175551234')

    def test_public_hotline_hides_messaging_links(self):
        EmergencyContact.objects.create(
            name='Philippine Embassy — Abu Dhabi', phone='+971 2 419 2000',
            contact_type='embassy', country='United Arab Emirates',
        )
        EmergencyContact.objects.create(
            user=self.ofw, name='Mama', phone='+63 917 555 1234',
            contact_type='family',
        )
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertNotContains(response, 'https://wa.me/97124192000')
        self.assertNotContains(response, 'viber://chat?number=%2B97124192000')
        self.assertContains(response, 'https://wa.me/639175551234')
        self.assertContains(response, 'viber://chat?number=%2B639175551234')

    def test_sos_includes_static_local_and_philippine_hotlines(self):
        response = self.client.get(reverse('ofw:portal_sos'))
        self.assertContains(response, 'United Arab Emirates police')
        self.assertContains(response, 'tel:999')
        self.assertContains(response, 'Philippine Red Cross')

    def test_sos_requires_ofw_account(self):
        staff = User.objects.create_user(
            username='sos_staff', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(staff)
        response = self.client.get(reverse('ofw:portal_sos'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('dashboard'))


class NotificationTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username='notif_staff', password='Passw0rd!23', is_staff=True
        )
        self.ofw_user = User.objects.create_user(
            username='notif_ofw', password='Passw0rd!23'
        )
        self.profile = OFWProfile.objects.create(
            user=self.ofw_user,
            first_name='Liza',
            last_name='Cruz',
            country='Qatar',
        )

    def test_ofw_concern_notifies_managers(self):
        self.client.force_login(self.ofw_user)
        response = self.client.post(reverse('ofw:portal_concerns'), {
            'category': 'salary',
            'severity': 'high',
            'description': 'No overtime pay for two months',
        })
        self.assertEqual(response.status_code, 302)

        notification = Notification.objects.filter(recipient=self.staff).first()
        self.assertIsNotNone(notification)
        self.assertIn('New concern from Liza Cruz', notification.title)
        self.assertEqual(notification.level, Notification.Level.DANGER)
        concern = Concern.objects.get(description='No overtime pay for two months')
        self.assertEqual(notification.url, reverse('ofw:concern_detail', args=[concern.pk]))

    def test_ofw_checkin_notifies_managers(self):
        self.client.force_login(self.ofw_user)
        response = self.client.post(reverse('ofw:portal_checkins'), {
            'method': 'call',
            'condition': 'needs_assistance',
            'contact_person': 'Ate Grace',
            'notes': 'Need help',
        })
        self.assertEqual(response.status_code, 302)

        notification = Notification.objects.filter(recipient=self.staff).first()
        self.assertIsNotNone(notification)
        self.assertIn('New check-in from Liza Cruz', notification.title)
        self.assertIn('Ate Grace', notification.message)
        self.assertEqual(notification.level, Notification.Level.WARNING)

    def test_management_checkin_notifies_ofw_with_contact(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('ofw:checkin_save_ajax'), {
            'ofw': self.profile.pk,
            'checkin_date': '2026-10-01T10:30',
            'method': 'call',
            'condition': 'safe',
            'contact_person': 'Ate Grace',
            'notes': 'Reached by phone',
        })
        self.assertEqual(response.status_code, 200)

        notification = Notification.objects.filter(recipient=self.ofw_user).first()
        self.assertIsNotNone(notification)
        self.assertIn('Management logged a check-in', notification.message)
        self.assertIn('Ate Grace', notification.message)
        self.assertEqual(notification.level, Notification.Level.SUCCESS)

    def test_management_concern_status_change_notifies_ofw(self):
        self.client.force_login(self.staff)
        create = self.client.post(reverse('ofw:concern_save_ajax'), {
            'ofw': self.profile.pk,
            'category': 'documents',
            'severity': 'high',
            'status': 'open',
            'reported_date': timezone.localdate().isoformat(),
            'description': 'Passport withheld',
        })
        self.assertEqual(create.status_code, 200)
        concern = Concern.objects.get(title='Passport withheld')
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.ofw_user, title='Concern recorded'
            ).exists()
        )

        update = self.client.post(reverse('ofw:concern_save_ajax'), {
            'id': concern.pk,
            'ofw': self.profile.pk,
            'category': 'documents',
            'severity': 'high',
            'status': 'resolved',
            'reported_date': concern.reported_date.isoformat(),
            'description': 'Passport withheld',
        })
        self.assertEqual(update.status_code, 200)
        notification = Notification.objects.filter(
            recipient=self.ofw_user, title='Concern status updated'
        ).first()
        self.assertIsNotNone(notification)
        self.assertEqual(notification.level, Notification.Level.SUCCESS)
        self.assertIn('Resolved', notification.message)

    def test_management_assessment_notifies_ofw(self):
        self.client.force_login(self.staff)
        response = self.client.post(reverse('ofw:assessment_save_ajax'), {
            'ofw': self.profile.pk,
            'status': 'needs_support',
            'risk_level': 'medium',
            'assessment_date': timezone.localdate().isoformat(),
            'assessor': 'Case officer',
        })
        self.assertEqual(response.status_code, 200)
        notification = Notification.objects.filter(recipient=self.ofw_user).first()
        self.assertIsNotNone(notification)
        self.assertEqual(notification.title, 'New welfare assessment')
        self.assertEqual(notification.level, Notification.Level.WARNING)

    def test_notifications_page_only_lists_own_notifications(self):
        Notification.objects.create(
            recipient=self.staff, title='Staff alert', message='For staff only',
        )
        Notification.objects.create(
            recipient=self.ofw_user, title='OFW alert', message='For OFW only',
        )
        self.client.force_login(self.staff)
        response = self.client.get(reverse('ofw:notifications'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Staff alert')
        self.assertNotContains(response, 'OFW alert')
        self.assertContains(response, 'title="View notification"')
        self.assertEqual(response.context['unread_count'], 1)

    def test_notification_open_marks_read_and_redirects(self):
        notification = Notification.objects.create(
            recipient=self.staff, title='Open me', url='/home/',
        )
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('ofw:notification_open', args=[notification.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/home/')
        notification.refresh_from_db()
        self.assertTrue(notification.is_read)

    def test_notification_open_rejects_other_users(self):
        notification = Notification.objects.create(
            recipient=self.ofw_user, title='Private', url='/home/',
        )
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('ofw:notification_open', args=[notification.pk])
        )
        self.assertEqual(response.status_code, 404)

    def test_mark_all_notifications_read(self):
        Notification.objects.create(recipient=self.staff, title='One')
        Notification.objects.create(recipient=self.staff, title='Two')
        self.client.force_login(self.staff)
        response = self.client.post(reverse('ofw:notifications_mark_all_read'))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            Notification.objects.filter(recipient=self.staff, is_read=False).exists()
        )

    def test_bell_shows_unread_count(self):
        Notification.objects.create(recipient=self.staff, title='Unread alert')
        self.client.force_login(self.staff)
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'dh-notif-badge')
        self.assertContains(response, 'Unread alert')

    def test_management_opening_concern_marks_read_without_notifying(self):
        concern = Concern.objects.create(
            ofw=self.profile,
            user=self.ofw_user,
            title='Withheld wages',
            category='salary',
            severity='high',
            status='open',
            reported_date=timezone.localdate(),
        )
        self.client.force_login(self.staff)
        url = reverse('ofw:concern_detail', args=[concern.pk])

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        concern.refresh_from_db()
        self.assertIsNotNone(concern.read_by_management_at)

        # Routine read receipts are intentionally silent to keep the bell
        # focused on concerns that need action.
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.ofw_user,
                title='Your concern has been read',
            ).exists()
        )

        self.client.get(url)
        concern.refresh_from_db()
        self.assertIsNotNone(concern.read_by_management_at)

    def test_ofw_opening_own_concern_does_not_mark_it_read(self):
        concern = Concern.objects.create(
            ofw=self.profile,
            user=self.ofw_user,
            title='My own concern',
            category='other',
            severity='low',
            status='open',
            reported_date=timezone.localdate(),
        )
        self.client.force_login(self.ofw_user)
        response = self.client.get(reverse('ofw:concern_detail', args=[concern.pk]))
        self.assertEqual(response.status_code, 200)
        concern.refresh_from_db()
        self.assertIsNone(concern.read_by_management_at)
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.ofw_user, title='Your concern has been read'
            ).exists()
        )

    def test_management_opening_concern_editor_marks_read_silently(self):
        concern = Concern.objects.create(
            ofw=self.profile,
            user=self.ofw_user,
            title='Editor test concern',
            category='other',
            severity='medium',
            status='open',
            reported_date=timezone.localdate(),
        )
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('ofw:concern_get_ajax', args=[concern.pk])
        )
        self.assertEqual(response.status_code, 200)
        concern.refresh_from_db()
        self.assertIsNotNone(concern.read_by_management_at)
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.ofw_user, title='Your concern has been read'
            ).exists()
        )

class SafeLocationNearbyTests(TestCase):
    """Safe places are location-aware for OFWs and fall back to PH data."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='safespot', password='Passw0rd!23'
        )
        mark_as_ofw(self.user)
        self.profile = OFWProfile.objects.create(
            user=self.user, first_name='Mila', last_name='Reyes',
            country='Saudi Arabia', city_abroad='Riyadh',
        )
        self.ph_location = SafeLocation.objects.create(
            name='Philippine General Hospital',
            location_type=SafeLocation.LocationType.HOSPITAL,
            country='Philippines', city='Manila',
            address='Taft Avenue', phone='',
            latitude='14.578600', longitude='120.985700',
        )
        self.client.force_login(self.user)

    def test_ofw_sees_near_me_page_with_all_active_locations(self):
        response = self.client.get(reverse('ofw:safe_locations'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Safe Place Guide')
        self.assertContains(response, 'id="useMyLocationBtn"')
        self.assertContains(response, 'class="col-sm-6 col-lg-4 loc-card"')
        self.assertContains(response, 'Philippine General Hospital')
        self.assertNotContains(response, 'Add Safe Location')

    def test_near_me_page_hides_inactive_locations(self):
        SafeLocation.objects.create(
            name='Closed Police Post',
            location_type=SafeLocation.LocationType.POLICE_STATION,
            country='Philippines', is_active=False,
        )
        response = self.client.get(reverse('ofw:safe_locations'))
        self.assertNotContains(response, 'Closed Police Post')

    def test_emergency_sos_falls_back_to_philippines(self):
        response = self.client.get(reverse('ofw:portal_emergency_sos'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Philippine General Hospital')
        self.assertContains(response, 'id="nearbyLocateBtn"')
        self.assertContains(response, 'id="nearbyMap"')

    def test_emergency_sos_collapsibles_use_custom_toggles(self):
        response = self.client.get(reverse('ofw:portal_emergency_sos'))
        self.assertContains(response, 'id="nearbyToggle"')
        self.assertContains(response, 'data-sos-collapse="#nearbyBody"')
        self.assertContains(response, 'data-sos-collapse="#sosDetails"')
        self.assertContains(response, 'class="sos-sticky d-lg-none"')
        # Bootstrap is loaded twice on the page, so the data-api would toggle
        # these panels twice and a second tap would reopen them.
        self.assertNotContains(response, 'data-bs-target="#nearbyBody"')
        self.assertNotContains(response, 'data-bs-target="#sosDetails"')

    def test_emergency_sos_prefers_profile_country(self):
        SafeLocation.objects.create(
            name='Riyadh Central Police Station',
            location_type=SafeLocation.LocationType.POLICE_STATION,
            country='Saudi Arabia', city='Riyadh',
            latitude='24.713600', longitude='46.675300',
        )
        response = self.client.get(reverse('ofw:portal_emergency_sos'))
        self.assertContains(response, 'Riyadh Central Police Station')
        self.assertNotContains(response, 'Philippine General Hospital')


class SeedSafeLocationsCommandTests(TestCase):
    def test_command_seeds_philippine_locations_idempotently(self):
        from django.core.management import call_command

        call_command('seed_safe_locations', verbosity=0)
        first_count = SafeLocation.objects.filter(
            country='Philippines', is_active=True
        ).count()
        self.assertGreaterEqual(first_count, 30)
        self.assertTrue(
            SafeLocation.objects.filter(
                name='Philippine General Hospital',
                latitude__isnull=False,
                longitude__isnull=False,
            ).exists()
        )

        call_command('seed_safe_locations', verbosity=0)
        second_count = SafeLocation.objects.filter(
            country='Philippines', is_active=True
        ).count()
        self.assertEqual(first_count, second_count)

    def test_masulog_has_a_safe_place_inside_the_barangay(self):
        """Standing in Masulog must find a place in Masulog, not a far city."""
        from django.core.management import call_command

        from apps.ofw.views import nearest_safe_places

        call_command('seed_safe_locations', verbosity=0)
        rows = nearest_safe_places(10.3593, 123.1703, limit=1)
        self.assertEqual(rows[0]['name'], 'Masulog Barangay Health Center')
        self.assertLess(rows[0]['distance_km'], 1)

    def test_kabankalan_has_local_emergency_services(self):
        """Standing in Kabankalan must list Kabankalan places first."""
        from django.core.management import call_command

        from apps.ofw.views import nearest_safe_places

        call_command('seed_safe_locations', verbosity=0)
        rows = nearest_safe_places(9.9950, 122.8130, limit=6)
        self.assertTrue(rows)
        self.assertEqual(rows[0]['city'], 'Kabankalan')
        self.assertLess(rows[0]['distance_km'], 1)
        self.assertTrue(
            all(row['city'] == 'Kabankalan' for row in rows),
            [row['name'] for row in rows],
        )

        police = nearest_safe_places(
            9.9950,
            122.8130,
            limit=1,
            locations=SafeLocation.objects.filter(
                is_active=True,
                location_type=SafeLocation.LocationType.POLICE_STATION,
            ),
        )
        self.assertEqual(police[0]['name'], 'Kabankalan City Police Station')

    def test_command_seeds_every_ofw_deployment_country(self):
        from django.core.management import call_command

        call_command('seed_safe_locations', verbosity=0)
        for country in (
            'Hong Kong', 'Saudi Arabia', 'Kuwait', 'Qatar',
            'United Arab Emirates', 'Switzerland',
        ):
            self.assertTrue(
                SafeLocation.objects.filter(country=country, is_active=True).exists(),
                f'No safe place seeded for {country}',
            )

    def test_nearest_safe_place_in_hong_kong_is_local(self):
        from django.core.management import call_command

        from apps.ofw.views import nearest_safe_places

        call_command('seed_safe_locations', verbosity=0)
        rows = nearest_safe_places(22.2819, 114.1582, limit=1)
        self.assertEqual(rows[0]['country'], 'Hong Kong')
        self.assertLess(rows[0]['distance_km'], 3)


class EmergencyGuideViewTests(TestCase):
    """The admin call guide must show where the OFW is and what is nearby."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='guideadmin', password='Passw0rd!23', is_staff=True
        )
        self.ofw = User.objects.create_user(
            username='guideofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.ofw)
        self.profile = OFWProfile.objects.create(
            user=self.ofw, first_name='Liza', last_name='Mendoza',
            country='Hong Kong', city_abroad='Central',
            contact_number='+852 9123 4567',
        )
        LocationTracker.objects.create(
            ofw=self.profile, latitude='22.281900', longitude='114.158200',
            is_emergency=True,
        )
        SafeLocation.objects.create(
            name='Central Police Station',
            location_type=SafeLocation.LocationType.POLICE_STATION,
            country='Hong Kong', city='Hong Kong', phone='999',
            latitude='22.279700', longitude='114.159800',
        )
        self.client.force_login(self.staff)

    def test_guide_shows_nearest_place_and_call_buttons(self):
        response = self.client.get(
            reverse('ofw:emergency_guide', args=[self.profile.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Central Police Station')
        self.assertContains(response, 'Call OFW')
        self.assertContains(response, 'tel:+852 9123 4567')
        self.assertContains(response, 'Nearest safe places')

    def test_guide_handles_ofw_without_any_ping(self):
        self.profile.location_pings.all().delete()
        response = self.client.get(
            reverse('ofw:emergency_guide', args=[self.profile.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No location ping yet')

    def test_request_location_notifies_the_ofw(self):
        response = self.client.post(
            reverse('ofw:request_ofw_location', args=[self.profile.pk]),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.ofw,
                title='Your agency is checking on you',
            ).exists()
        )

class OpenStreetMapFallbackTests(SimpleTestCase):
    """Live OpenStreetMap results use the same shape as seeded places."""

    def setUp(self):
        cache.clear()

    def test_rows_are_normalised_filtered_and_sorted_by_distance(self):
        from apps.ofw import osm_places

        sample = {
            'elements': [
                {
                    'type': 'node', 'id': 1, 'lat': 14.6000, 'lon': 120.9000,
                    'tags': {'amenity': 'hospital', 'name': 'Far Hospital'},
                },
                {
                    'type': 'node', 'id': 2, 'lat': 14.5801, 'lon': 120.9801,
                    'tags': {
                        'amenity': 'police', 'name': 'Near Police', 'phone': '911',
                    },
                },
                {
                    'type': 'way', 'id': 3,
                    'center': {'lat': 14.5802, 'lon': 120.9802},
                    'tags': {'amenity': 'fire_station', 'name': 'Near Fire'},
                },
                {
                    'type': 'node', 'id': 4, 'lat': 14.5800, 'lon': 120.9800,
                    'tags': {'amenity': 'cafe', 'name': 'Not a safe place'},
                },
            ],
        }

        with mock.patch(
            'apps.ofw.osm_places._fetch_nominatim', return_value=[],
        ), mock.patch(
            'apps.ofw.osm_places._fetch_overpass', return_value=sample,
        ):
            rows = osm_places.nearby_safe_places(14.5800, 120.9800, limit=5)

        self.assertEqual(
            [row['name'] for row in rows],
            ['Near Police', 'Near Fire', 'Far Hospital'],
        )
        self.assertEqual(rows[0]['type_key'], 'police_station')
        self.assertEqual(rows[0]['source'], 'openstreetmap')
        self.assertIn('distance_text', rows[0])
        self.assertIn('maps_url', rows[0])
        # The portal map expects the same lat/lng aliases as seeded markers.
        self.assertEqual(rows[0]['lat'], rows[0]['latitude'])
        self.assertEqual(rows[0]['lng'], rows[0]['longitude'])

    def test_nominatim_is_used_when_overpass_returns_nothing(self):
        from apps.ofw import osm_places

        nominatim_row = {
            'id': 'osm-nominatim-1',
            'name': 'Naga City Police Station',
            'type': 'Police Station',
            'type_key': 'police_station',
            'city': 'Naga City',
            'country': 'Philippines',
            'address': 'Poblacion',
            'phone': '',
            'emergency_phone': '',
            'latitude': 13.6288,
            'longitude': 123.2396,
            'source': 'openstreetmap',
        }
        with mock.patch(
            'apps.ofw.osm_places._fetch_overpass', return_value=None,
        ), mock.patch(
            'apps.ofw.osm_places._fetch_nominatim',
            return_value=[nominatim_row],
        ) as nominatim_mock:
            rows = osm_places.nearby_safe_places(13.6218, 123.1948)

        self.assertEqual(rows[0]['name'], 'Naga City Police Station')
        self.assertEqual(rows[0]['source'], 'openstreetmap')
        nominatim_mock.assert_called_once()

    def test_network_failure_returns_empty_list(self):
        from apps.ofw import osm_places

        with mock.patch(
            'apps.ofw.osm_places._fetch_overpass', return_value=None,
        ), mock.patch(
            'apps.ofw.osm_places._fetch_nominatim', return_value=[],
        ):
            rows = osm_places.nearby_safe_places(9.99, 122.81)

        self.assertEqual(rows, [])


class LocationContextApiTests(TestCase):
    """The live guide asks the server where the OFW is and what is nearby."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='guideuser', password='Passw0rd!23'
        )
        mark_as_ofw(self.user)
        OFWProfile.objects.create(
            user=self.user, first_name='Nena', last_name='Cruz',
            country='Philippines', city_abroad='Manila',
        )
        self.staff = User.objects.create_user(
            username='guidestaff', password='Passw0rd!23', is_staff=True
        )
        self.near = SafeLocation.objects.create(
            name='Near Police Station',
            location_type=SafeLocation.LocationType.POLICE_STATION,
            country='Philippines', city='Manila', phone='911',
            latitude='14.582600', longitude='120.982200',
        )
        self.far = SafeLocation.objects.create(
            name='Far Hospital',
            location_type=SafeLocation.LocationType.HOSPITAL,
            country='Philippines', city='Cebu City',
            latitude='10.309600', longitude='123.893000',
        )
        self.client.force_login(self.user)

    def test_context_sorts_safe_places_by_distance(self):
        with mock.patch(
            'apps.ofw.geo.reverse_geocode',
            return_value={'label': 'Ermita, Manila, Philippines'},
        ):
            response = self.client.get(
                reverse('ofw:location_context'),
                {'lat': '14.5800', 'lng': '120.9800'},
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['you_are_here'], 'Ermita, Manila, Philippines')
        self.assertEqual(data['nearest'][0]['name'], 'Near Police Station')
        self.assertEqual(data['nearest'][1]['name'], 'Far Hospital')
        first = data['nearest'][0]
        self.assertIn('distance_text', first)
        self.assertIn('direction', first)
        self.assertIn('maps_url', first)
        self.assertLess(first['distance_km'], 1)

    def test_context_rejects_invalid_coordinates(self):
        response = self.client.get(
            reverse('ofw:location_context'), {'lat': 'abc', 'lng': '1'}
        )
        self.assertEqual(response.status_code, 400)

    def test_context_requires_login(self):
        self.client.logout()
        response = self.client.get(
            reverse('ofw:location_context'), {'lat': '14.58', 'lng': '120.98'}
        )
        self.assertEqual(response.status_code, 302)

    def test_context_returns_live_places_when_nothing_registered_is_near(self):
        live_row = {
            'id': 'osm-node-1',
            'name': 'Live Kabankalan Police',
            'type': 'Police Station',
            'type_key': 'police_station',
            'city': 'Kabankalan',
            'country': 'Philippines',
            'address': 'Poblacion',
            'phone': '911',
            'latitude': 9.99,
            'longitude': 122.81,
            'distance_km': 0.2,
            'distance_text': '200 m',
            'walking_minutes': 3,
            'bearing': 0,
            'direction': 'north',
            'maps_url': 'https://www.google.com/maps/',
            'source': 'openstreetmap',
        }
        with mock.patch(
            'apps.ofw.geo.reverse_geocode',
            return_value={
                'label': 'Kabankalan, Philippines',
                'city': 'Kabankalan',
                'country': 'Philippines',
            },
        ), mock.patch(
            'apps.ofw.osm_places.nearby_safe_places',
            return_value=[live_row],
        ) as live_mock:
            response = self.client.get(
                reverse('ofw:location_context'),
                {'lat': '9.9900', 'lng': '122.8100', 'live': '1'},
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['live_source'], 'OpenStreetMap')
        self.assertEqual(data['live_places'][0]['name'], 'Live Kabankalan Police')
        live_mock.assert_called_once()

    def test_context_skips_live_lookup_when_registered_place_is_near(self):
        with mock.patch(
            'apps.ofw.geo.reverse_geocode',
            return_value={'label': 'Ermita, Manila, Philippines'},
        ), mock.patch(
            'apps.ofw.osm_places.nearby_safe_places',
        ) as live_mock:
            response = self.client.get(
                reverse('ofw:location_context'),
                {'lat': '14.5800', 'lng': '120.9800', 'live': '1'},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['live_places'], [])
        live_mock.assert_not_called()

    def test_context_skips_live_lookup_without_opt_in(self):
        with mock.patch(
            'apps.ofw.geo.reverse_geocode',
            return_value={'label': 'Kabankalan, Philippines'},
        ), mock.patch(
            'apps.ofw.osm_places.nearby_safe_places',
        ) as live_mock:
            response = self.client.get(
                reverse('ofw:location_context'),
                {'lat': '9.9900', 'lng': '122.8100'},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['live_places'], [])
        live_mock.assert_not_called()

    def test_emergency_ping_notification_mentions_nearest_place(self):
        response = self.client.post(reverse('ofw:location_tracker_ping'), {
            'latitude': '14.5800',
            'longitude': '120.9800',
            'accuracy': '12',
            'is_emergency': '1',
        })
        self.assertEqual(response.status_code, 200)
        ping = LocationTracker.objects.get(ofw__user=self.user)
        self.assertEqual(ping.accuracy_meters, 12)
        notification = Notification.objects.filter(recipient=self.staff).first()
        self.assertIsNotNone(notification)
        self.assertIn('Near Police Station', notification.message)
        self.assertIn('Nearest safe place', notification.message)

    def test_location_ping_rejects_out_of_range_coordinates(self):
        response = self.client.post(reverse('ofw:location_tracker_ping'), {
            'latitude': '91', 'longitude': '120', 'is_emergency': '1',
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(LocationTracker.objects.filter(ofw__user=self.user).exists())

    def test_location_ping_rejects_non_finite_coordinates(self):
        response = self.client.post(reverse('ofw:location_tracker_ping'), {
            'latitude': 'NaN', 'longitude': '120', 'is_emergency': '1',
        })
        self.assertEqual(response.status_code, 400)

    def test_non_emergency_ping_requires_location_sharing(self):
        response = self.client.post(reverse('ofw:location_tracker_ping'), {
            'latitude': '14.5800', 'longitude': '120.9800',
            'accuracy': '12', 'is_emergency': '0',
        })
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            LocationTracker.objects.filter(ofw__user=self.user).exists()
        )

    def test_non_emergency_ping_allowed_when_sharing_enabled(self):
        OFWLocationSharing.objects.create(
            ofw=OFWProfile.objects.get(user=self.user), is_enabled=True,
        )
        response = self.client.post(reverse('ofw:location_tracker_ping'), {
            'latitude': '14.5800', 'longitude': '120.9800',
            'accuracy': '10', 'is_emergency': '0',
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            LocationTracker.objects.filter(ofw__user=self.user).exists()
        )


class LocationTrackerPageTests(TestCase):
    """The Live OFW Map page must render (no loop-scoped {% url %} errors)."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='mapstaff', password='Passw0rd!23', is_staff=True
        )
        self.ofw_user = User.objects.create_user(
            username='mapofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.ofw_user)
        self.profile = OFWProfile.objects.create(
            user=self.ofw_user, first_name='Map', last_name='OFW',
            country='United Arab Emirates', city_abroad='Dubai',
        )
        LocationTracker.objects.create(
            ofw=self.profile, latitude='25.204800', longitude='55.270800',
        )
        self.client.force_login(self.staff)

    def test_page_renders_with_reversible_history_url(self):
        response = self.client.get(reverse('ofw:location_tracker'))
        self.assertEqual(response.status_code, 200)
        # The JS builds this URL at runtime, so the placeholder id must reverse.
        self.assertContains(response, '/location-tracker/history/0/')
        # The map should always render so live polling can fill it in.
        self.assertContains(response, 'id="locationTrackerMap"')
        self.assertContains(response, 'Live OFW Map')
        # Self-hosted Leaflet avoids the production CSP blocking unpkg.com.
        self.assertContains(response, 'libs/leaflet/leaflet.js')
        self.assertNotContains(response, 'unpkg.com')

    def test_map_renders_even_before_any_ping(self):
        LocationTracker.objects.filter(ofw=self.profile).delete()
        response = self.client.get(reverse('ofw:location_tracker'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="locationTrackerMap"')
        self.assertContains(response, 'Waiting for OFW locations')

    def test_map_shows_safe_places_and_near_me_button(self):
        SafeLocation.objects.create(
            name='Test Safe Hospital',
            location_type=SafeLocation.LocationType.HOSPITAL,
            country='Philippines',
            city='Manila',
            latitude='14.599500',
            longitude='120.984200',
        )
        response = self.client.get(reverse('ofw:location_tracker'))
        self.assertEqual(response.status_code, 200)
        # Place markers are shipped to the page as JSON for Leaflet.
        self.assertContains(response, 'id="admin-map-places"')
        self.assertContains(response, 'Test Safe Hospital')
        self.assertContains(response, 'id="adminMapNearMe"')
        # The mouse wheel pans the map; a hint explains the controls.
        self.assertContains(response, 'Scroll = move')
        # A back button is available at the top of the page.
        self.assertContains(response, 'fa-arrow-left')

    def test_live_endpoint_returns_json_401_when_anonymous(self):
        self.client.logout()
        response = self.client.get(reverse('ofw:location_tracker_live'))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error'], 'Login required.')

    def test_history_endpoint_returns_pings(self):
        response = self.client.get(
            reverse('ofw:ofw_location_history', args=[self.profile.pk])
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['ofw_id'], self.profile.pk)
        self.assertEqual(len(data['pings']), 1)

    def test_history_endpoint_requires_management(self):
        self.client.force_login(self.ofw_user)
        response = self.client.get(
            reverse('ofw:ofw_location_history', args=[self.profile.pk])
        )
        self.assertEqual(response.status_code, 403)

    def test_live_endpoint_reports_sharing_and_waiting_counts(self):
        # A second OFW who enabled sharing but has not sent a ping yet.
        waiting_user = User.objects.create_user(
            username='mapwait', password='Passw0rd!23'
        )
        mark_as_ofw(waiting_user)
        waiting_profile = OFWProfile.objects.create(
            user=waiting_user, first_name='Wait', last_name='OFW',
            country='Qatar',
        )
        OFWLocationSharing.objects.create(ofw=waiting_profile, is_enabled=True)

        response = self.client.get(reverse('ofw:location_tracker_live'))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertGreaterEqual(data['sharing_count'], 1)
        self.assertGreaterEqual(data['waiting_count'], 1)
        self.assertEqual(len(data['ofws']), 1)
        self.assertEqual(data['ofws'][0]['ofw_id'], self.profile.pk)
        self.assertIn('freshness_label', data['ofws'][0])

    def test_live_endpoint_reports_paused_when_last_ping_is_old(self):
        OFWLocationSharing.objects.create(ofw=self.profile, is_enabled=True)
        LocationTracker.objects.filter(ofw=self.profile).update(
            recorded_at=timezone.now() - timedelta(hours=2)
        )

        data = self.client.get(reverse('ofw:location_tracker_live')).json()

        self.assertEqual(data['live_count'], 0)
        self.assertEqual(data['sharing_count'], 1)
        self.assertEqual(data['paused_count'], 1)

    def test_live_endpoint_uses_the_configured_live_window(self):
        OFWLocationSharing.objects.create(ofw=self.profile, is_enabled=True)
        LocationTracker.objects.filter(ofw=self.profile).update(
            recorded_at=timezone.now() - timedelta(minutes=5)
        )

        data = self.client.get(reverse('ofw:location_tracker_live')).json()

        # Five minutes is past the 180s window, so the marker counts as paused
        # instead of pretending a closed tab is still live.
        self.assertEqual(data['live_count'], 0)
        self.assertEqual(data['paused_count'], 1)


class LiveLocationTrackerTemplateTests(TestCase):
    """The OFW tracker follows the account across every portal page."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='liveofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.user)
        self.profile = OFWProfile.objects.create(
            user=self.user, first_name='Live', last_name='OFW',
            country='Qatar',
        )
        self.client.force_login(self.user)

    def _enable_sharing(self):
        OFWLocationSharing.objects.create(ofw=self.profile, is_enabled=True)

    def test_tracker_loads_on_every_portal_page_when_sharing_is_on(self):
        self._enable_sharing()
        for name in [
            'ofw:portal',
            'ofw:portal_concerns',
            'ofw:portal_checkins',
            'ofw:portal_profile',
        ]:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'kabayani.location.queue.v1')
                # PING_URL is escaped for JS, so check the variable instead of
                # the raw path (escapejs turns "-" into \u002D).
                self.assertContains(response, 'var PING_URL')

    def test_tracker_is_absent_when_sharing_is_off(self):
        response = self.client.get(reverse('ofw:portal'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'kabayani.location.queue.v1')

    def test_tracker_is_absent_on_management_pages(self):
        self._enable_sharing()
        staff = User.objects.create_user(
            username='livestaff', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(staff)
        response = self.client.get(reverse('ofw:location_tracker'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'kabayani.location.queue.v1')


class LocationRetentionCommandTests(TestCase):
    def test_command_previews_then_deletes_only_when_requested(self):
        from datetime import timedelta
        from io import StringIO

        from django.core.management import call_command

        user = User.objects.create_user(username='retention_ofw')
        profile = OFWProfile.objects.create(
            user=user, first_name='Ret', last_name='Test', country='Qatar'
        )
        ping = LocationTracker.objects.create(
            ofw=profile, latitude='25.0', longitude='51.0'
        )
        LocationTracker.objects.filter(pk=ping.pk).update(
            recorded_at=timezone.now() - timedelta(days=100)
        )

        output = StringIO()
        call_command('prune_location_history', stdout=output)
        self.assertTrue(LocationTracker.objects.filter(pk=ping.pk).exists())
        self.assertIn('Preview only', output.getvalue())

        call_command('prune_location_history', execute=True, stdout=StringIO())
        self.assertFalse(LocationTracker.objects.filter(pk=ping.pk).exists())

class LinkOFWAgenciesCommandTests(TestCase):
    """Existing OFWs can be linked to an agency after registration."""

    def setUp(self):
        from apps.users.models import Agency

        self.agency = Agency.objects.create(
            name='Overseas Workers Welfare Administration', slug='owwa',
        )
        self.other_agency = Agency.objects.create(
            name='Other Partner Agency', slug='other',
        )
        self.user = User.objects.create_user(
            username='legacy_owwa_ofw', password='Passw0rd!23',
        )
        self.profile = OFWProfile.objects.create(
            user=self.user,
            first_name='Liza',
            last_name='Reyes',
            country='Qatar',
            agency='OWWA',
        )

    def _run(self, **options):
        from io import StringIO

        call_command('link_ofw_agencies', stdout=StringIO(), **options)

    def test_links_profile_using_saved_agency_slug(self):
        self._run()

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.agency_org, self.agency)
        self.assertEqual(
            self.profile.agency,
            'Overseas Workers Welfare Administration',
        )

    def test_links_profile_using_saved_agency_full_name(self):
        self.profile.agency = 'Overseas Workers Welfare Administration'
        self.profile.save(update_fields=['agency'])

        self._run()

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.agency_org, self.agency)

    def test_dry_run_does_not_change_anything(self):
        self._run(dry_run=True)

        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.agency_org)
        self.assertEqual(self.profile.agency, 'OWWA')

    def test_assigns_one_ofw_even_when_saved_text_does_not_match(self):
        self.profile.agency = 'Unknown office'
        self.profile.save(update_fields=['agency'])

        self._run(username='legacy_owwa_ofw', agency='other')

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.agency_org, self.other_agency)
        self.assertEqual(self.profile.agency, 'Other Partner Agency')

    def test_unknown_username_raises_command_error(self):
        with self.assertRaises(CommandError):
            self._run(username='does_not_exist', agency='owwa')

    def test_username_only_reports_link_status(self):
        from io import StringIO

        output = StringIO()
        call_command(
            'link_ofw_agencies',
            username='legacy_owwa_ofw',
            stdout=output,
        )
        self.assertIn('NOT LINKED', output.getvalue())

    def test_linked_ofw_appears_in_agency_profile_list(self):
        from apps.users.models import AgencyStaff

        staff = User.objects.create_user(
            username='owwa_list_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=staff, agency=self.agency)

        self._run()
        self.client.force_login(staff)
        response = self.client.get(reverse('ofw:profile_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Liza Reyes')


class ResetOFWAccountsCommandTests(TestCase):
    """The reset command clears OFWs without touching staff or agencies."""

    def setUp(self):
        from apps.users.models import Agency

        self.agency = Agency.objects.create(
            name='Overseas Workers Welfare Administration', slug='owwa',
        )
        self.staff = User.objects.create_user(
            username='keep_me_staff',
            password='Passw0rd!23',
            is_staff=True,
        )
        self.ofw = User.objects.create_user(
            username='delete_me_ofw', password='Passw0rd!23',
        )
        mark_as_ofw(self.ofw)
        self.profile = OFWProfile.objects.create(
            user=self.ofw,
            first_name='Delete',
            last_name='Me',
            country='Qatar',
            agency_org=self.agency,
        )
        CheckIn.objects.create(
            ofw=self.profile,
            user=self.ofw,
            checkin_date=timezone.now(),
            condition=CheckIn.Condition.SAFE,
        )
        Concern.objects.create(
            ofw=self.profile,
            user=self.ofw,
            title='Delete this concern',
            reported_date=timezone.localdate(),
        )
        LocationTracker.objects.create(
            ofw=self.profile,
            latitude='25.0',
            longitude='51.0',
        )

    def _run(self, **options):
        from io import StringIO

        output = StringIO()
        call_command('reset_ofw_accounts', stdout=output, **options)
        return output.getvalue()

    def test_preview_lists_data_without_deleting(self):
        output = self._run()

        self.assertIn('Preview only', output)
        self.assertIn('OFW profiles: 1', output)
        self.assertIn('Check-ins: 1', output)
        self.assertTrue(User.objects.filter(pk=self.ofw.pk).exists())
        self.assertTrue(OFWProfile.objects.filter(pk=self.profile.pk).exists())

    def test_execute_deletes_ofw_accounts_and_related_data(self):
        output = self._run(execute=True)

        self.assertIn('Deleted 1 OFW account(s)', output)
        self.assertFalse(User.objects.filter(pk=self.ofw.pk).exists())
        self.assertFalse(OFWProfile.objects.filter(pk=self.profile.pk).exists())
        self.assertFalse(CheckIn.objects.exists())
        self.assertFalse(Concern.objects.exists())
        self.assertFalse(LocationTracker.objects.exists())
        self.assertTrue(User.objects.filter(pk=self.staff.pk).exists())
        self.assertTrue(self.agency.__class__.objects.filter(
            pk=self.agency.pk
        ).exists())

    def test_keep_users_removes_profiles_but_keeps_login(self):
        output = self._run(execute=True, keep_users=True)

        self.assertIn('Login accounts were kept', output)
        self.assertTrue(User.objects.filter(pk=self.ofw.pk).exists())
        self.assertFalse(OFWProfile.objects.filter(pk=self.profile.pk).exists())
        self.assertFalse(CheckIn.objects.exists())


class AgencyMatchingTests(SimpleTestCase):
    """Legacy free-text agency names can be matched back to an agency."""

    def setUp(self):
        from apps.users.models import Agency

        self.owwa = Agency(
            name='Overseas Workers Welfare Administration', slug='owwa',
        )
        self.fvj = Agency(
            name='FVJ Overseas Placement, Inc', slug='fvj',
        )

    def test_matches_full_name_slug_and_acronym(self):
        from apps.ofw.agency_matching import match_agency

        agencies = [self.owwa, self.fvj]
        for value in [
            'Overseas Workers Welfare Administration',
            'OWWA',
            'owwa',
            'OWWA Region 6',
        ]:
            with self.subTest(value=value):
                self.assertEqual(match_agency(value, agencies), self.owwa)

    def test_matches_other_agency_aliases(self):
        from apps.ofw.agency_matching import match_agency

        agencies = [self.owwa, self.fvj]
        self.assertEqual(match_agency('FVJ', agencies), self.fvj)
        self.assertEqual(
            match_agency('FVJ Overseas Placement, Inc', agencies), self.fvj,
        )

    def test_unknown_text_does_not_match(self):
        from apps.ofw.agency_matching import match_agency

        self.assertIsNone(
            match_agency('Bright Future Recruitment', [self.owwa, self.fvj])
        )
        self.assertIsNone(match_agency('', [self.owwa, self.fvj]))

    def test_short_acronyms_are_not_used_as_tokens(self):
        from apps.ofw.agency_matching import match_agency

        self.assertIsNone(match_agency('send my CV to owwa office', [self.fvj]))


class LinkProfilesToAgenciesTests(TestCase):
    """The shared backfill helper links unassigned profiles safely."""

    def setUp(self):
        from apps.users.models import Agency

        self.owwa = Agency.objects.create(
            name='Overseas Workers Welfare Administration', slug='owwa',
        )
        self.user = User.objects.create_user(username='backfill_ofw')
        self.profile = OFWProfile.objects.create(
            user=self.user,
            first_name='Liza',
            last_name='Reyes',
            country='Qatar',
            agency='OWWA',
        )

    def test_links_profiles_from_saved_text(self):
        from apps.ofw.agency_matching import link_profiles_to_agencies

        matched = link_profiles_to_agencies()

        self.assertEqual(matched, [self.profile])
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.agency_org, self.owwa)
        self.assertEqual(
            self.profile.agency,
            'Overseas Workers Welfare Administration',
        )

    def test_dry_run_reports_without_saving(self):
        from apps.ofw.agency_matching import link_profiles_to_agencies

        matched = link_profiles_to_agencies(dry_run=True)

        self.assertEqual(matched, [self.profile])
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.agency_org)
        self.assertEqual(self.profile.agency, 'OWWA')

    def test_already_linked_profiles_are_untouched(self):
        from apps.users.models import Agency
        from apps.ofw.agency_matching import link_profiles_to_agencies

        other = Agency.objects.create(name='Another Agency', slug='another')
        self.profile.agency_org = other
        self.profile.agency = 'An old label'
        self.profile.save(update_fields=['agency_org', 'agency'])

        self.assertEqual(link_profiles_to_agencies(), [])
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.agency_org, other)
        self.assertEqual(self.profile.agency, 'An old label')

    def test_inactive_agency_is_not_used_for_backfill(self):
        from apps.ofw.agency_matching import link_profiles_to_agencies

        self.owwa.is_active = False
        self.owwa.save(update_fields=['is_active'])

        self.assertEqual(link_profiles_to_agencies(), [])
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.agency_org)


class LinkOFWAgenciesMigrationTests(TestCase):
    """Migration 0031 backfills existing profiles on deploy."""

    def test_data_migration_links_saved_agency_names(self):
        import importlib

        from django.apps import apps as django_apps

        from apps.users.models import Agency

        agency = Agency.objects.create(
            name='Overseas Workers Welfare Administration', slug='owwa',
        )
        user = User.objects.create_user(username='migrated_ofw')
        profile = OFWProfile.objects.create(
            user=user,
            first_name='Mia',
            last_name='Cruz',
            country='Kuwait',
            agency='OWWA',
        )

        migration = importlib.import_module(
            'apps.ofw.migrations.0031_link_ofw_agencies'
        )
        migration.link_profiles(django_apps, None)

        profile.refresh_from_db()
        self.assertEqual(profile.agency_org, agency)
        self.assertEqual(profile.agency, agency.name)


class OFWPortalAgencySelectionTests(TestCase):
    """Unlinked OFWs can choose an agency from their own profile."""

    def setUp(self):
        from apps.users.models import Agency

        self.owwa = Agency.objects.create(
            name='Overseas Workers Welfare Administration', slug='owwa',
        )
        self.user = User.objects.create_user(
            username='selflink_ofw', password='Passw0rd!23',
        )
        self.profile = OFWProfile.objects.create(
            user=self.user,
            first_name='Ana',
            last_name='Reyes',
            country='Dubai',
        )
        self.client.force_login(self.user)

    def test_unlinked_profile_shows_agency_field(self):
        response = self.client.get(reverse('ofw:portal_profile'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Agency / Partner Office')
        self.assertIn('agency_org', response.context['form'].fields)

    def test_home_prompts_unlinked_ofw_to_choose_agency(self):
        response = self.client.get(reverse('ofw:portal'))

        self.assertContains(response, 'You are not linked to an agency yet')
        self.assertContains(response, 'Choose my agency')

    def test_unlinked_ofw_can_select_an_agency(self):
        response = self.client.post(reverse('ofw:portal_profile'), {
            'first_name': 'Ana',
            'last_name': 'Reyes',
            'country': 'Dubai',
            'agency_org': str(self.owwa.pk),
        })

        self.assertEqual(response.status_code, 302)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.agency_org, self.owwa)
        self.assertEqual(self.profile.agency, self.owwa.name)

    def test_selecting_agency_notifies_that_agency_staff(self):
        from apps.users.models import AgencyStaff

        staff = User.objects.create_user(
            username='owwa_selflink_staff',
            password='Passw0rd!23',
            is_staff=True,
        )
        AgencyStaff.objects.create(user=staff, agency=self.owwa)

        self.client.post(reverse('ofw:portal_profile'), {
            'first_name': 'Ana',
            'last_name': 'Reyes',
            'country': 'Dubai',
            'agency_org': str(self.owwa.pk),
        })

        self.assertTrue(
            Notification.objects.filter(
                recipient=staff,
                title__startswith='New OFW linked',
            ).exists()
        )

    def test_linked_profile_hides_field_and_cannot_be_reassigned(self):
        from apps.users.models import Agency

        other = Agency.objects.create(name='Another Agency', slug='another')
        self.profile.agency_org = self.owwa
        self.profile.agency = self.owwa.name
        self.profile.save(update_fields=['agency_org', 'agency'])

        page = self.client.get(reverse('ofw:portal_profile'))
        self.assertNotContains(page, 'Agency / Partner Office')
        self.assertNotIn('agency_org', page.context['form'].fields)

        self.client.post(reverse('ofw:portal_profile'), {
            'first_name': 'Ana',
            'last_name': 'Reyes',
            'country': 'Dubai',
            'agency_org': str(other.pk),
        })

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.agency_org, self.owwa)


class OFWConnectedSafetyPagesTests(TestCase):
    """OFW-side pages connected to the agency safety consoles."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='safety_ofw', password='Passw0rd!23'
        )
        self.profile = OFWProfile.objects.create(
            user=self.user,
            first_name='Mila',
            last_name='Santos',
            country='United Arab Emirates',
            city_abroad='Dubai',
        )
        self.staff = User.objects.create_user(
            username='safety_staff', password='Passw0rd!23', is_staff=True
        )
        self.police = SafeLocation.objects.create(
            name='Dubai Police Station',
            location_type=SafeLocation.LocationType.POLICE_STATION,
            country='United Arab Emirates',
            city='Dubai',
            address='Al Barsha',
            phone='+971 4 999 9999',
            latitude='25.204800',
            longitude='55.270800',
        )
        self.hospital = SafeLocation.objects.create(
            name='Dubai Central Hospital',
            location_type=SafeLocation.LocationType.HOSPITAL,
            country='United Arab Emirates',
            city='Dubai',
            phone='+971 4 888 8888',
            latitude='25.210000',
            longitude='55.280000',
        )
        self.ping = LocationTracker.objects.create(
            ofw=self.profile,
            latitude='25.204800',
            longitude='55.270800',
        )
        self.alert = EmergencyAlert.objects.create(
            ofw=self.profile,
            title='Welfare check needed',
            message='No login for four days.',
            level=EmergencyAlert.Level.WARNING,
        )
        self.report = PoliceReport.objects.create(
            ofw=self.profile,
            title='Missing OFW follow-up',
            description='Agency cannot reach the OFW.',
            police_station='Dubai Police Station',
            police_contact='+971 4 999 9999',
            status=PoliceReport.Status.SUBMITTED,
            reported_by=self.staff,
        )
        self.client.force_login(self.user)

    def test_dashboard_links_to_connected_safety_features(self):
        response = self.client.get(reverse('ofw:portal'))
        self.assertEqual(response.status_code, 200)
        for label in [
            'Emergency Guidance', 'My Live Location', 'Login Warnings',
            'Police Contact',
        ]:
            with self.subTest(label=label):
                self.assertContains(response, label)
        for name in [
            'portal_emergency_guidance', 'portal_location_sharing',
            'portal_login_warnings', 'portal_police_reports',
        ]:
            with self.subTest(name=name):
                self.assertContains(response, reverse(f'ofw:{name}'))

    def test_emergency_guidance_shows_alert_and_nearest_places(self):
        response = self.client.get(reverse('ofw:portal_emergency_guidance'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'ofw/portal/emergency_guidance.html')
        self.assertContains(response, 'Emergency Guidance')
        self.assertContains(response, 'Welfare check needed')
        self.assertContains(response, 'Dubai Police Station')
        self.assertContains(response, 'Dubai Central Hospital')

    def test_live_location_page_has_map_and_nearest_places(self):
        # A safe place outside the deployment country must still reach the map,
        # so an OFW can see safe places near wherever they physically are.
        SafeLocation.objects.create(
            name='Manila Safe Hospital',
            location_type=SafeLocation.LocationType.HOSPITAL,
            country='Philippines',
            city='Manila',
            latitude='14.599500',
            longitude='120.984200',
        )
        response = self.client.get(reverse('ofw:portal_location_sharing'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'ofw/portal/location_sharing.html')
        self.assertContains(response, 'id="myLocationMap"')
        self.assertContains(response, 'id="live-map-places"')
        self.assertContains(response, 'id="liveNearbyPlaces"')
        self.assertContains(response, 'Dubai Police Station')
        self.assertContains(response, 'Manila Safe Hospital')
        self.assertContains(response, 'data-own-lat="25.204800"')
        # Leaflet must be self-hosted so CSP does not block it in production.
        self.assertContains(response, 'libs/leaflet/leaflet.js')
        self.assertNotContains(response, 'unpkg.com')
        # The confirmed send time updates from the tracker event without a reload.
        self.assertContains(response, 'id="lastPingSentAt"')
        self.assertContains(response, 'kabayani:ping-sent')

    def test_live_location_page_updates_nearest_cards_from_gps(self):
        """The main nearest list must be rebuilt from the live GPS position."""
        response = self.client.get(reverse('ofw:portal_location_sharing'))
        self.assertContains(response, 'id="nearbyPlacesGrid"')
        self.assertContains(response, 'id="nearestPlacesNote"')
        self.assertContains(response, 'renderNearestCards')
        self.assertContains(response, 'js/kabayani-location.js')

    def test_nearest_police_station_follows_live_position_not_saved_country(self):
        """A ping outside the saved country must still find the closest station."""
        from apps.ofw.portal_views import _latest_ping, _nearest_police_station

        self.ping.latitude = '14.599500'
        self.ping.longitude = '120.984200'
        self.ping.save(update_fields=['latitude', 'longitude'])
        SafeLocation.objects.create(
            name='Manila Police Station',
            location_type=SafeLocation.LocationType.POLICE_STATION,
            country='Philippines',
            city='Manila',
            latitude='14.600000',
            longitude='120.985000',
        )

        row = _nearest_police_station(
            self.profile, latest_ping=_latest_ping(self.profile)
        )
        self.assertEqual(row['name'], 'Manila Police Station')

    def test_login_warnings_page_shows_inactive_days(self):
        old_login = timezone.now() - timedelta(days=4)
        self.user.last_login = old_login
        self.user.save(update_fields=['last_login'])
        OFWActivity.objects.update_or_create(
            user=self.user,
            defaults={'last_login_at': old_login, 'last_activity_at': None},
        )
        response = self.client.get(reverse('ofw:portal_login_warnings'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'ofw/portal/login_warnings.html')
        self.assertContains(response, 'No login or portal activity for 4 days')
        self.assertContains(response, 'Welfare check needed')

    def test_login_warnings_page_lists_warning_message(self):
        Notification.objects.create(
            recipient=self.user,
            title='Your agency is checking on you',
            message='Please open Emergency SOS and share your location.',
            level=Notification.Level.WARNING,
        )
        response = self.client.get(reverse('ofw:portal_login_warnings'))
        self.assertContains(response, 'Your agency is checking on you')

    def test_police_contact_page_shows_station_hotline_and_report(self):
        response = self.client.get(reverse('ofw:portal_police_reports'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'ofw/portal/police_reports.html')
        self.assertContains(response, 'Police Contact')
        self.assertContains(response, 'Dubai Police Station')
        self.assertContains(response, 'Missing OFW follow-up')
        self.assertContains(response, 'tel:999')

    def test_connected_safety_pages_are_ofw_only(self):
        self.client.force_login(self.staff)
        for name in [
            'portal_emergency_guidance',
            'portal_location_sharing',
            'portal_login_warnings',
            'portal_police_reports',
        ]:
            with self.subTest(name=name):
                response = self.client.get(reverse(f'ofw:{name}'))
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, reverse('dashboard'))

class SosWorkflowTests(TestCase):
    """Alert-first SOS, resolution and country-aware hotlines."""

    def setUp(self):
        self.ofw = User.objects.create_user(
            username='sos_workflow_ofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.ofw)
        self.profile = OFWProfile.objects.create(
            user=self.ofw,
            first_name='Lina',
            last_name='Cruz',
            country='Saudi Arabia',
            city_abroad='Riyadh',
        )
        self.staff = User.objects.create_user(
            username='sos_workflow_staff', password='Passw0rd!23', is_staff=True
        )
        self.other_staff = User.objects.create_user(
            username='sos_workflow_staff2', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(self.ofw)

    def _open_alert(self):
        return EmergencyAlert.objects.create(
            ofw=self.profile,
            title='Emergency SOS from Lina Cruz',
            message='Pressed SOS.',
            level=EmergencyAlert.Level.CRITICAL,
        )

    def test_alert_first_endpoint_creates_alert_without_ping(self):
        response = self.client.post(reverse('ofw:portal_sos_alert'))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['created'])
        alert = EmergencyAlert.objects.get(pk=data['alert_id'])
        self.assertEqual(alert.status, EmergencyAlert.Status.OPEN)
        self.assertFalse(LocationTracker.objects.filter(ofw=self.profile).exists())
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                title__icontains='Emergency SOS',
            ).exists()
        )

    def test_second_sos_press_reuses_active_alert(self):
        first = self.client.post(reverse('ofw:portal_sos_alert')).json()
        second = self.client.post(reverse('ofw:portal_sos_alert')).json()

        self.assertFalse(second['created'])
        self.assertEqual(first['alert_id'], second['alert_id'])
        self.assertEqual(
            EmergencyAlert.objects.filter(ofw=self.profile).count(), 1
        )
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.staff,
                title__icontains='Emergency SOS',
            ).count(),
            1,
        )

    def test_acknowledge_notifies_the_ofw(self):
        alert = self._open_alert()
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('ofw:acknowledge_alert', args=[alert.pk])
        )

        self.assertEqual(response.status_code, 302)
        alert.refresh_from_db()
        self.assertEqual(alert.status, EmergencyAlert.Status.ACKNOWLEDGED)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.ofw,
                title__icontains='acknowledged',
            ).exists()
        )

    def test_resolve_notifies_ofw_and_other_managers(self):
        alert = self._open_alert()
        self.client.force_login(self.staff)

        response = self.client.post(
            reverse('ofw:resolve_alert', args=[alert.pk])
        )

        self.assertEqual(response.status_code, 302)
        alert.refresh_from_db()
        self.assertEqual(alert.status, EmergencyAlert.Status.RESOLVED)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.ofw,
                title__icontains='resolved',
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.other_staff,
                title__icontains='Alert resolved',
            ).exists()
        )

    def test_ofw_cannot_resolve_alerts(self):
        alert = self._open_alert()

        response = self.client.post(
            reverse('ofw:resolve_alert', args=[alert.pk])
        )

        self.assertEqual(response.status_code, 403)
        alert.refresh_from_db()
        self.assertEqual(alert.status, EmergencyAlert.Status.OPEN)

    def test_cancel_sos_notifies_managers_and_redirects(self):
        alert = self._open_alert()

        response = self.client.post(reverse('ofw:portal_cancel_sos'))

        self.assertEqual(response.status_code, 302)
        alert.refresh_from_db()
        self.assertEqual(alert.status, EmergencyAlert.Status.RESOLVED)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                title__icontains='SOS cancelled',
            ).exists()
        )

    def test_sos_page_uses_country_hotlines(self):
        response = self.client.get(reverse('ofw:portal_emergency_sos'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Emergency numbers for Saudi Arabia')
        self.assertContains(response, 'Saudi Arabia police')
        self.assertContains(response, 'Call 911')

    def test_uae_emergency_button_uses_local_number(self):
        self.profile.country = 'United Arab Emirates'
        self.profile.city_abroad = 'Dubai'
        self.profile.save(update_fields=['country', 'city_abroad'])

        response = self.client.get(reverse('ofw:portal_emergency_sos'))

        self.assertContains(response, 'Call 999')
        self.assertNotContains(response, 'Call 911')


class OfwInactivityCommandTests(TestCase):
    """check_ofw_inactivity sends 3-day warnings and 6-day follow-ups."""

    def setUp(self):
        from io import StringIO
        self.stdout = StringIO()

        self.staff = User.objects.create_user(
            username='inact_staff', password='Passw0rd!23', is_staff=True
        )
        self.active_ofw = User.objects.create_user(
            username='inact_active_ofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.active_ofw)
        OFWProfile.objects.create(
            user=self.active_ofw, first_name='Active', last_name='User',
            country='Philippines',
        )
        OFWActivity.objects.update_or_create(
            user=self.active_ofw,
            defaults={
                'last_login_at': timezone.now() - timedelta(days=1),
                'days_inactive': 1,
                'is_account_active': True,
                'warning_sent_at': None,
                'followup_sent_at': None,
            },
        )

        self.inactive3 = User.objects.create_user(
            username='inact_ofw_3d', password='Passw0rd!23'
        )
        mark_as_ofw(self.inactive3)
        self.profile3 = OFWProfile.objects.create(
            user=self.inactive3, first_name='Three', last_name='Days',
            country='Qatar',
        )
        self.activity3 = OFWActivity.objects.update_or_create(
            user=self.inactive3,
            defaults={
                'last_login_at': timezone.now() - timedelta(days=4),
                'days_inactive': 4,
                'is_account_active': False,
                'warning_sent_at': None,
                'followup_sent_at': None,
            },
        )[0]

        self.inactive6 = User.objects.create_user(
            username='inact_ofw_6d', password='Passw0rd!23'
        )
        mark_as_ofw(self.inactive6)
        self.profile6 = OFWProfile.objects.create(
            user=self.inactive6, first_name='Six', last_name='Days',
            country='Qatar',
        )
        self.activity6 = OFWActivity.objects.update_or_create(
            user=self.inactive6,
            defaults={
                'last_login_at': timezone.now() - timedelta(days=7),
                'days_inactive': 7,
                'is_account_active': False,
                'warning_sent_at': None,
                'followup_sent_at': None,
            },
        )[0]

    def _run(self):
        from django.core.management import call_command
        call_command('check_ofw_inactivity', stdout=self.stdout)

    def test_day_three_warning_sent_to_managers(self):
        self._run()
        self.activity3.refresh_from_db()
        self.assertNotEqual(self.activity3.warning_sent_at, None)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                level=Notification.Level.WARNING,
                title__icontains='login warning',
            ).exists()
        )

    def test_day_six_follow_up_sent_to_managers(self):
        self._run()
        self.activity6.refresh_from_db()
        self.assertNotEqual(self.activity6.followup_sent_at, None)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                level=Notification.Level.DANGER,
                title__icontains='Follow-up overdue',
            ).exists()
        )

    def test_active_ofw_not_notified(self):
        self._run()
        self.assertFalse(
            Notification.objects.filter(
                recipient=self.staff,
                recipient__username='inact_active_ofw',
            ).exists()
        )
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.staff,
                title__icontains='warning',
            ).count(), 1
        )

    def test_command_is_idempotent(self):
        self._run()
        first_count = Notification.objects.filter(
            recipient=self.staff, title__icontains='login warning'
        ).count()
        self._run()
        second_count = Notification.objects.filter(
            recipient=self.staff, title__icontains='login warning'
        ).count()
        self.assertEqual(first_count, second_count)

    def test_output_summaries_inactive_count(self):
        self._run()
        out = self.stdout.getvalue()
        self.assertIn('inactive', out.lower())

    def test_inactive_ofw_receives_check_in_reminder(self):
        self._run()
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.inactive3,
                level=Notification.Level.WARNING,
                title__icontains='Check-in reminder',
            ).exists()
        )


class ErrorPageTests(TestCase):
    """Production-ready error pages render with the right status and content."""

    def setUp(self):
        from django.test import RequestFactory
        self.factory = RequestFactory()
        from apps.core.views import handler403, handler404, handler500
        self.handler403 = handler403
        self.handler404 = handler404
        self.handler500 = handler500

    def test_404_returns_not_found_page(self):
        request = self.factory.get('/nonexistent-page-xyz/')
        response = self.handler404(request)
        self.assertEqual(response.status_code, 404)
        self.assertContains(response, '404', status_code=404)
        self.assertContains(response, '/nonexistent-page-xyz/', status_code=404)

    def test_403_returns_forbidden_page(self):
        request = self.factory.get('/ofw/admin-only/')
        response = self.handler403(request)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, '403', status_code=403)
        self.assertContains(response, 'Forbidden', status_code=403)

    def test_500_returns_server_error_page(self):
        request = self.factory.get('/ofw/server-error/')
        response = self.handler500(request)
        self.assertEqual(response.status_code, 500)
        self.assertContains(response, '500', status_code=500)
        self.assertContains(response, 'Server error', status_code=500)


class CaseLifecycleTests(TestCase):
    """Management can transition concern and police-report status."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='lifecycle_staff', password='Passw0rd!23', is_staff=True
        )
        self.ofw_user = User.objects.create_user(
            username='lifecycle_ofw', password='Passw0rd!23'
        )
        mark_as_ofw(self.ofw_user)
        self.profile = OFWProfile.objects.create(
            user=self.ofw_user, first_name='Case', last_name='OFW',
            country='Philippines',
        )
        self.concern = Concern.objects.create(
            ofw=self.profile, user=self.ofw_user,
            title='Unpaid salary', category=Concern.Category.SALARY,
            severity=Concern.Severity.HIGH, status=Concern.Status.OPEN,
            reported_date=timezone.localdate(),
            description='Employer has not paid for two months.',
        )
        self.report = PoliceReport.objects.create(
            ofw=self.profile, title='Missing OFW follow-up',
            description='No response after warning.',
            status=PoliceReport.Status.DRAFT,
            reported_by=self.staff,
        )
        self.client.force_login(self.staff)

    def test_staff_can_transition_concern_status(self):
        response = self.client.post(
            reverse('ofw:concern_status_ajax', args=[self.concern.pk]),
            {'status': 'resolved'},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['status_display'], 'Resolved')
        self.concern.refresh_from_db()
        self.assertEqual(self.concern.status, Concern.Status.RESOLVED)
        self.assertIsNotNone(self.concern.resolved_date)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.ofw_user,
                title__icontains='resolved',
            ).exists()
        )

    def test_ofw_cannot_transition_concern_status(self):
        self.client.force_login(self.ofw_user)
        response = self.client.post(
            reverse('ofw:concern_status_ajax', args=[self.concern.pk]),
            {'status': 'closed'},
        )
        self.assertEqual(response.status_code, 403)

    def test_invalid_status_rejected(self):
        response = self.client.post(
            reverse('ofw:concern_status_ajax', args=[self.concern.pk]),
            {'status': 'not_a_status'},
        )
        self.assertEqual(response.status_code, 400)

    def test_staff_can_transition_police_report_status(self):
        response = self.client.post(
            reverse('ofw:police_report_status_ajax', args=[self.report.pk]),
            {'status': 'responded'},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status_display'], 'Police Responded')
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, PoliceReport.Status.RESPONDED)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.ofw_user,
                title__icontains='responded',
            ).exists()
        )


class CheckDeployTests(TestCase):
    """The deploy health-check command verifies migrations and safe locations."""

    def setUp(self):
        from io import StringIO
        self.stdout = StringIO()
        call_command('seed_safe_locations', verbosity=0)

    def test_check_deploy_passes_when_healthy(self):
        # Should not raise: migrations applied and safe locations seeded.
        call_command('check_deploy', stdout=self.stdout)

    def test_check_deploy_fails_without_safe_locations(self):
        SafeLocation.objects.all().delete()
        with self.assertRaises(CommandError):
            call_command('check_deploy', stdout=self.stdout)


class MonitoringReportAttachmentTests(TestCase):
    """Report attachments only accept document and image file types."""

    def _form(self, name, size=4):
        return MonitoringReportForm(
            data={
                'title': 'Monthly report',
                'report_type': MonitoringReport.ReportType.MONTHLY,
                'period_start': '2026-01-01',
                'period_end': '2026-01-31',
                'country': 'Qatar',
                'summary': '',
                'status': MonitoringReport.Status.DRAFT,
            },
            files={'attachment': SimpleUploadedFile(name, b'x' * size)},
        )

    def test_rejects_html_attachment(self):
        form = self._form('evil.html')
        self.assertFalse(form.is_valid())
        self.assertIn('attachment', form.errors)

    def test_rejects_svg_attachment(self):
        form = self._form('evil.svg')
        self.assertFalse(form.is_valid())
        self.assertIn('attachment', form.errors)

    def test_accepts_pdf_attachment(self):
        form = self._form('report.pdf')
        self.assertTrue(form.is_valid(), form.errors)

    def test_rejects_oversized_attachment(self):
        form = self._form(
            'report.pdf', size=MonitoringReport.ATTACHMENT_MAX_SIZE + 1
        )
        self.assertFalse(form.is_valid())
        self.assertIn('attachment', form.errors)


class RateLimitTests(SimpleTestCase):
    """The cache-backed limiter blocks bursts from a single client."""

    def setUp(self):
        cache.clear()

    def _limited_view(self):
        @rate_limit('unit-test', 2, 60)
        def view(request):
            return JsonResponse({'ok': True})
        return view

    def _request(self, method='post', pk=1):
        request = getattr(RequestFactory(), method)('/test/')
        request.user = SimpleNamespace(pk=pk, is_authenticated=True)
        return request

    def test_blocks_requests_after_limit(self):
        view = self._limited_view()
        self.assertEqual(view(self._request()).status_code, 200)
        self.assertEqual(view(self._request()).status_code, 200)
        response = view(self._request())
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response['Retry-After'], '60')

    def test_other_methods_pass_through(self):
        view = self._limited_view()
        for _ in range(3):
            self.assertEqual(view(self._request('get')).status_code, 200)

    def test_buckets_are_per_user(self):
        view = self._limited_view()
        view(self._request(pk=1))
        view(self._request(pk=1))
        self.assertEqual(view(self._request(pk=1)).status_code, 429)
        self.assertEqual(view(self._request(pk=2)).status_code, 200)


class AIEndpointAccessTests(TestCase):
    """AI helpers are staff tools and are rate limited per account."""

    def setUp(self):
        cache.clear()
        self.staff = User.objects.create_user(
            username='ai_staff', password='Passw0rd!23', is_staff=True,
        )
        self.ofw_user = User.objects.create_user(
            username='ai_ofw', password='Passw0rd!23',
        )
        OFWProfile.objects.create(
            user=self.ofw_user, first_name='Ana', last_name='Reyes',
            country='Qatar',
        )

    def test_ofw_cannot_categorize_concerns(self):
        self.client.force_login(self.ofw_user)
        response = self.client.post(
            reverse('ofw:concern_categorize_ajax'),
            {'description': 'Unpaid salary for three months'},
        )
        self.assertEqual(response.status_code, 403)

    def test_ofw_cannot_triage_welfare(self):
        self.client.force_login(self.ofw_user)
        response = self.client.post(
            reverse('ofw:welfare_triage_ajax'),
            {'notes': 'No contact for a week', 'current_status': 'active'},
        )
        self.assertEqual(response.status_code, 403)

    def test_categorize_is_rate_limited(self):
        self.client.force_login(self.staff)
        url = reverse('ofw:concern_categorize_ajax')
        payload = {'description': 'Unpaid salary for three months'}
        with mock.patch(
            'apps.ofw.views.categorize_concern',
            return_value={
                'ok': True, 'category': 'salary', 'severity': 'medium',
                'reasoning': 'Suggested by AI.',
            },
        ):
            for _ in range(20):
                response = self.client.post(url, payload)
                self.assertEqual(response.status_code, 200)
            response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response['Retry-After'], '60')

    def test_chatbot_is_rate_limited(self):
        self.client.force_login(self.ofw_user)
        url = reverse('ofw:portal_chatbot_ajax')
        payload = {'question': 'How do I contact my agency?'}
        with mock.patch(
            'apps.ofw.views.ofw_chatbot',
            return_value={'ok': True, 'answer': 'Contact your agency.'},
        ):
            for _ in range(10):
                response = self.client.post(url, payload)
                self.assertEqual(response.status_code, 200)
            response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 429)


class AdminDashboardOverviewTests(TestCase):
    """The dashboard shows an administrator-only agency comparison."""

    def setUp(self):
        from apps.users.models import Agency, AgencyStaff

        self.Agency = Agency
        self.admin = User.objects.create_superuser(
            username='dashboard_admin', email='admin@example.com',
            password='Passw0rd!23',
        )
        self.alpha = Agency.objects.create(name='Alpha Agency', slug='alpha')
        self.beta = Agency.objects.create(name='Beta Agency', slug='beta')
        self.alpha_staff = User.objects.create_user(
            username='alpha_officer', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.alpha_staff, agency=self.alpha)

        self.alpha_ofw = OFWProfile.objects.create(
            first_name='Ana', last_name='Alpha', agency_org=self.alpha,
            welfare_status='distressed',
        )
        OFWProfile.objects.create(
            first_name='Ben', last_name='Beta', agency_org=self.beta,
        )
        Concern.objects.create(
            ofw=self.alpha_ofw, title='Salary delay', category='salary',
            severity='high', status='open', reported_date='2026-10-01',
        )
        Concern.objects.create(
            ofw=self.alpha_ofw, title='Resolved case', category='other',
            severity='low', status='resolved', reported_date='2026-09-01',
        )

    def test_admin_dashboard_has_agency_overview(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Agency overview')
        self.assertContains(response, 'Alpha Agency')
        self.assertContains(response, 'Beta Agency')
        overview = response.context['stats']['admin_overview']
        self.assertEqual(overview['agencies_total'], 2)
        self.assertEqual(overview['agency_users_total'], 1)
        rows = {row['agency'].name: row for row in overview['agency_rows']}
        self.assertEqual(rows['Alpha Agency']['ofw_total'], 1)
        self.assertEqual(rows['Alpha Agency']['attention_total'], 1)
        self.assertEqual(rows['Alpha Agency']['open_concern_total'], 1)
        self.assertEqual(overview['resolved_concerns_total'], 1)

    def test_agency_staff_does_not_see_global_agency_overview(self):
        self.client.force_login(self.alpha_staff)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['stats']['admin_overview'])
        self.assertNotContains(response, 'Agency overview')


class ReportAgencyFilterTests(TestCase):
    """Reports carry an agency column and stay inside the agency workspace."""

    def setUp(self):
        from apps.users.models import Agency, AgencyStaff

        self.Agency = Agency
        self.admin = User.objects.create_superuser(
            username='report_admin', email='admin@example.com',
            password='Passw0rd!23',
        )
        self.alpha = Agency.objects.create(name='Alpha Agency', slug='alpha')
        self.beta = Agency.objects.create(name='Beta Agency', slug='beta')
        self.alpha_staff = User.objects.create_user(
            username='alpha_report_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.alpha_staff, agency=self.alpha)

        self.alpha_report = MonitoringReport.objects.create(
            title='Alpha monthly report', report_type='monthly',
            period_start='2026-10-01', period_end='2026-10-31',
            status='submitted', agency=self.alpha,
        )
        self.beta_report = MonitoringReport.objects.create(
            title='Beta monthly report', report_type='monthly',
            period_start='2026-10-01', period_end='2026-10-31',
            status='submitted', agency=self.beta,
        )

    def test_admin_sees_agency_column_and_can_filter(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('ofw:report_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Agency')
        self.assertContains(response, 'Alpha monthly report')
        self.assertContains(response, 'Beta monthly report')

        filtered = self.client.get(
            reverse('ofw:report_list'), {'agency': self.alpha.pk}
        )
        self.assertContains(filtered, 'Alpha monthly report')
        self.assertNotContains(filtered, 'Beta monthly report')

    def test_agency_staff_only_sees_own_reports_even_with_foreign_filter(self):
        self.client.force_login(self.alpha_staff)
        unfiltered = self.client.get(reverse('ofw:report_list'))
        self.assertContains(unfiltered, 'Alpha monthly report')
        self.assertNotContains(unfiltered, 'Beta monthly report')

        foreign_filter = self.client.get(
            reverse('ofw:report_list'), {'agency': self.beta.pk}
        )
        self.assertEqual(foreign_filter.status_code, 200)
        self.assertEqual(
            list(foreign_filter.context['page_obj'].object_list), []
        )

    def test_agency_report_created_through_ajax_is_tagged(self):
        self.client.force_login(self.alpha_staff)
        response = self.client.post(reverse('ofw:report_save_ajax'), {
            'title': 'New agency report',
            'report_type': 'monthly',
            'period_start': '2026-11-01',
            'period_end': '2026-11-30',
            'country': 'Qatar',
            'summary': 'Summary',
            'status': 'draft',
        })

        self.assertEqual(response.status_code, 200)
        report = MonitoringReport.objects.get(title='New agency report')
        self.assertEqual(report.agency, self.alpha)


class WelfareDateFilterTests(TestCase):
    """Welfare assessments can be narrowed to a date range."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='welfare_staff', password='Passw0rd!23', is_staff=True,
        )
        self.old_ofw = OFWProfile.objects.create(
            first_name='Oldcase', last_name='Worker',
        )
        self.new_ofw = OFWProfile.objects.create(
            first_name='Newcase', last_name='Worker',
        )
        WelfareAssessment.objects.create(
            ofw=self.old_ofw, status='active', risk_level='low',
            assessment_date='2026-01-15', assessor='Officer',
        )
        WelfareAssessment.objects.create(
            ofw=self.new_ofw, status='active', risk_level='low',
            assessment_date='2026-10-15', assessor='Officer',
        )
        self.client.force_login(self.staff)

    def test_date_from_limits_assessments(self):
        response = self.client.get(
            reverse('ofw:assessment_list'), {'date_from': '2026-10-01'}
        )

        self.assertEqual(response.status_code, 200)
        names = [
            assessment.ofw.first_name
            for assessment in response.context['page_obj'].object_list
        ]
        self.assertIn('Newcase', names)
        self.assertNotIn('Oldcase', names)

    def test_date_to_limits_assessments(self):
        response = self.client.get(
            reverse('ofw:assessment_list'), {'date_to': '2026-02-01'}
        )

        self.assertEqual(response.status_code, 200)
        names = [
            assessment.ofw.first_name
            for assessment in response.context['page_obj'].object_list
        ]
        self.assertIn('Oldcase', names)
        self.assertNotIn('Newcase', names)


class ConcernNotificationRecipientTests(TestCase):
    """Resolving a staff-recorded concern notifies the OFW, never the staff."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='concern_staff', password='Passw0rd!23', is_staff=True,
        )
        self.ofw_user = User.objects.create_user(
            username='concern_ofw', password='Passw0rd!23',
        )
        self.profile = OFWProfile.objects.create(
            user=self.ofw_user, first_name='Nena', last_name='Worker',
        )
        self.concern = Concern.objects.create(
            ofw=self.profile, user=self.staff, title='Unpaid wages',
            category='salary', severity='high', status='open',
            reported_date='2026-10-01',
        )
        self.client.force_login(self.staff)

    def test_resolved_concern_notifies_the_ofw_owner(self):
        response = self.client.post(
            reverse('ofw:concern_status_ajax', args=[self.concern.pk]),
            {'status': 'resolved'},
        )

        self.assertEqual(response.status_code, 200)
        self.concern.refresh_from_db()
        self.assertEqual(self.concern.status, 'resolved')
        self.assertTrue(Notification.objects.filter(
            recipient=self.ofw_user,
            title='Your concern has been resolved',
        ).exists())
        self.assertFalse(Notification.objects.filter(
            recipient=self.staff,
            title='Your concern has been resolved',
        ).exists())

    def test_profile_without_account_does_not_notify_the_staff_creator(self):
        profile = OFWProfile.objects.create(
            first_name='Paper', last_name='Only',
        )
        concern = Concern.objects.create(
            ofw=profile, user=self.staff, title='Paper concern',
            category='other', severity='low', status='open',
            reported_date='2026-10-02',
        )

        response = self.client.post(
            reverse('ofw:concern_status_ajax', args=[concern.pk]),
            {'status': 'resolved'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Notification.objects.filter(
            recipient=self.staff,
            title='Your concern has been resolved',
        ).exists())


class EmergencyContactAgencyIsolationTests(TestCase):
    """Private staff contacts never leak to another agency."""

    def setUp(self):
        from apps.users.models import Agency, AgencyStaff

        self.Agency = Agency
        self.admin = User.objects.create_superuser(
            username='contact_admin', email='admin@example.com',
            password='Passw0rd!23',
        )
        self.alpha = Agency.objects.create(name='Alpha Agency', slug='alpha')
        self.beta = Agency.objects.create(name='Beta Agency', slug='beta')
        self.alpha_staff = User.objects.create_user(
            username='alpha_contact_staff', password='Passw0rd!23',
            is_staff=True,
        )
        AgencyStaff.objects.create(user=self.alpha_staff, agency=self.alpha)
        self.beta_staff = User.objects.create_user(
            username='beta_contact_staff', password='Passw0rd!23',
            is_staff=True,
        )
        AgencyStaff.objects.create(user=self.beta_staff, agency=self.beta)

        self.alpha_ofw = User.objects.create_user(
            username='alpha_contact_ofw', password='Passw0rd!23',
        )
        OFWProfile.objects.create(
            user=self.alpha_ofw, first_name='Alpha', last_name='OFW',
            agency_org=self.alpha,
        )
        self.beta_ofw = User.objects.create_user(
            username='beta_contact_ofw', password='Passw0rd!23',
        )
        OFWProfile.objects.create(
            user=self.beta_ofw, first_name='Beta', last_name='OFW',
            agency_org=self.beta,
        )

        EmergencyContact.objects.create(
            name='Alpha staff record', contact_type='family', phone='09170000001',
            agency=self.alpha,
        )
        EmergencyContact.objects.create(
            name='Beta staff record', contact_type='family', phone='09170000002',
            agency=self.beta,
        )
        EmergencyContact.objects.create(
            name='Legacy staff record', contact_type='other', phone='09170000003',
        )
        EmergencyContact.objects.create(
            name='Shared OWWA hotline', contact_type='owwa', phone='09170000004',
        )
        EmergencyContact.objects.create(
            user=self.alpha_ofw, name='Alpha family', contact_type='family',
            phone='09170000005',
        )
        EmergencyContact.objects.create(
            user=self.beta_ofw, name='Beta family', contact_type='family',
            phone='09170000006',
        )

    def test_agency_sees_only_its_own_private_contacts(self):
        self.client.force_login(self.alpha_staff)
        response = self.client.get(reverse('ofw:contact_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Alpha staff record')
        self.assertContains(response, 'Alpha family')
        self.assertContains(response, 'Shared OWWA hotline')
        self.assertNotContains(response, 'Beta staff record')
        self.assertNotContains(response, 'Legacy staff record')
        self.assertNotContains(response, 'Beta family')

    def test_admin_still_sees_every_contact(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('ofw:contact_list'))

        self.assertContains(response, 'Alpha staff record')
        self.assertContains(response, 'Beta staff record')
        self.assertContains(response, 'Legacy staff record')

    def test_foreign_contact_detail_is_not_reachable(self):
        beta_contact = EmergencyContact.objects.get(name='Beta staff record')
        self.client.force_login(self.alpha_staff)
        response = self.client.get(
            reverse('ofw:contact_get_ajax', args=[beta_contact.pk])
        )

        self.assertEqual(response.status_code, 404)

    def test_new_private_contact_is_stamped_with_the_agency(self):
        self.client.force_login(self.alpha_staff)
        response = self.client.post(reverse('ofw:contact_save_ajax'), {
            'name': 'Alpha new contact',
            'contact_type': 'employer',
            'phone': '09170000007',
            'country': '',
        })

        self.assertEqual(response.status_code, 200)
        contact = EmergencyContact.objects.get(name='Alpha new contact')
        self.assertEqual(contact.agency, self.alpha)

        self.client.force_login(self.beta_staff)
        beta_page = self.client.get(reverse('ofw:contact_list'))
        beta_names = {
            item.name for item in beta_page.context['page_obj'].object_list
        }
        self.assertNotIn('Alpha new contact', beta_names)

    def test_new_public_hotline_stays_shared(self):
        self.client.force_login(self.alpha_staff)
        response = self.client.post(reverse('ofw:contact_save_ajax'), {
            'name': 'Alpha public hotline',
            'contact_type': 'police',
            'phone': '09170000008',
            'country': 'Philippines',
        })

        self.assertEqual(response.status_code, 200)
        contact = EmergencyContact.objects.get(name='Alpha public hotline')
        self.assertIsNone(contact.agency)

        self.client.force_login(self.beta_staff)
        beta_page = self.client.get(reverse('ofw:contact_list'))
        beta_names = {
            item.name for item in beta_page.context['page_obj'].object_list
        }
        self.assertIn('Alpha public hotline', beta_names)


class ManagerNotificationScopeTests(TestCase):
    """High-priority alerts reach administrators; routine ones stay agency-local."""

    def setUp(self):
        from apps.users.models import Agency, AgencyStaff

        self.alpha = Agency.objects.create(name='Alpha Agency', slug='alpha')
        self.beta = Agency.objects.create(name='Beta Agency', slug='beta')
        self.admin = User.objects.create_superuser(
            username='scope_admin', email='admin@example.com',
            password='Passw0rd!23',
        )
        self.alpha_staff = User.objects.create_user(
            username='scope_alpha_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.alpha_staff, agency=self.alpha)
        self.beta_staff = User.objects.create_user(
            username='scope_beta_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.beta_staff, agency=self.beta)
        # Legacy global staff account: can see every agency's records.
        self.global_staff = User.objects.create_user(
            username='scope_global_staff', password='Passw0rd!23', is_staff=True,
        )

    def _send(self, level):
        from apps.ofw.notifications import notify_managers

        notify_managers(
            title='Scope test',
            message='A scoped notification',
            level=level,
            agency=self.alpha,
        )
        return set(
            Notification.objects.values_list('recipient__username', flat=True)
        )

    def test_danger_reaches_administrators_and_global_staff(self):
        recipients = self._send(Notification.Level.DANGER)

        self.assertIn('scope_admin', recipients)
        self.assertIn('scope_alpha_staff', recipients)
        self.assertIn('scope_global_staff', recipients)
        self.assertNotIn('scope_beta_staff', recipients)

    def test_warning_also_reaches_administrators(self):
        recipients = self._send(Notification.Level.WARNING)

        self.assertIn('scope_admin', recipients)
        self.assertIn('scope_alpha_staff', recipients)
        self.assertNotIn('scope_beta_staff', recipients)

    def test_success_stays_inside_the_agency(self):
        recipients = self._send(Notification.Level.SUCCESS)

        self.assertEqual(recipients, {'scope_alpha_staff'})

    def test_info_stays_inside_the_agency(self):
        recipients = self._send(Notification.Level.INFO)

        self.assertEqual(recipients, {'scope_alpha_staff'})


class AllActivityTests(TestCase):
    """The administrator feed shows every notification and management action."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='activity_admin', email='activity@example.com',
            password='Passw0rd!23',
        )
        self.staff = User.objects.create_user(
            username='activity_staff', password='Passw0rd!23', is_staff=True,
        )
        self.ofw_user = User.objects.create_user(
            username='activity_ofw', password='Passw0rd!23',
        )
        Notification.objects.create(
            recipient=self.staff,
            title='Agency staff alert',
            message='Needs follow up',
            level=Notification.Level.WARNING,
        )
        Notification.objects.create(
            recipient=self.ofw_user,
            title='OFW welcome',
            message='Complete your profile',
            level=Notification.Level.INFO,
        )
        AuditLog.objects.create(
            user=self.admin,
            action=AuditLog.Action.CREATE,
            model_name='OFWProfile',
            object_repr='Maria Santos',
            changes='{"first_name": "Maria"}',
        )

    def test_superuser_sees_every_notification_and_action(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('ofw:all_activity'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Agency staff alert')
        self.assertContains(response, 'OFW welcome')
        self.assertContains(response, 'Maria Santos')

    def test_non_superusers_are_forbidden(self):
        for user in (self.staff, self.ofw_user):
            self.client.force_login(user)
            response = self.client.get(reverse('ofw:all_activity'))
            self.assertEqual(response.status_code, 403)

    def test_level_filter_limits_notifications(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse('ofw:all_activity'),
            {'source': 'notifications', 'level': 'warning'},
        )

        self.assertContains(response, 'Agency staff alert')
        self.assertNotContains(response, 'OFW welcome')

    def test_search_matches_notifications_and_management_actions(self):
        self.client.force_login(self.admin)

        by_message = self.client.get(
            reverse('ofw:all_activity'), {'q': 'follow up'}
        )
        self.assertContains(by_message, 'Agency staff alert')
        self.assertNotContains(by_message, 'Maria Santos')

        by_record = self.client.get(
            reverse('ofw:all_activity'), {'q': 'Maria'}
        )
        self.assertContains(by_record, 'Maria Santos')
        self.assertNotContains(by_record, 'Agency staff alert')

    def test_sidebar_link_is_visible_only_to_superusers(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('dashboard')), 'All Activity')

        self.client.force_login(self.staff)
        self.assertNotContains(
            self.client.get(reverse('dashboard')), 'All Activity'
        )


class ConcernDetailStatusControlTests(TestCase):
    """The status control on the concern detail page must actually work."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='status_staff', password='Passw0rd!23', is_staff=True,
        )
        self.profile = OFWProfile.objects.create(
            first_name='Nena', last_name='Ramos', country='Dubai',
        )
        self.concern = Concern.objects.create(
            ofw=self.profile,
            title='Unpaid salary',
            category='salary',
            severity='high',
            status=Concern.Status.RESOLVED,
            reported_date=timezone.localdate(),
            resolved_date=timezone.localdate(),
            description='Unpaid salary for two months.',
        )
        self.client.force_login(self.staff)

    def test_detail_page_lists_every_status_option(self):
        response = self.client.get(
            reverse('ofw:concern_detail', args=[self.concern.pk])
        )

        self.assertEqual(response.status_code, 200)
        for value, _label in Concern.Status.choices:
            self.assertContains(response, f'<option value="{value}"')
        self.assertContains(response, 'id="concernStatusBadge"')
        self.assertContains(response, 'status-badge')

    def test_status_endpoint_returns_the_badge_class(self):
        response = self.client.post(
            reverse('ofw:concern_status_ajax', args=[self.concern.pk]),
            {'status': Concern.Status.IN_PROGRESS},
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status_display'], 'In Progress')
        self.assertEqual(data['status_class'], 'bg-warning-lt text-warning')

    def test_reopening_a_concern_clears_the_resolution_date(self):
        response = self.client.post(
            reverse('ofw:concern_status_ajax', args=[self.concern.pk]),
            {'status': Concern.Status.OPEN},
        )

        self.assertEqual(response.status_code, 200)
        self.concern.refresh_from_db()
        self.assertEqual(self.concern.status, Concern.Status.OPEN)
        self.assertIsNone(self.concern.resolved_date)

    def test_resolving_stamps_the_resolution_date(self):
        self.concern.resolved_date = None
        self.concern.status = Concern.Status.OPEN
        self.concern.save(update_fields=['status', 'resolved_date'])

        response = self.client.post(
            reverse('ofw:concern_status_ajax', args=[self.concern.pk]),
            {'status': Concern.Status.RESOLVED},
        )

        self.assertEqual(response.status_code, 200)
        self.concern.refresh_from_db()
        self.assertEqual(self.concern.resolved_date, timezone.localdate())


class ConcernResolutionDateFormTests(TestCase):
    """The add/edit modal keeps the resolution date in step with the status."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='concern_form_staff', password='Passw0rd!23', is_staff=True,
        )
        self.profile = OFWProfile.objects.create(
            first_name='Lito', last_name='Cruz', country='Qatar',
        )

    def _form(self, **overrides):
        data = {
            'ofw': self.profile.pk,
            'category': 'salary',
            'severity': 'medium',
            'status': Concern.Status.OPEN,
            'reported_date': timezone.localdate().isoformat(),
            'description': 'Salary was delayed.',
        }
        data.update(overrides)
        return ConcernForm(data=data, user=self.staff)

    def test_saving_a_resolved_concern_sets_the_resolution_date(self):
        form = self._form(status=Concern.Status.RESOLVED)
        self.assertTrue(form.is_valid(), form.errors)

        concern = form.save()

        self.assertEqual(concern.resolved_date, timezone.localdate())

    def test_editing_a_resolved_concern_back_to_open_clears_the_date(self):
        concern = self._form(status=Concern.Status.RESOLVED).save()
        form = ConcernForm(
            data={
                'ofw': self.profile.pk,
                'category': 'salary',
                'severity': 'medium',
                'status': Concern.Status.OPEN,
                'reported_date': concern.reported_date.isoformat(),
                'description': concern.description,
                'resolved_date': concern.resolved_date.isoformat(),
            },
            instance=concern,
            user=self.staff,
        )
        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        concern.refresh_from_db()

        self.assertEqual(concern.status, Concern.Status.OPEN)
        self.assertIsNone(concern.resolved_date)


class ManagementFilterUiTests(TestCase):
    """Filters exist in the UI, not only in the URL contract."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='filter_staff', password='Passw0rd!23', is_staff=True,
        )
        self.profile = OFWProfile.objects.create(
            first_name='Mila', last_name='Reyes', country='Kuwait',
        )
        self.client.force_login(self.staff)

    def test_concern_list_renders_status_category_severity_and_date_filters(self):
        response = self.client.get(reverse('ofw:concern_list'))

        for name in ('status', 'category', 'severity', 'date_from', 'date_to'):
            self.assertContains(response, f'name="{name}"')

    def test_assessment_list_renders_status_risk_and_date_filters(self):
        response = self.client.get(reverse('ofw:assessment_list'))

        for name in ('status', 'risk_level', 'date_from', 'date_to'):
            self.assertContains(response, f'name="{name}"')

    def test_checkin_list_renders_condition_and_date_filters(self):
        response = self.client.get(reverse('ofw:checkin_list'))

        for name in ('condition', 'date_from', 'date_to'):
            self.assertContains(response, f'name="{name}"')

    def test_contact_list_renders_type_filter(self):
        response = self.client.get(reverse('ofw:contact_list'))

        self.assertContains(response, 'name="contact_type"')

    def test_concern_status_filter_limits_the_list(self):
        Concern.objects.create(
            ofw=self.profile, title='Open case', status=Concern.Status.OPEN,
            category='other', severity='low', reported_date=timezone.localdate(),
        )
        Concern.objects.create(
            ofw=self.profile, title='Resolved case',
            status=Concern.Status.RESOLVED, category='other', severity='low',
            reported_date=timezone.localdate(),
        )
        response = self.client.get(
            reverse('ofw:concern_list'), {'status': Concern.Status.RESOLVED}
        )

        self.assertContains(response, 'Resolved case')
        self.assertNotContains(response, 'Open case')

    def test_invalid_date_filters_do_not_crash_management_lists(self):
        WelfareAssessment.objects.create(
            ofw=self.profile, status='active', risk_level='low',
            assessment_date=timezone.localdate(),
        )
        for url_name in ('ofw:assessment_list', 'ofw:concern_list', 'ofw:checkin_list'):
            with self.subTest(page=url_name):
                response = self.client.get(
                    reverse(url_name), {'date_from': 'not-a-date'}
                )
                self.assertEqual(response.status_code, 200)


class LegacyContactEditTests(TestCase):
    """A blank stored contact type must not become Emergency on save."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='legacy_admin', email='legacy@example.com',
            password='Passw0rd!23',
        )
        self.ofw_user = User.objects.create_user(
            username='legacy_ofw', password='Passw0rd!23',
        )
        mark_as_ofw(self.ofw_user)
        self.profile = OFWProfile.objects.create(
            user=self.ofw_user, first_name='Liza', last_name='Santos',
            country='Saudi Arabia',
        )
        self.contact = EmergencyContact.objects.create(
            user=self.ofw_user, name='Legacy contact', contact_type='',
            phone='09171234567',
        )
        self.client.force_login(self.admin)

    def test_edit_payload_uses_the_effective_contact_type(self):
        response = self.client.get(reverse('ofw:contact_list'))

        rows = response.context['rows_json']
        self.assertEqual(rows[str(self.contact.pk)]['contact_type'], 'family')


class EmergencyContactDuplicateTests(TestCase):
    """New directory entries cannot silently duplicate an existing record."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='dup_admin', email='dup@example.com',
            password='Passw0rd!23',
        )

    def _form(self, **overrides):
        data = {
            'name': 'Mama Santos',
            'contact_type': 'family',
            'phone': '09171234567',
            'country': 'Philippines',
        }
        data.update(overrides)
        return EmergencyContactForm(data=data, user=self.admin)

    def test_duplicate_name_type_and_phone_is_rejected(self):
        first = self._form()
        self.assertTrue(first.is_valid(), first.errors)
        first.save()

        second = self._form()

        self.assertFalse(second.is_valid())
        self.assertIn(
            'already exists', ' '.join(second.non_field_errors())
        )

    def test_a_different_phone_is_allowed(self):
        self._form().save()

        second = self._form(phone='09179876543')

        self.assertTrue(second.is_valid(), second.errors)



class OFWSafetyGapFixTests(TestCase):
    """Coverage for the safety gap fixes: activity, offline notices, alerts,
    police requests and guidance snapshots."""

    def setUp(self):
        from apps.users.models import Agency, AgencyStaff

        cache.clear()
        self.agency = Agency.objects.create(
            name='Gulf Manpower', slug='gulf-manpower', phone='+971 4 111 2222',
        )
        self.user = User.objects.create_user(
            username='gap_ofw', password='Passw0rd!23',
            email='gap_ofw@example.com',
        )
        self.profile = OFWProfile.objects.create(
            user=self.user, first_name='Mila', last_name='Santos',
            country='United Arab Emirates', city_abroad='Dubai',
            agency_org=self.agency, agency=self.agency.name,
        )
        self.other_user = User.objects.create_user(
            username='gap_other_ofw', password='Passw0rd!23'
        )
        self.other_profile = OFWProfile.objects.create(
            user=self.other_user, first_name='Ben', last_name='Cruz',
            country='Qatar', city_abroad='Doha',
        )
        self.staff = User.objects.create_user(
            username='gap_staff', password='Passw0rd!23', is_staff=True
        )
        AgencyStaff.objects.create(user=self.staff, agency=self.agency)
        self.admin = User.objects.create_superuser(
            username='gap_admin', password='Passw0rd!23',
            email='gap_admin@example.com',
        )
        self.police = SafeLocation.objects.create(
            name='Dubai Police Station',
            location_type=SafeLocation.LocationType.POLICE_STATION,
            country='United Arab Emirates', city='Dubai',
            address='Al Barsha', phone='+971 4 999 9999',
            latitude='25.204800', longitude='55.270800',
        )

    def _activity(self, **defaults):
        activity, _ = OFWActivity.objects.get_or_create(user=self.user)
        for key, value in defaults.items():
            setattr(activity, key, value)
        activity.save()
        return activity

    # --- activity middleware ------------------------------------------------

    def test_portal_visit_records_activity(self):
        from apps.ofw.middleware import OFWActivityMiddleware

        activity = self._activity(
            last_activity_at=timezone.now() - timedelta(minutes=30)
        )
        self.client.force_login(self.user)
        OFWActivityMiddleware.record_activity(
            SimpleNamespace(
                user=self.user, method='GET', path='/ofw/portal/',
            )
        )
        activity.refresh_from_db()
        self.assertGreater(
            activity.last_activity_at,
            timezone.now() - timedelta(minutes=1),
        )

    def test_activity_is_throttled_to_five_minutes(self):
        from apps.ofw.middleware import OFWActivityMiddleware

        recent = timezone.now() - timedelta(minutes=1)
        activity = self._activity(last_activity_at=recent)
        OFWActivityMiddleware.record_activity(
            SimpleNamespace(
                user=self.user, method='GET', path='/ofw/portal/',
            )
        )
        activity.refresh_from_db()
        self.assertEqual(activity.last_activity_at, recent)

    def test_non_portal_and_staff_requests_are_ignored(self):
        from apps.ofw.middleware import OFWActivityMiddleware

        OFWActivityMiddleware.record_activity(
            SimpleNamespace(user=self.staff, method='GET', path='/ofw/portal/')
        )
        OFWActivityMiddleware.record_activity(
            SimpleNamespace(user=self.user, method='GET', path='/ofw/profile/1/')
        )
        activity = OFWActivity.objects.get(user=self.user)
        self.assertIsNone(activity.last_activity_at)
        self.assertFalse(
            OFWActivity.objects.filter(user=self.staff).exists()
        )

    # --- offline notice -----------------------------------------------------

    def test_offline_notice_pauses_inactivity_warning(self):
        until = timezone.localdate() + timedelta(days=3)
        self._activity(
            last_login_at=timezone.now() - timedelta(days=5),
            last_activity_at=None,
            offline_notice_until=until,
            offline_notice_note='At sea',
        )
        call_command('check_ofw_inactivity', stdout=open(os.devnull, 'w'))

        self.assertFalse(
            Notification.objects.filter(
                title__icontains='login warning',
            ).exists()
        )
        activity = OFWActivity.objects.get(user=self.user)
        self.assertTrue(activity.offline_notice_active)
        self.assertIsNone(activity.warning_sent_at)

    def test_offline_notice_can_be_set_from_the_portal(self):
        self.client.force_login(self.user)
        until = timezone.localdate() + timedelta(days=2)
        response = self.client.post(
            reverse('ofw:portal_login_warnings'),
            {
                'action': 'set_offline_notice',
                'until': until.isoformat(),
                'note': 'Remote site',
            },
        )
        self.assertEqual(response.status_code, 302)
        activity = OFWActivity.objects.get(user=self.user)
        self.assertEqual(activity.offline_notice_until, until)
        self.assertEqual(activity.offline_notice_note, 'Remote site')

    def test_offline_notice_rejects_dates_beyond_thirty_days(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('ofw:portal_login_warnings'),
            {
                'action': 'set_offline_notice',
                'until': (
                    timezone.localdate() + timedelta(days=45)
                ).isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200)
        activity = OFWActivity.objects.get(user=self.user)
        self.assertIsNone(activity.offline_notice_until)

    def test_clearing_the_offline_notice_resumes_warnings(self):
        self._activity(
            offline_notice_until=timezone.localdate() + timedelta(days=2),
            offline_notice_note='At sea',
        )
        self.client.force_login(self.user)
        self.client.post(
            reverse('ofw:portal_login_warnings'),
            {'action': 'clear_offline_notice'},
        )
        activity = OFWActivity.objects.get(user=self.user)
        self.assertIsNone(activity.offline_notice_until)
        self.assertEqual(activity.offline_notice_note, '')

    # --- warning email ------------------------------------------------------

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'
    )
    def test_warning_email_is_sent_when_address_exists(self):
        from django.core import mail

        from apps.ofw.activity import send_ofw_warning_email

        sent = send_ofw_warning_email(
            self.user, 'Subject', 'Body',
        )
        self.assertTrue(sent)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['gap_ofw@example.com'])

    def test_warning_email_is_skipped_without_address(self):
        from apps.ofw.activity import send_ofw_warning_email

        self.user.email = ''
        self.user.save(update_fields=['email'])
        self.assertFalse(send_ofw_warning_email(self.user, 'Subject', 'Body'))

    # --- alert responses ----------------------------------------------------

    def _alert(self, **overrides):
        defaults = {
            'ofw': self.profile,
            'title': 'Welfare check needed',
            'message': 'No activity for four days.',
            'level': EmergencyAlert.Level.WARNING,
        }
        defaults.update(overrides)
        return EmergencyAlert.objects.create(**defaults)

    def test_ofw_marks_alert_safe(self):
        alert = self._alert()
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('ofw:portal_alert_respond', args=[alert.pk]),
            {'action': 'safe', 'note': 'At the hospital, all good.'},
        )
        self.assertEqual(response.status_code, 302)
        alert.refresh_from_db()
        self.assertEqual(alert.status, EmergencyAlert.Status.RESOLVED)
        self.assertIn('At the hospital', alert.message)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                title__icontains='marked safe',
            ).exists()
        )

    def test_ofw_asks_for_continued_help(self):
        alert = self._alert()
        self.client.force_login(self.user)
        self.client.post(
            reverse('ofw:portal_alert_respond', args=[alert.pk]),
            {'action': 'need_help', 'note': 'Still locked out.'},
        )
        alert.refresh_from_db()
        self.assertEqual(alert.level, EmergencyAlert.Level.DANGER)
        self.assertIn('Still locked out', alert.message)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                title__icontains='still needs help',
            ).exists()
        )

    def test_ofw_cannot_respond_to_another_ofw_alert(self):
        alert = self._alert(ofw=self.other_profile)
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('ofw:portal_alert_respond', args=[alert.pk]),
            {'action': 'safe'},
        )
        self.assertEqual(response.status_code, 404)
        alert.refresh_from_db()
        self.assertEqual(alert.status, EmergencyAlert.Status.OPEN)

    def test_cancel_sos_targets_the_requested_alert(self):
        older = self._alert(title='Older alert')
        newer = self._alert(title='Newer alert')
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('ofw:portal_cancel_sos'), {'alert_id': older.pk},
        )
        self.assertEqual(response.status_code, 302)
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(older.status, EmergencyAlert.Status.RESOLVED)
        self.assertEqual(newer.status, EmergencyAlert.Status.OPEN)

    # --- police requests ----------------------------------------------------

    def test_ofw_can_request_police_assistance(self):
        alert = self._alert()
        self.client.force_login(self.user)
        response = self.client.post(
            reverse('ofw:portal_request_police'),
            {'message': 'My employer took my passport and I am afraid.'},
        )
        self.assertEqual(response.status_code, 302)
        report = PoliceReport.objects.get(ofw=self.profile)
        self.assertTrue(report.requested_by_ofw)
        self.assertEqual(report.status, PoliceReport.Status.DRAFT)
        self.assertEqual(report.reported_by, self.user)
        alert.refresh_from_db()
        self.assertEqual(alert.police_report_id, report.pk)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                title__icontains='Police help requested',
            ).exists()
        )

    def test_short_police_request_is_rejected(self):
        self.client.force_login(self.user)
        self.client.post(
            reverse('ofw:portal_request_police'), {'message': 'help'},
        )
        self.assertFalse(
            PoliceReport.objects.filter(ofw=self.profile).exists()
        )

    def test_duplicate_open_police_request_is_blocked(self):
        PoliceReport.objects.create(
            ofw=self.profile, title='Existing request',
            status=PoliceReport.Status.DRAFT, reported_by=self.user,
            requested_by_ofw=True,
        )
        self.client.force_login(self.user)
        self.client.post(
            reverse('ofw:portal_request_police'),
            {'message': 'A second request with enough detail.'},
        )
        self.assertEqual(
            PoliceReport.objects.filter(ofw=self.profile).count(), 1,
        )

    def test_police_report_detail_is_private_to_the_ofw(self):
        report = PoliceReport.objects.create(
            ofw=self.other_profile, title='Other OFW report',
            status=PoliceReport.Status.DRAFT, reported_by=self.staff,
        )
        self.client.force_login(self.user)
        response = self.client.get(
            reverse('ofw:portal_police_report_detail', args=[report.pk])
        )
        self.assertEqual(response.status_code, 404)

    # --- management police flow --------------------------------------------

    def test_recording_police_contact_saves_details_and_notifies_ofw(self):
        report = PoliceReport.objects.create(
            ofw=self.profile, title='Missing OFW follow-up',
            status=PoliceReport.Status.DRAFT, reported_by=self.staff,
        )
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('ofw:police_report_submit', args=[report.pk]),
            {
                'police_station': 'Dubai Police Station',
                'police_contact': '+971 4 999 9999',
                'report_number': '2026-004512',
                'officer_name': 'Officer Karim',
                'follow_up_on': '2026-12-01',
            },
        )
        self.assertEqual(response.status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.status, PoliceReport.Status.SUBMITTED)
        self.assertEqual(report.report_number, '2026-004512')
        self.assertEqual(report.officer_name, 'Officer Karim')
        self.assertEqual(report.follow_up_on.isoformat(), '2026-12-01')
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.user,
                title__icontains='Police contact recorded',
            ).exists()
        )

    def test_closing_a_report_stores_the_resolution_note(self):
        report = PoliceReport.objects.create(
            ofw=self.profile, title='Missing OFW follow-up',
            status=PoliceReport.Status.SUBMITTED, reported_by=self.staff,
        )
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('ofw:police_report_status_ajax', args=[report.pk]),
            {'status': 'closed', 'resolution_note': 'OFW contacted, safe.'},
        )
        self.assertEqual(response.status_code, 200)
        report.refresh_from_db()
        self.assertEqual(report.status, PoliceReport.Status.CLOSED)
        self.assertEqual(report.resolution_note, 'OFW contacted, safe.')

    # --- guidance and coverage ---------------------------------------------

    def test_guidance_page_includes_offline_snapshot_and_police_card(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal_emergency_guidance'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'guidanceSnapshot')
        self.assertContains(response, 'Save offline copy')
        self.assertContains(response, 'Nearest police station')
        self.assertContains(response, 'Dubai Police Station')

    def test_guidance_flags_missing_embassy_office(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal_emergency_guidance'))
        self.assertContains(response, 'No embassy / POLO / OWWA office yet')

    def test_safe_locations_page_lists_coverage_gaps_for_staff(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('ofw:safe_locations'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Missing embassy / POLO / OWWA office')
        self.assertContains(response, 'United Arab Emirates')

    def test_inactive_page_shows_offline_badge(self):
        self._activity(
            last_login_at=timezone.now() - timedelta(days=4),
            last_activity_at=None,
            days_inactive=4,
            is_account_active=False,
            offline_notice_until=timezone.localdate() + timedelta(days=2),
            offline_notice_note='At sea',
        )
        self.client.force_login(self.staff)
        response = self.client.get(reverse('ofw:inactive_ofws'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Offline until')
        self.assertContains(response, 'At sea')

    def test_login_warning_page_keeps_history_after_reset(self):
        AuditLog.objects.create(
            user=None, action=AuditLog.Action.UPDATE,
            model_name='OFW activity', object_id=str(self.user.pk),
            object_repr='Mila Santos',
            changes='{"stage": "warning", "days_inactive": 4}',
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal_login_warnings'))
        self.assertContains(response, 'Warning history')
        self.assertContains(response, 'Mila Santos')
    def test_management_police_page_renders_status_controls(self):
        PoliceReport.objects.create(
            ofw=self.profile, title='Missing OFW follow-up',
            status=PoliceReport.Status.DRAFT, reported_by=self.staff,
            requested_by_ofw=True,
        )
        self.client.force_login(self.staff)
        response = self.client.get(reverse('ofw:police_reports'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'status-select')
        self.assertContains(response, 'OFW requested')
        self.assertContains(response, 'Record contact')

    def test_ofw_sees_the_full_report_detail(self):
        report = PoliceReport.objects.create(
            ofw=self.profile, title='Missing OFW follow-up',
            description='Agency cannot reach the OFW.',
            police_station='Dubai Police Station',
            report_number='2026-004512',
            officer_name='Officer Karim',
            status=PoliceReport.Status.SUBMITTED,
            reported_by=self.staff,
        )
        self.client.force_login(self.user)
        response = self.client.get(
            reverse('ofw:portal_police_report_detail', args=[report.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Case / blotter number')
        self.assertContains(response, '2026-004512')
        self.assertContains(response, 'Officer Karim')

class OFWPortalFeatureGapTests(TestCase):
    """Coverage for the seven OFW portal pages and the connected staff view."""

    def setUp(self):
        from apps.users.models import Agency, AgencyStaff

        cache.clear()
        self.agency = Agency.objects.create(
            name='Pacific Manpower', slug='pacific-manpower',
            phone='+971 4 555 0100', email='help@pacific.example',
            address='Deira, Dubai',
        )
        self.user = User.objects.create_user(
            username='gap_portal_ofw', password='Passw0rd!23',
            email='gap_portal@example.com',
        )
        self.profile = OFWProfile.objects.create(
            user=self.user, first_name='Liza', last_name='Ramos',
            country='United Arab Emirates', city_abroad='Dubai',
            agency_org=self.agency, agency=self.agency.name,
        )
        self.staff = User.objects.create_user(
            username='gap_portal_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.staff, agency=self.agency)

    def test_home_explains_activity_clock_and_links_notifications(self):
        OFWActivity.objects.update_or_create(
            user=self.user,
            defaults={
                'last_login_at': timezone.now() - timedelta(days=2),
                'last_activity_at': timezone.now() - timedelta(minutes=5),
            },
        )
        Notification.objects.create(
            recipient=self.user, title='Agency message',
            message='Please confirm your address.', level=Notification.Level.INFO,
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal'))
        self.assertContains(response, 'Last activity')
        self.assertContains(response, 'successful sign-ins and pages you open')
        self.assertContains(response, reverse('ofw:notifications'))
        self.assertContains(response, 'Agency message')

    def test_home_offline_notice_pauses_the_inactive_banner(self):
        OFWActivity.objects.update_or_create(
            user=self.user,
            defaults={
                'last_login_at': timezone.now() - timedelta(days=5),
                'last_activity_at': None,
                'days_inactive': 5,
                'is_account_active': False,
                'offline_notice_until': timezone.localdate() + timedelta(days=3),
                'offline_notice_note': 'At sea',
            },
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal'))
        self.assertContains(response, 'Offline notice active')
        self.assertContains(response, 'Warnings paused until')
        self.assertNotContains(response, 'Your account has been inactive')

    def test_profile_shows_agency_account_and_missing_details(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal_profile'))
        self.assertContains(response, 'Pacific Manpower')
        self.assertContains(response, 'My Account')
        self.assertContains(response, reverse('password_reset'))
        self.assertContains(response, 'Add at least one family emergency contact')
        self.assertContains(response, 'Missing:')

    def test_checkins_distinguish_self_and_agency_entries(self):
        CheckIn.objects.create(
            ofw=self.profile, user=self.user, checkin_date=timezone.now(),
            method=CheckIn.Method.APP, condition=CheckIn.Condition.SAFE,
        )
        CheckIn.objects.create(
            ofw=self.profile, user=self.staff,
            checkin_date=timezone.now() - timedelta(days=1),
            method=CheckIn.Method.CALL, condition=CheckIn.Condition.SAFE,
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal_checkins'))
        self.assertContains(response, 'Logged by')
        self.assertContains(response, 'Your agency')
        self.assertContains(response, 'You')

    def test_concerns_show_when_the_agency_opened_them(self):
        opened = Concern.objects.create(
            ofw=self.profile, user=self.user, title='Unpaid salary',
            category=Concern.Category.SALARY, severity=Concern.Severity.HIGH,
            reported_date=timezone.localdate(),
            read_by_management_at=timezone.now(),
        )
        Concern.objects.create(
            ofw=self.profile, user=self.user, title='Passport withheld',
            category=Concern.Category.DOCUMENTS,
            reported_date=timezone.localdate(),
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal_concerns'))
        self.assertContains(response, 'Agency update')
        self.assertContains(response, opened.read_by_management_at.strftime('%b %d'))
        self.assertContains(response, 'Not opened yet')

    def test_contacts_show_the_agency_and_real_local_hotline(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal_contacts'))
        self.assertContains(response, 'My agency')
        self.assertContains(response, 'Pacific Manpower')
        self.assertContains(response, '+971 4 555 0100')
        self.assertContains(response, 'Only you and')
        self.assertContains(response, 'United Arab Emirates police')

    def test_location_page_lists_recent_positions(self):
        LocationTracker.objects.create(
            ofw=self.profile, latitude='25.204800', longitude='55.270800',
            accuracy_meters=12,
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse('ofw:portal_location_sharing'))
        self.assertContains(response, 'Recent shared positions')
        self.assertContains(response, '25.204800')
        self.assertContains(response, 'Only your agency and administrators')

    def test_management_profile_shows_connected_safety_details(self):
        EmergencyContact.objects.create(
            user=self.user, name='Mama Ramos', contact_type='family',
            relationship='Mother', phone='+63 917 000 1111',
        )
        LocationTracker.objects.create(
            ofw=self.profile, latitude='25.204800', longitude='55.270800',
        )
        EmergencyAlert.objects.create(
            ofw=self.profile, title='Welfare check needed',
            message='No activity.', level=EmergencyAlert.Level.WARNING,
        )
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('ofw:profile_detail', args=[self.profile.pk])
        )
        self.assertContains(response, 'Connected Safety Overview')
        self.assertContains(response, 'Emergency Contacts')
        self.assertContains(response, 'Mama Ramos')
        self.assertContains(response, 'Location history')
        self.assertContains(response, '1 open alert')
        self.assertContains(response, reverse('ofw:ofw_location_history', args=[self.profile.pk]))

    def test_management_profile_hides_another_agencys_contacts(self):
        from apps.users.models import Agency

        other = Agency.objects.create(name='Other Agency', slug='other-agency')
        self.profile.agency_org = other
        self.profile.agency = other.name
        self.profile.save(update_fields=['agency_org', 'agency'])
        EmergencyContact.objects.create(
            user=self.user, name='Other Agency Contact', contact_type='family',
            phone='+63 917 000 2222',
        )
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('ofw:profile_detail', args=[self.profile.pk])
        )
        self.assertEqual(response.status_code, 404)


class ManagementConsoleGuardTests(TestCase):
    """P1 guards for console pages, destructive deletes and live locations."""

    def setUp(self):
        from apps.users.models import Agency, AgencyStaff

        self.agency = Agency.objects.create(
            name='Alpha Guard Agency', slug='alpha-guard-agency',
        )
        self.other_agency = Agency.objects.create(
            name='Beta Guard Agency', slug='beta-guard-agency',
        )
        self.staff = User.objects.create_user(
            username='guard_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.staff, agency=self.agency)
        self.ofw_user = User.objects.create_user(
            username='guard_ofw', password='Passw0rd!23',
        )
        self.profile = OFWProfile.objects.create(
            user=self.ofw_user, first_name='Ana', last_name='Reyes',
            country='Qatar', agency_org=self.agency,
        )
        self.orphan = OFWProfile.objects.create(
            first_name='Orphan', last_name='Profile', country='Qatar',
            agency_org=self.agency,
        )
        self.admin = User.objects.create_superuser(
            username='guard_admin', password='Passw0rd!23',
            email='guard_admin@example.com',
        )
        self.safe = SafeLocation.objects.create(
            name='Global Safe Place', country='Qatar',
        )

    def test_ofw_cannot_open_management_pages(self):
        self.client.force_login(self.ofw_user)
        for name in ('profile_list', 'report_list', 'contact_list'):
            with self.subTest(name=name):
                response = self.client.get(reverse(f'ofw:{name}'))
                self.assertRedirects(
                    response, reverse('dashboard'),
                    fetch_redirect_response=False,
                )

    def test_ofw_cannot_read_management_ajax_endpoints(self):
        self.client.force_login(self.ofw_user)
        response = self.client.get(reverse('ofw:profile_list_ajax'))
        self.assertEqual(response.status_code, 403)

    def test_agency_staff_cannot_edit_or_delete_safe_locations(self):
        self.client.force_login(self.staff)
        edit = self.client.post(reverse('ofw:safe_location_save'), {
            'id': self.safe.pk,
            'name': 'Changed by staff',
            'location_type': 'other',
            'country': 'Qatar',
            'is_active': 'on',
        })
        self.assertEqual(edit.status_code, 403)
        delete = self.client.post(
            reverse('ofw:safe_location_delete', args=[self.safe.pk])
        )
        self.assertEqual(delete.status_code, 403)
        self.safe.refresh_from_db()
        self.assertEqual(self.safe.name, 'Global Safe Place')
        self.assertTrue(self.safe.is_active)

    def test_admin_can_edit_safe_locations(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('ofw:safe_location_save'), {
            'id': self.safe.pk,
            'name': 'Admin updated place',
            'location_type': 'hospital',
            'country': 'Qatar',
            'is_active': 'on',
        })
        self.assertEqual(response.status_code, 302)
        self.safe.refresh_from_db()
        self.assertEqual(self.safe.name, 'Admin updated place')
        self.assertTrue(
            AuditLog.objects.filter(model_name='Safe Location').exists()
        )

    def test_agency_staff_cannot_delete_an_ofw_profile(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('ofw:profile_delete_ajax', args=[self.profile.pk])
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(OFWProfile.objects.filter(pk=self.profile.pk).exists())

    def test_admin_can_delete_an_ofw_profile(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('ofw:profile_delete_ajax', args=[self.orphan.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(OFWProfile.objects.filter(pk=self.orphan.pk).exists())

    def test_deactivated_agency_staff_sees_no_live_locations(self):
        LocationTracker.objects.create(
            ofw=self.profile, latitude='25.204800', longitude='55.270800',
        )
        self.agency.is_active = False
        self.agency.save(update_fields=['is_active'])
        self.client.force_login(self.staff)

        live = self.client.get(reverse('ofw:location_tracker_live'))
        self.assertEqual(live.status_code, 200)
        self.assertEqual(live.json()['ofws'], [])

        page = self.client.get(reverse('ofw:location_tracker'))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Ana Reyes')

    def test_inactive_badge_ignores_management_accounts(self):
        OFWActivity.objects.create(
            user=self.admin, is_account_active=False, days_inactive=9,
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.context['inactive_ofw_count'], 0)

        OFWActivity.objects.update_or_create(
            user=self.ofw_user,
            defaults={
                'last_login_at': timezone.now() - timedelta(days=5),
                'last_activity_at': timezone.now() - timedelta(days=5),
            },
        )
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.context['inactive_ofw_count'], 1)

    def test_request_location_rejects_get_and_accepts_post(self):
        self.client.force_login(self.staff)
        url = reverse('ofw:request_ofw_location', args=[self.profile.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.ofw_user,
                title__icontains='checking on you',
            ).exists()
        )

    def test_unlinked_profile_filter(self):
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('ofw:profile_list'), {'account': 'unlinked'}
        )
        self.assertContains(response, 'Orphan')
        self.assertNotContains(response, 'Ana Reyes')

    def test_suggestion_submit_notifies_managers_with_review_link(self):
        self.client.force_login(self.ofw_user)
        response = self.client.post(
            reverse('ofw:portal_suggest_safe_place'), {
                'name': 'New Community Clinic',
                'location_type': 'hospital',
                'country': 'Qatar',
                'city': 'Doha',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                url=reverse('ofw:safe_location_suggestions'),
            ).exists()
        )

    def test_admin_can_assign_agency_on_a_monitoring_report(self):
        form = MonitoringReportForm(data={
            'title': 'Quarterly Report',
            'report_type': 'quarterly',
            'period_start': '2026-01-01',
            'period_end': '2026-03-31',
            'country': 'Qatar',
            'agency': self.agency.pk,
            'status': 'draft',
        }, user=self.admin)
        self.assertTrue(form.is_valid(), form.errors)
        report = form.save()
        self.assertEqual(report.agency, self.agency)

    def test_dashboard_shows_monitoring_reports_kpi(self):
        MonitoringReport.objects.create(
            title='Monthly Report',
            period_start='2026-01-01',
            period_end='2026-01-31',
            agency=self.agency,
        )
        self.client.force_login(self.staff)
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'Monitoring Reports')
        self.assertContains(response, reverse('ofw:report_list'))

    def test_legacy_staff_without_agency_keeps_global_badge(self):
        legacy = User.objects.create_user(
            username='guard_legacy_staff', password='Passw0rd!23',
            is_staff=True,
        )
        OFWActivity.objects.update_or_create(
            user=self.ofw_user,
            defaults={
                'last_login_at': timezone.now() - timedelta(days=5),
                'last_activity_at': timezone.now() - timedelta(days=5),
            },
        )
        self.client.force_login(legacy)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.context['inactive_ofw_count'], 1)


class OFWActivityMiddlewareTests(TestCase):
    """Portal activity must clear stale inactivity flags immediately."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='middleware_ofw', password='Passw0rd!23',
        )
        self.activity, _ = OFWActivity.objects.get_or_create(user=self.user)
        self.activity.is_account_active = False
        self.activity.days_inactive = 7
        self.activity.warning_sent_at = timezone.now()
        self.activity.followup_sent_at = timezone.now()
        self.activity.escalated_to_police_at = timezone.now()
        self.activity.save()

    def test_portal_view_resets_inactivity_flags(self):
        request = RequestFactory().get('/ofw/portal/contacts/')
        request.user = self.user

        OFWActivityMiddleware(lambda request: None).record_activity(request)

        self.activity.refresh_from_db()
        self.assertTrue(self.activity.is_account_active)
        self.assertEqual(self.activity.days_inactive, 0)
        self.assertIsNone(self.activity.warning_sent_at)
        self.assertIsNone(self.activity.followup_sent_at)
        self.assertIsNone(self.activity.escalated_to_police_at)
        self.assertIsNotNone(self.activity.last_activity_at)

    def test_management_pages_are_not_tracked(self):
        staff = User.objects.create_user(
            username='middleware_staff', password='Passw0rd!23', is_staff=True,
        )
        request = RequestFactory().get('/ofw/portal/contacts/')
        request.user = staff

        OFWActivityMiddleware(lambda request: None).record_activity(request)

        self.assertFalse(
            OFWActivity.objects.filter(user=staff).exists()
        )


class PhoneNumberValidationTests(SimpleTestCase):
    """All phone fields share one rule (see apps.core.validators)."""

    def test_common_formats_are_accepted(self):
        for value in (
            '+63 917 000 0001',
            '(02) 8556-7548',
            '0917.123.4567',
            '+41 22 716 32 00',
            '911',
            '1348',
        ):
            with self.subTest(value=value):
                self.assertEqual(validate_phone_number(value), value)

    def test_blank_phone_is_allowed(self):
        self.assertEqual(validate_phone_number(''), '')
        self.assertEqual(validate_phone_number(None), '')

    def test_letters_are_rejected(self):
        with self.assertRaises(ValidationError):
            validate_phone_number('CALL 911')

    def test_plus_must_be_at_the_start(self):
        with self.assertRaises(ValidationError):
            validate_phone_number('63+9171234567')

    def test_multiple_plus_signs_are_rejected(self):
        with self.assertRaises(ValidationError):
            validate_phone_number('+63+9171234567')

    def test_too_few_digits_are_rejected(self):
        with self.assertRaises(ValidationError):
            validate_phone_number('12')

    def test_too_long_is_rejected(self):
        with self.assertRaises(ValidationError):
            validate_phone_number('+63 917 000 0000 12345')

    def test_lists_allow_separators(self):
        value = '+63 2 8556 7548; 911'
        self.assertEqual(
            validate_phone_number(value, max_length=60, allow_lists=True),
            value,
        )

    def test_lists_are_rejected_for_personal_numbers(self):
        with self.assertRaises(ValidationError):
            validate_phone_number('0917 123 4567; 0917 765 4321')


class PhoneNumberFormTests(TestCase):
    """Forms reject invalid numbers before they reach the database."""

    def test_emergency_contact_form_rejects_letters(self):
        form = EmergencyContactForm(
            data={
                'name': 'Bad Hotline',
                'contact_type': 'emergency',
                'phone': 'CALL 911',
            },
            user=None,
        )
        self.assertIn('phone', form.errors)

    def test_family_contact_form_accepts_common_format(self):
        form = FamilyContactForm(
            data={
                'name': 'Mama',
                'relationship': 'Mother',
                'phone': '+63 917 000 0001',
            },
            user=None,
        )
        self.assertNotIn('phone', form.errors)

    def test_portal_profile_form_rejects_letters(self):
        form = OFWPortalProfileForm(
            data={
                'first_name': 'Juan',
                'last_name': 'Dela Cruz',
                'sex': 'male',
                'country': 'Philippines',
                'contact_number': 'CALL ME',
                'passport_number': 'P1234567A',
            },
            user=None,
        )
        self.assertIn('contact_number', form.errors)

    def test_agency_form_rejects_letters(self):
        form = AgencyForm(data={'name': 'Bad Agency', 'phone': 'CALL US'})
        self.assertIn('phone', form.errors)

    def test_safe_location_suggestion_accepts_list(self):
        form = SafeLocationSuggestionForm(
            data={
                'name': 'Test Police Post',
                'location_type': 'police_station',
                'country': 'Philippines',
                'phone': '+63 2 8556 7548; 911',
            },
            user=None,
        )
        self.assertNotIn('phone', form.errors)


class PhoneNumberViewTests(TestCase):
    """Manual POST endpoints apply the same rule as the forms."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='phoneadmin',
            email='phoneadmin@example.com',
            password='Passw0rd!23',
        )

    def test_safe_location_save_rejects_letters(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('ofw:safe_location_save'), {
            'name': 'Bad Phone Post',
            'location_type': 'police_station',
            'country': 'Philippines',
            'phone': 'CALL 911',
            'is_active': 'on',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(SafeLocation.objects.filter(name='Bad Phone Post').exists())

    def test_safe_location_save_accepts_valid_number(self):
        self.client.force_login(self.admin)
        self.client.post(reverse('ofw:safe_location_save'), {
            'name': 'Good Phone Post',
            'location_type': 'police_station',
            'country': 'Philippines',
            'phone': '+63 2 8556 7548; 911',
            'is_active': 'on',
        })
        self.assertTrue(SafeLocation.objects.filter(name='Good Phone Post').exists())


