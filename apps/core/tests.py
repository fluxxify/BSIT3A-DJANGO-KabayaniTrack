import os
import shutil
import sqlite3
import tempfile
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from apps.ofw.models import Concern, ConcernProof, Notification, OFWProfile


TEMP_MEDIA_DIR = tempfile.mkdtemp(prefix='kabayani_core_media_')


class MediaServingTests(TestCase):
    """Media is served with range support so browsers can play videos."""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA_DIR, ignore_errors=True)

    def setUp(self):
        self.video_path = os.path.join(TEMP_MEDIA_DIR, 'proof.mp4')
        with open(self.video_path, 'wb') as handle:
            handle.write(b'0123456789')
        self.user = get_user_model().objects.create_user(
            username='media_owner', password='Passw0rd!23'
        )
        self.profile = OFWProfile.objects.create(
            user=self.user, first_name='Ana', last_name='Reyes', country='Qatar'
        )
        concern = Concern.objects.create(
            ofw=self.profile, user=self.user, title='Test concern',
            reported_date='2026-01-01',
        )
        ConcernProof.objects.create(concern=concern, file='proof.mp4')
        self.client.force_login(self.user)

    def test_anonymous_user_cannot_access_upload(self):
        self.client.logout()
        response = self.client.get(reverse('media', args=['proof.mp4']))
        self.assertEqual(response.status_code, 302)

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_full_request_returns_whole_file(self):
        response = self.client.get(reverse('media', args=['proof.mp4']))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Accept-Ranges'], 'bytes')
        self.assertEqual(response['Content-Length'], '10')
        self.assertEqual(b''.join(response.streaming_content), b'0123456789')

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_range_request_returns_partial_content(self):
        response = self.client.get(
            reverse('media', args=['proof.mp4']),
            headers={'range': 'bytes=2-5'},
        )

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response['Content-Range'], 'bytes 2-5/10')
        self.assertEqual(response['Content-Length'], '4')
        self.assertEqual(response['Accept-Ranges'], 'bytes')
        self.assertEqual(b''.join(response.streaming_content), b'2345')

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_suffix_range_request_returns_tail(self):
        response = self.client.get(
            reverse('media', args=['proof.mp4']),
            headers={'range': 'bytes=-3'},
        )

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response['Content-Range'], 'bytes 7-9/10')
        self.assertEqual(b''.join(response.streaming_content), b'789')

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_range_beyond_file_returns_416(self):
        response = self.client.get(
            reverse('media', args=['proof.mp4']),
            headers={'range': 'bytes=50-60'},
        )

        self.assertEqual(response.status_code, 416)
        self.assertEqual(response['Content-Range'], 'bytes */10')

    def _add_proof(self, name):
        with open(os.path.join(TEMP_MEDIA_DIR, name), 'wb') as handle:
            handle.write(b'<script>alert(1)</script>')
        concern = Concern.objects.create(
            ofw=self.profile, user=self.user, title='Uploaded file',
            reported_date='2026-01-02',
        )
        ConcernProof.objects.create(concern=concern, file=name)

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_media_responses_are_nosniff(self):
        response = self.client.get(reverse('media', args=['proof.mp4']))
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        b''.join(response.streaming_content)

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_media_serves_video_inline(self):
        response = self.client.get(reverse('media', args=['proof.mp4']))
        self.assertTrue(response['Content-Disposition'].startswith('inline;'))
        self.assertEqual(response['Content-Type'], 'video/mp4')
        b''.join(response.streaming_content)

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_html_upload_is_forced_as_attachment(self):
        self._add_proof('evil.html')
        response = self.client.get(reverse('media', args=['evil.html']))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response['Content-Disposition'].startswith('attachment;')
        )
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        b''.join(response.streaming_content)

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_svg_upload_is_forced_as_attachment(self):
        self._add_proof('evil.svg')
        response = self.client.get(reverse('media', args=['evil.svg']))
        self.assertTrue(
            response['Content-Disposition'].startswith('attachment;')
        )
        b''.join(response.streaming_content)

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_missing_file_returns_404(self):
        response = self.client.get(reverse('media', args=['nope.mp4']))

        self.assertEqual(response.status_code, 404)

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_path_traversal_is_blocked(self):
        response = self.client.get(reverse('media', args=['../secret.txt']))

        self.assertEqual(response.status_code, 404)

    @override_settings(MEDIA_ROOT=TEMP_MEDIA_DIR)
    def test_user_cannot_read_another_users_upload(self):
        other_file = os.path.join(TEMP_MEDIA_DIR, 'other-proof.mp4')
        with open(other_file, 'wb') as handle:
            handle.write(b'private')
        other = get_user_model().objects.create_user(
            username='media_other', password='Passw0rd!23'
        )
        other_profile = OFWProfile.objects.create(
            user=other, first_name='Ben', last_name='Cruz', country='Qatar'
        )
        other_concern = Concern.objects.create(
            ofw=other_profile, user=other, title='Private concern',
            reported_date='2026-01-01',
        )
        ConcernProof.objects.create(concern=other_concern, file='other-proof.mp4')

        response = self.client.get(reverse('media', args=['other-proof.mp4']))
        self.assertEqual(response.status_code, 404)


class HomeViewTests(TestCase):
    def test_home_renders_for_authenticated_user(self):
        user = get_user_model().objects.create_user(
            username='admin', password='secret1234', is_staff=True
        )

        self.client.force_login(user)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'home.html')
        self.assertContains(response, 'dh-dashboard-hero')

    def test_home_requires_login(self):
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 302)


class LoginThrottleTests(TestCase):
    def test_failed_attempts_lock_username_and_ip_across_sessions(self):
        user = get_user_model().objects.create_user(
            username='throttle_user', password='Passw0rd!23'
        )
        for _ in range(5):
            self.client.post(reverse('login'), {
                'username': 'throttle_user', 'password': 'wrong-password',
            })

        self.client.cookies.clear()
        response = self.client.post(reverse('login'), {
            'username': user.username, 'password': 'Passw0rd!23',
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_successful_login_clears_failed_attempt_counter(self):
        from apps.core.models import LoginAttempt
        from apps.core.views import _lock_key

        user = get_user_model().objects.create_user(
            username='throttle_success', password='Passw0rd!23'
        )
        key = _lock_key(self.client.post(reverse('login'), {
            'username': user.username, 'password': 'wrong-password',
        }).wsgi_request, user.username)
        self.client.post(reverse('login'), {
            'username': user.username, 'password': 'Passw0rd!23',
        })

        self.assertFalse(LoginAttempt.objects.filter(key=key).exists())


class OFWRegistrationTests(TestCase):
    def test_registration_creates_profile_and_redirects_to_portal(self):
        response = self.client.post(reverse('register'), {
            'username': 'newofw',
            'first_name': 'Nico',
            'last_name': 'Cruz',
            'email': 'nico@example.com',
            'password': 'Str0ngPassw0rd!',
            'confirm_password': 'Str0ngPassw0rd!',
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('ofw:portal'))

        user = get_user_model().objects.get(username='newofw')
        self.assertTrue(user.ofw_profiles.exists())
        self.assertTrue(user.groups.filter(name='OFW').exists())

    def test_registration_notifies_managers_and_links_profile(self):
        staff = get_user_model().objects.create_user(
            username='registration_manager',
            password='Str0ngPassw0rd!',
            is_staff=True,
        )

        response = self.client.post(reverse('register'), {
            'username': 'phoneofw',
            'first_name': 'Maria',
            'last_name': 'Santos',
            'email': 'maria@example.com',
            'password': 'Str0ngPassw0rd!',
            'confirm_password': 'Str0ngPassw0rd!',
        })

        self.assertEqual(response.status_code, 302)
        profile = OFWProfile.objects.get(user__username='phoneofw')
        self.assertEqual(profile.country, '')

        notification = Notification.objects.get(
            recipient=staff,
            title__startswith='New OFW registered',
        )
        self.assertEqual(notification.level, Notification.Level.SUCCESS)
        self.assertEqual(
            notification.url,
            reverse('ofw:profile_detail', args=[profile.pk]),
        )
        self.assertIn('phoneofw', notification.message)
        self.assertIn('not set', notification.message)

    def test_registration_sends_welcome_notification(self):
        response = self.client.post(reverse('register'), {
            'username': 'welcomeofw',
            'first_name': 'Ana',
            'last_name': 'Reyes',
            'email': 'ana@example.com',
            'password': 'Str0ngPassw0rd!',
            'confirm_password': 'Str0ngPassw0rd!',
        })

        self.assertEqual(response.status_code, 302)
        user = get_user_model().objects.get(username='welcomeofw')
        notification = Notification.objects.get(
            recipient=user,
            title='Welcome to KabayaniTrack',
        )
        self.assertEqual(notification.url, reverse('ofw:portal_profile'))
        self.assertEqual(notification.level, Notification.Level.INFO)

    def test_new_registration_appears_on_management_dashboard(self):
        staff = get_user_model().objects.create_user(
            username='dashboard_manager',
            password='Str0ngPassw0rd!',
            is_staff=True,
        )
        ofw = get_user_model().objects.create_user(
            username='dashboardofw',
            password='Str0ngPassw0rd!',
        )
        OFWProfile.objects.create(
            user=ofw,
            first_name='Maria',
            last_name='Santos',
            country='',
        )

        self.client.force_login(staff)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Recent OFW Registrations')
        self.assertContains(response, 'Maria Santos')
        self.assertContains(response, 'dashboardofw')
        self.assertContains(response, 'Not set')

    def test_new_registration_appears_in_django_admin(self):
        admin_user = get_user_model().objects.create_superuser(
            username='registration_admin',
            email='admin@example.com',
            password='Str0ngPassw0rd!',
        )
        ofw = get_user_model().objects.create_user(
            username='adminvisibleofw',
            password='Str0ngPassw0rd!',
        )
        OFWProfile.objects.create(
            user=ofw,
            first_name='Maria',
            last_name='Santos',
            country='',
        )

        self.client.force_login(admin_user)
        response = self.client.get(reverse('admin:kabayan_ofwprofile_changelist'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Santos')
        self.assertContains(response, 'adminvisibleofw')

    def test_ofw_is_redirected_from_dashboard_to_portal(self):
        user = get_user_model().objects.create_user(
            username='ofwlogin', password='Str0ngPassw0rd!'
        )
        self.client.force_login(user)

        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('ofw:portal'))

    def test_ofw_login_redirects_to_portal(self):
        get_user_model().objects.create_user(
            username='ofwlogin2', password='Str0ngPassw0rd!'
        )

        response = self.client.post(reverse('login'), {
            'username': 'ofwlogin2',
            'password': 'Str0ngPassw0rd!',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('ofw:portal'))


class LoginRoutingTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='boss', email='boss@example.com', password='Str0ngPassw0rd!'
        )
        self.staff = get_user_model().objects.create_user(
            username='crew', password='Str0ngPassw0rd!', is_staff=True
        )
        self.ofw = get_user_model().objects.create_user(
            username='biboy', password='Str0ngPassw0rd!'
        )

    def test_each_role_logs_in_without_account_type(self):
        for username, redirect_name in (
            ('boss', 'dashboard'),
            ('crew', 'dashboard'),
            ('biboy', 'ofw:portal'),
        ):
            response = self.client.post(reverse('login'), {
                'username': username,
                'password': 'Str0ngPassw0rd!',
            })
            self.assertEqual(response.status_code, 302, username)
            self.assertEqual(response.url, reverse(redirect_name))
            self.client.logout()


class AccessibilityTests(TestCase):
    """Keyboard and screen-reader friendly markup on key pages."""

    def setUp(self):
        self.staff = get_user_model().objects.create_user(
            username='a11ystaff', password='Str0ngPassw0rd!', is_staff=True
        )

    def test_skip_link_and_main_landmark_on_app_pages(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="skip-link" href="#main-content"')
        self.assertContains(response, 'id="main-content"')
        self.assertContains(response, '<main class="page-body"')

    def test_sidebar_has_navigation_landmark_and_logout_label(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'role="navigation" aria-label="Main navigation"')
        self.assertContains(response, 'aria-label="Log out"')

    def test_login_form_labels_are_associated(self):
        response = self.client.get(reverse('login'))
        for field in ('id_username', 'id_password'):
            with self.subTest(field=field):
                self.assertContains(response, f'for="{field}"')
                self.assertContains(response, f'id="{field}"')

    def test_register_form_labels_are_associated(self):
        response = self.client.get(reverse('register'))
        self.assertEqual(response.status_code, 200)
        for field in (
            'id_first_name', 'id_last_name', 'id_username',
            'id_email', 'password', 'confirm_password',
        ):
            with self.subTest(field=field):
                self.assertContains(response, f'for="{field}"')
                self.assertContains(response, f'id="{field}"')


class ManagementSidebarTests(TestCase):
    """Administrators see account/directory links; staff only sees OFW monitoring."""

    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='sideadmin', email='sideadmin@example.com', password='Str0ngPassw0rd!'
        )
        self.staff = get_user_model().objects.create_user(
            username='sidestaff', password='Str0ngPassw0rd!', is_staff=True
        )

    def test_admin_sidebar_shows_users_and_reports(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, reverse('users:user_list'))
        self.assertContains(response, reverse('ofw:report_list'))
        self.assertContains(response, reverse('ofw:safe_locations'))
        self.assertContains(response, reverse('ofw:safe_location_suggestions'))

    def test_staff_sidebar_hides_users(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, reverse('ofw:profile_list'))
        self.assertContains(response, reverse('ofw:concern_list'))
        self.assertContains(response, reverse('ofw:report_list'))
        # Match the exact href: /users/security/ also starts with /users/.
        self.assertNotContains(response, 'href="%s"' % reverse('users:user_list'))

    def test_staff_sees_staff_role_label(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('dashboard'))
        self.assertContains(response, 'Staff')
        self.assertNotContains(response, 'Administrator')



class AuthMessageTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user(
            username='msgstaff', password='Str0ngPassw0rd!', is_staff=True
        )

    def test_successful_login_shows_success_message(self):
        response = self.client.post(
            reverse('login'),
            {'username': 'msgstaff', 'password': 'Str0ngPassw0rd!'},
            follow=True,
        )
        self.assertContains(response, 'Logged in successfully.')

    def test_logout_shows_confirmation_and_success_message(self):
        self.client.force_login(self.staff)
        dashboard = self.client.get(reverse('dashboard'))
        self.assertContains(
            dashboard, 'Are you sure you want to log out?'
        )

        # Logout must be a CSRF-protected POST, not a followable GET link.
        self.assertEqual(self.client.get(reverse('logout')).status_code, 405)
        response = self.client.post(reverse('logout'), follow=True)
        self.assertContains(response, 'Logged out successfully.')
        self.assertContains(response, 'Sign in to start your session')
        self.assertContains(response, 'dh-auth-bg')

    def test_favicon_redirects_to_the_logo(self):
        response = self.client.get('/favicon.ico')
        self.assertEqual(response.status_code, 301)
        self.assertEqual(
            response['Location'], '/static/img/kabayanitrack-logo.svg'
        )


class PasswordResetTests(TestCase):
    """Password reset works with a real mail backend and in local dev."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='resetuser',
            email='reset@example.com',
            password='OldPassw0rd!',
        )

    def _post_email(self, email='reset@example.com'):
        return self.client.post(reverse('password_reset'), {'email': email})

    def test_get_renders_request_form(self):
        response = self.client.get(reverse('password_reset'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Forgot password?')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'
    )
    def test_existing_email_sends_reset_link(self):
        response = self._post_email()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('reset@example.com', mail.outbox[0].to)
        self.assertIn('/reset/', mail.outbox[0].body)
        # The link is emailed, not rendered on the page.
        self.assertNotContains(response, '/reset/')
        self.assertContains(response, 'Check your email')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'
    )
    def test_unknown_email_looks_the_same_and_sends_nothing(self):
        response = self._post_email('nobody@example.com')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(response, 'Check your email')
        self.assertNotContains(response, '/reset/')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend',
        DEBUG=False,
    )
    def test_console_backend_hides_link_in_production(self):
        """A reset link must never be rendered on a public page."""
        response = self._post_email()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '/reset/')
        self.assertContains(response, 'Check your email')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend',
        DEBUG=True,
    )
    def test_console_backend_shows_link_in_local_development(self):
        response = self._post_email()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/reset/')
        self.assertContains(response, 'Reset your password')

    def test_unusable_password_gets_no_link(self):
        self.user.set_unusable_password()
        self.user.save(update_fields=['password'])

        response = self._post_email()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '/reset/')

    def test_reset_link_sets_new_password(self):
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        token = default_token_generator.make_token(self.user)
        url = reverse('password_reset_confirm', kwargs={
            'uidb64': uid, 'token': token,
        })

        # Django validates the token on GET and redirects to the "set-password"
        # URL that keeps the token in the session.
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        set_password_url = response.url

        response = self.client.post(set_password_url, {
            'new_password1': 'BrandNewPassw0rd!',
            'new_password2': 'BrandNewPassw0rd!',
        })

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('BrandNewPassw0rd!'))


class BackupCommandTests(TransactionTestCase):
    """A backup must be a complete, readable copy of the live database."""

    def test_backup_is_complete_and_passes_integrity_check(self):
        user_model = get_user_model()
        user_model.objects.create_user(username='backup-check', password='x')

        with tempfile.TemporaryDirectory() as tmp:
            call_command('backup_db', output_dir=tmp, stdout=StringIO())
            files = sorted(Path(tmp).glob('db.backup-*.sqlite3'))
            self.assertEqual(len(files), 1)

            connection = sqlite3.connect(files[0])
            try:
                integrity = connection.execute('PRAGMA integrity_check').fetchone()[0]
                copied_users = connection.execute(
                    'SELECT COUNT(*) FROM auth_user'
                ).fetchone()[0]
            finally:
                connection.close()

        self.assertEqual(integrity, 'ok')
        self.assertEqual(copied_users, user_model.objects.count())
        self.assertGreaterEqual(copied_users, 1)

    def test_keep_leaves_ad_hoc_backups_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            ad_hoc = Path(tmp) / 'db.backup-2026-11-08.sqlite3'
            ad_hoc.write_bytes(b'older manual backup')
            for name in ('db.backup-20260101-000000.sqlite3',
                         'db.backup-20260102-000000.sqlite3'):
                (Path(tmp) / name).write_bytes(b'old copy')

            call_command('backup_db', output_dir=tmp, keep=1, stdout=StringIO())

            remaining = sorted(p.name for p in Path(tmp).glob('db.backup-*.sqlite3'))
            self.assertIn('db.backup-2026-11-08.sqlite3', remaining)
            mine = [name for name in remaining if name != 'db.backup-2026-11-08.sqlite3']
            self.assertEqual(len(mine), 1)
