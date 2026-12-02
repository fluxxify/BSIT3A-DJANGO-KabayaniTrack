from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

User = get_user_model()


class UserManagementAccessTests(TestCase):
    """Only administrators may manage accounts; staff is blocked."""

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='rootadmin', email='rootadmin@example.com', password='Passw0rd!23'
        )
        self.staff = User.objects.create_user(
            username='staffmember', password='Passw0rd!23', is_staff=True
        )
        self.ofw = User.objects.create_user(
            username='plainofw', password='Passw0rd!23'
        )

    def test_admin_can_reach_user_list_page(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('users:user_list'))
        self.assertEqual(response.status_code, 200)

    def test_staff_is_redirected_from_user_list_page(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('users:user_list'))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse('dashboard')))

    def test_ofw_is_redirected_from_user_list_page(self):
        self.client.force_login(self.ofw)
        response = self.client.get(reverse('users:user_list'))
        self.assertEqual(response.status_code, 302)

    def test_staff_cannot_reach_user_ajax_endpoints(self):
        self.client.force_login(self.staff)
        self.assertEqual(
            self.client.get(reverse('users:user_get_ajax', args=[self.ofw.pk])).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                reverse('users:user_delete_ajax', args=[self.ofw.pk])
            ).status_code,
            302,
        )
        self.assertTrue(User.objects.filter(pk=self.ofw.pk).exists())

    def test_admin_can_view_regular_user(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('users:user_get_ajax', args=[self.ofw.pk]))
        self.assertEqual(response.status_code, 200)

    def test_admin_can_view_superuser(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('users:user_get_ajax', args=[self.admin.pk]))
        self.assertEqual(response.status_code, 200)

    def test_admin_cannot_delete_self(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('users:user_delete_ajax', args=[self.admin.pk])
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

    def test_admin_can_change_user_password(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('users:user_save_ajax'), {
            'id': self.ofw.pk,
            'username': self.ofw.username,
            'first_name': self.ofw.first_name,
            'last_name': self.ofw.last_name,
            'email': self.ofw.email,
            'password': 'NewPassw0rd!23',
            'is_active': 'true',
            'is_staff': 'false',
        })
        self.assertEqual(response.status_code, 200)
        self.ofw.refresh_from_db()
        self.assertTrue(self.ofw.check_password('NewPassw0rd!23'))
        self.assertFalse(self.ofw.check_password('Passw0rd!23'))


class AgencyWorkspaceTests(TestCase):
    """Agency links, registration assignment and scoped dashboards."""

    def setUp(self):
        from apps.ofw.models import OFWProfile
        from apps.users.models import Agency, AgencyStaff

        cache.clear()
        self.Agency = Agency
        self.AgencyStaff = AgencyStaff
        self.OFWProfile = OFWProfile

        self.agency_a = Agency.objects.create(name='Alpha Agency', slug='alpha')
        self.agency_b = Agency.objects.create(name='Beta Agency', slug='beta')

        self.staff_a = User.objects.create_user(
            username='alpha_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.staff_a, agency=self.agency_a)

        self.ofw_a = self.OFWProfile.objects.create(
            first_name='Ana', last_name='Alpha', agency_org=self.agency_a,
        )
        self.ofw_b = self.OFWProfile.objects.create(
            first_name='Ben', last_name='Beta', agency_org=self.agency_b,
        )

    def test_landing_page_shows_agency_and_portal_links(self):
        response = self.client.get(
            reverse('agency_landing', args=[self.agency_a.slug])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.agency_a.name)
        self.assertContains(response, 'dh-auth-bg')
        self.assertContains(
            response, reverse('agency_register', args=[self.agency_a.slug])
        )

    def test_registration_through_agency_link_assigns_agency(self):
        response = self.client.post(
            reverse('agency_register', args=[self.agency_a.slug]),
            {
                'username': 'agency_new_ofw',
                'first_name': 'Nico',
                'last_name': 'Cruz',
                'email': 'agency_new_ofw@example.com',
                'password': 'Str0ngPassw0rd!',
                'confirm_password': 'Str0ngPassw0rd!',
            },
        )

        self.assertEqual(response.status_code, 302)
        profile = self.OFWProfile.objects.get(
            user__username='agency_new_ofw',
        )
        self.assertEqual(profile.agency_org, self.agency_a)
        self.assertEqual(profile.agency, self.agency_a.name)

    def test_generic_registration_lists_active_agencies(self):
        response = self.client.get(reverse('register'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Agency / Partner Office')
        self.assertContains(response, self.agency_a.name)

    def test_generic_registration_can_choose_an_agency(self):
        response = self.client.post(
            reverse('register'),
            {
                'username': 'public_new_ofw',
                'first_name': 'Mia',
                'last_name': 'Lopez',
                'email': 'public_new_ofw@example.com',
                'password': 'Str0ngPassw0rd!',
                'confirm_password': 'Str0ngPassw0rd!',
                'agency': str(self.agency_a.pk),
            },
        )

        self.assertEqual(response.status_code, 302)
        profile = self.OFWProfile.objects.get(user__username='public_new_ofw')
        self.assertEqual(profile.agency_org, self.agency_a)
        self.assertEqual(profile.agency, self.agency_a.name)

    def test_generic_registration_requires_an_agency(self):
        response = self.client.post(
            reverse('register'),
            {
                'username': 'independent_ofw',
                'first_name': 'Noel',
                'last_name': 'Reyes',
                'email': 'independent_ofw@example.com',
                'password': 'Str0ngPassw0rd!',
                'confirm_password': 'Str0ngPassw0rd!',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, 'Please select your agency or partner office.'
        )
        self.assertFalse(
            self.OFWProfile.objects.filter(
                user__username='independent_ofw'
            ).exists()
        )

    def test_generic_registration_allowed_when_no_agencies_exist(self):
        self.Agency.objects.update(is_active=False)

        response = self.client.post(
            reverse('register'),
            {
                'username': 'independent_ofw',
                'first_name': 'Noel',
                'last_name': 'Reyes',
                'email': 'independent_ofw@example.com',
                'password': 'Str0ngPassw0rd!',
                'confirm_password': 'Str0ngPassw0rd!',
            },
        )

        self.assertEqual(response.status_code, 302)
        profile = self.OFWProfile.objects.get(user__username='independent_ofw')
        self.assertIsNone(profile.agency_org)

    def test_generic_registration_rejects_inactive_agency(self):
        self.agency_a.is_active = False
        self.agency_a.save(update_fields=['is_active'])

        response = self.client.post(
            reverse('register'),
            {
                'username': 'inactive_agency_ofw',
                'first_name': 'Rina',
                'last_name': 'Cruz',
                'email': 'inactive_agency_ofw@example.com',
                'password': 'Str0ngPassw0rd!',
                'confirm_password': 'Str0ngPassw0rd!',
                'agency': str(self.agency_a.pk),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Choose a valid agency')
        self.assertFalse(
            self.OFWProfile.objects.filter(
                user__username='inactive_agency_ofw'
            ).exists()
        )

    def test_dashboard_only_counts_own_agency_ofws(self):
        self.client.force_login(self.staff_a)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['stats']['kpi']['ofw_total'], 1)
        self.assertContains(response, 'Alpha Agency')

    def test_agency_staff_contact_is_visible_and_deletable(self):
        from apps.ofw.models import EmergencyContact

        self.client.force_login(self.staff_a)
        create = self.client.post(reverse('ofw:contact_save_ajax'), {
            'name': 'Alpha Hotline',
            'contact_type': 'owwa',
            'phone': '09170000000',
        })

        self.assertEqual(create.status_code, 200)
        contact = EmergencyContact.objects.get(name='Alpha Hotline')
        self.assertIsNone(contact.user_id)

        listing = self.client.get(
            reverse('ofw:contact_list_ajax'), {'q': 'Alpha'}
        )
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()['total'], 1)

        delete = self.client.post(
            reverse('ofw:contact_delete_ajax', args=[contact.pk])
        )
        self.assertEqual(delete.status_code, 200)
        self.assertFalse(EmergencyContact.objects.filter(pk=contact.pk).exists())

    def test_agency_staff_cannot_open_other_agency_ofw(self):
        self.client.force_login(self.staff_a)

        allowed = self.client.get(
            reverse('ofw:profile_detail', args=[self.ofw_a.pk])
        )
        blocked = self.client.get(
            reverse('ofw:profile_detail', args=[self.ofw_b.pk])
        )

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(blocked.status_code, 404)

    def test_superuser_still_sees_every_agency(self):
        admin = User.objects.create_superuser(
            username='agency_root', email='root@example.com',
            password='Passw0rd!23',
        )
        self.client.force_login(admin)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['stats']['kpi']['ofw_total'], 2)

    def test_agency_staff_cannot_acknowledge_or_escalate_other_agency_alert(self):
        from apps.ofw.models import EmergencyAlert

        alert = EmergencyAlert.objects.create(
            ofw=self.ofw_b, title='Private agency alert'
        )
        self.client.force_login(self.staff_a)

        acknowledge = self.client.post(
            reverse('ofw:acknowledge_alert', args=[alert.pk])
        )
        escalate = self.client.post(
            reverse('ofw:escalate_to_police', args=[alert.pk])
        )

        self.assertEqual(acknowledge.status_code, 404)
        self.assertEqual(escalate.status_code, 404)
        alert.refresh_from_db()
        self.assertEqual(alert.status, EmergencyAlert.Status.OPEN)

    def test_agency_staff_cannot_submit_other_agency_police_report(self):
        from apps.ofw.models import PoliceReport

        report = PoliceReport.objects.create(
            ofw=self.ofw_b, title='Private report', reported_by=self.staff_a,
        )
        self.client.force_login(self.staff_a)
        response = self.client.post(
            reverse('ofw:police_report_submit', args=[report.pk]),
            {'police_station': 'Station', 'police_contact': '123'},
        )

        self.assertEqual(response.status_code, 404)
        report.refresh_from_db()
        self.assertEqual(report.status, PoliceReport.Status.DRAFT)

    def test_ofw_cannot_disable_safe_location(self):
        from apps.ofw.models import SafeLocation

        location = SafeLocation.objects.create(name='Test location', country='Qatar')
        ofw_user = User.objects.create_user(username='ordinary_ofw')
        self.client.force_login(ofw_user)
        response = self.client.post(
            reverse('ofw:safe_location_delete', args=[location.pk])
        )

        self.assertEqual(response.status_code, 403)
        location.refresh_from_db()
        self.assertTrue(location.is_active)


class AgencyManagementTests(TestCase):
    """Administrator-only agency list, detail, create, edit and status pages."""

    def setUp(self):
        from apps.ofw.models import OFWProfile
        from apps.users.models import Agency, AgencyStaff

        self.Agency = Agency
        self.AgencyStaff = AgencyStaff

        self.admin = User.objects.create_superuser(
            username='agency_admin', email='admin@example.com', password='Passw0rd!23'
        )
        self.alpha = Agency.objects.create(
            name='Alpha Agency', slug='alpha', category='Employment agency',
            address='1 Alpha Street', phone='09170000001',
        )
        self.beta = Agency.objects.create(
            name='Beta Agency', slug='beta', category='Employment agency',
        )
        self.alpha_staff = User.objects.create_user(
            username='alpha_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.alpha_staff, agency=self.alpha)
        self.beta_staff = User.objects.create_user(
            username='beta_staff', password='Passw0rd!23', is_staff=True,
        )
        AgencyStaff.objects.create(user=self.beta_staff, agency=self.beta)

        OFWProfile.objects.create(
            first_name='Ana', last_name='Alpha', agency_org=self.alpha,
        )
        OFWProfile.objects.create(
            first_name='Ben', last_name='Beta', agency_org=self.beta,
        )

    def test_agency_page_has_status_tabs(self):
        self.beta.is_active = False
        self.beta.save(update_fields=['is_active'])
        self.client.force_login(self.admin)
        response = self.client.get(reverse('users:agency_list'))

        tabs = {tab['value']: tab for tab in response.context['status_tabs']}
        self.assertEqual(tabs['']['count'], 2)
        self.assertEqual(tabs['active']['count'], 1)
        self.assertEqual(tabs['inactive']['count'], 1)
        self.assertTrue(tabs['']['active'])

        inactive = self.client.get(
            reverse('users:agency_list'), {'status': 'inactive'}
        )
        self.assertContains(inactive, 'Beta Agency')
        self.assertNotContains(inactive, 'Alpha Agency')

    def test_admin_can_list_agencies_with_counts(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('users:agency_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Alpha Agency')
        self.assertContains(response, 'Beta Agency')
        rows = {agency.name: agency for agency in response.context['page_obj']}
        self.assertEqual(rows['Alpha Agency'].ofw_count, 1)
        self.assertEqual(rows['Alpha Agency'].staff_count, 1)
        self.assertEqual(rows['Alpha Agency'].active_staff_count, 1)

    def test_agency_staff_is_redirected_from_global_agency_pages(self):
        self.client.force_login(self.alpha_staff)

        self.assertEqual(
            self.client.get(reverse('users:agency_list')).status_code, 302
        )
        self.assertEqual(
            self.client.get(
                reverse('users:agency_detail', args=[self.beta.pk])
            ).status_code,
            302,
        )

    def test_admin_can_create_agency_and_audit_entry(self):
        from apps.ofw.models import AuditLog

        self.client.force_login(self.admin)
        response = self.client.post(reverse('users:agency_save_ajax'), {
            'name': 'Gamma Manpower',
            'slug': '',
            'category': 'Employment agency',
            'address': '3 Gamma Street',
            'phone': '09170000003',
            'email': 'gamma@example.com',
            'is_active': 'true',
        })

        self.assertEqual(response.status_code, 200)
        agency = self.Agency.objects.get(name='Gamma Manpower')
        self.assertEqual(agency.slug, 'gamma-manpower')
        self.assertTrue(
            AuditLog.objects.filter(
                model_name='Agency', action=AuditLog.Action.CREATE,
                object_repr='Gamma Manpower',
            ).exists()
        )

    def test_duplicate_agency_name_and_slug_are_rejected(self):
        self.client.force_login(self.admin)

        duplicate_name = self.client.post(reverse('users:agency_save_ajax'), {
            'name': 'Alpha Agency',
            'slug': 'alpha-two',
            'is_active': 'true',
        })
        duplicate_slug = self.client.post(reverse('users:agency_save_ajax'), {
            'name': 'Gamma Agency',
            'slug': 'alpha',
            'is_active': 'true',
        })

        self.assertEqual(duplicate_name.status_code, 400)
        self.assertEqual(duplicate_slug.status_code, 400)
        self.assertFalse(self.Agency.objects.filter(name='Gamma Agency').exists())

    def test_admin_can_edit_and_deactivate_agency(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('users:agency_save_ajax'), {
            'id': self.alpha.pk,
            'name': 'Alpha Agency Updated',
            'slug': 'alpha',
            'category': 'Employment agency',
            'is_active': 'true',
        })
        self.assertEqual(response.status_code, 200)
        self.alpha.refresh_from_db()
        self.assertEqual(self.alpha.name, 'Alpha Agency Updated')

        toggle = self.client.post(
            reverse('users:agency_toggle_ajax', args=[self.alpha.pk])
        )
        self.assertEqual(toggle.status_code, 200)
        self.alpha.refresh_from_db()
        self.assertFalse(self.alpha.is_active)

    def test_agency_detail_shows_assigned_users_and_ofws(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse('users:agency_detail', args=[self.alpha.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Alpha Agency')
        self.assertContains(response, 'alpha_staff')
        self.assertContains(response, 'Ana Alpha')
        self.assertNotContains(response, 'beta_staff')
        self.assertNotContains(response, 'Ben Beta')
        self.assertEqual(response.context['staff_count'], 1)
        self.assertEqual(response.context['ofw_count'], 1)

    def test_agency_save_requires_admin(self):
        self.client.force_login(self.alpha_staff)
        response = self.client.post(reverse('users:agency_save_ajax'), {
            'name': 'Blocked Agency',
            'slug': 'blocked',
            'is_active': 'true',
        })

        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.Agency.objects.filter(name='Blocked Agency').exists())


class AgencyUserManagementTests(TestCase):
    """Agency assignment, filters and account safety on the Users page."""

    def setUp(self):
        from apps.ofw.models import OFWProfile
        from apps.users.models import Agency, AgencyStaff

        self.Agency = Agency
        self.AgencyStaff = AgencyStaff
        self.OFWProfile = OFWProfile

        self.admin = User.objects.create_superuser(
            username='users_admin', email='admin@example.com', password='Passw0rd!23'
        )
        self.alpha = Agency.objects.create(name='Alpha Agency', slug='alpha')
        self.beta = Agency.objects.create(name='Beta Agency', slug='beta')

        self.alpha_staff = User.objects.create_user(
            username='alpha_user', password='Passw0rd!23', is_staff=True,
            first_name='Alice', last_name='Alpha',
        )
        AgencyStaff.objects.create(user=self.alpha_staff, agency=self.alpha)

        self.beta_staff = User.objects.create_user(
            username='beta_user', password='Passw0rd!23', is_staff=True,
            first_name='Bob', last_name='Beta',
        )
        AgencyStaff.objects.create(user=self.beta_staff, agency=self.beta)

        self.ofw_user = User.objects.create_user(
            username='ofw_user', password='Passw0rd!23',
            first_name='Oscar', last_name='Worker',
        )
        OFWProfile.objects.create(
            user=self.ofw_user, first_name='Oscar', last_name='Worker',
            agency_org=self.alpha,
        )

    def test_users_page_shows_agency_and_can_filter_by_agency(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse('users:user_list'), {'agency': self.alpha.pk}
        )

        self.assertEqual(response.status_code, 200)
        usernames = {user.username for user in response.context['users']}
        self.assertIn('alpha_user', usernames)
        self.assertIn('ofw_user', usernames)
        self.assertNotIn('beta_user', usernames)
        self.assertContains(response, 'Alpha Agency')

    def test_users_page_can_filter_by_role_and_status(self):
        self.alpha_staff.is_active = False
        self.alpha_staff.save(update_fields=['is_active'])
        self.client.force_login(self.admin)

        agency_filter = self.client.get(
            reverse('users:user_list'), {'role': 'agency'}
        )
        inactive_filter = self.client.get(
            reverse('users:user_list'), {'status': 'inactive'}
        )

        self.assertEqual(
            {user.username for user in agency_filter.context['users']},
            {'alpha_user', 'beta_user'},
        )
        self.assertEqual(
            {user.username for user in inactive_filter.context['users']},
            {'alpha_user'},
        )

    def test_users_page_separates_account_types_with_tabs(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('users:user_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Agency users')
        self.assertContains(response, 'OFW accounts')
        self.assertContains(response, 'Management staff')
        self.assertContains(response, 'Administrators')
        tabs = {tab['value']: tab for tab in response.context['role_tabs']}
        self.assertEqual(tabs['']['count'], 4)
        self.assertEqual(tabs['agency']['count'], 2)
        self.assertEqual(tabs['ofw']['count'], 1)
        self.assertEqual(tabs['staff']['count'], 0)
        self.assertEqual(tabs['admin']['count'], 1)

    def test_account_type_tabs_filter_the_table(self):
        self.client.force_login(self.admin)
        ofw_page = self.client.get(
            reverse('users:user_list'), {'role': 'ofw'}
        )
        agency_page = self.client.get(
            reverse('users:user_list'), {'role': 'agency'}
        )
        admin_page = self.client.get(
            reverse('users:user_list'), {'role': 'admin'}
        )

        self.assertEqual(
            {user.username for user in ofw_page.context['users']},
            {'ofw_user'},
        )
        self.assertEqual(
            {user.username for user in agency_page.context['users']},
            {'alpha_user', 'beta_user'},
        )
        self.assertEqual(
            {user.username for user in admin_page.context['users']},
            {'users_admin'},
        )

    def test_account_type_tabs_preserve_other_filters(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse('users:user_list'),
            {'role': 'agency', 'agency': self.alpha.pk},
        )

        tabs = {tab['value']: tab for tab in response.context['role_tabs']}
        self.assertIn(f'agency={self.alpha.pk}', tabs['ofw']['querystring'])
        self.assertIn('role=ofw', tabs['ofw']['querystring'])
        self.assertTrue(tabs['agency']['active'])

    def test_admin_can_create_agency_staff(self):
        from apps.ofw.models import AuditLog

        self.client.force_login(self.admin)
        response = self.client.post(reverse('users:user_save_ajax'), {
            'username': 'new_agency_staff',
            'first_name': 'New',
            'last_name': 'Staff',
            'email': 'new_staff@example.com',
            'password': 'Str0ngPassw0rd!',
            'is_active': 'true',
            'is_staff': 'true',
            'agency': self.beta.pk,
        })

        self.assertEqual(response.status_code, 200)
        user = User.objects.get(username='new_agency_staff')
        self.assertTrue(user.is_staff)
        self.assertEqual(user.agency_staff.agency, self.beta)
        self.assertTrue(
            AuditLog.objects.filter(
                model_name='User', action=AuditLog.Action.CREATE,
                object_repr='new_agency_staff',
            ).exists()
        )

    def test_new_staff_account_requires_an_agency(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('users:user_save_ajax'), {
            'username': 'unscoped_staff',
            'password': 'Str0ngPassw0rd!',
            'is_active': 'true',
            'is_staff': 'true',
            'agency': '',
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn('Assign an agency', response.json()['error'])
        self.assertFalse(User.objects.filter(username='unscoped_staff').exists())

    def test_admin_can_reassign_and_clear_an_agency(self):
        self.client.force_login(self.admin)
        reassign = self.client.post(reverse('users:user_save_ajax'), {
            'id': self.alpha_staff.pk,
            'username': self.alpha_staff.username,
            'first_name': self.alpha_staff.first_name,
            'last_name': self.alpha_staff.last_name,
            'email': self.alpha_staff.email,
            'is_active': 'true',
            'is_staff': 'true',
            'agency': self.beta.pk,
        })
        self.assertEqual(reassign.status_code, 200)
        self.alpha_staff.refresh_from_db()
        self.assertEqual(self.alpha_staff.agency_staff.agency, self.beta)

        clear = self.client.post(reverse('users:user_save_ajax'), {
            'id': self.alpha_staff.pk,
            'username': self.alpha_staff.username,
            'first_name': self.alpha_staff.first_name,
            'last_name': self.alpha_staff.last_name,
            'email': self.alpha_staff.email,
            'is_active': 'true',
            'is_staff': 'true',
            'agency': '',
        })
        self.assertEqual(clear.status_code, 200)
        self.assertFalse(
            self.AgencyStaff.objects.filter(user=self.alpha_staff).exists()
        )

    def test_account_update_is_written_to_the_audit_log(self):
        from apps.ofw.models import AuditLog

        self.client.force_login(self.admin)
        response = self.client.post(reverse('users:user_save_ajax'), {
            'id': self.alpha_staff.pk,
            'username': self.alpha_staff.username,
            'first_name': 'Alicia',
            'last_name': self.alpha_staff.last_name,
            'email': self.alpha_staff.email,
            'is_active': 'true',
            'is_staff': 'true',
            'agency': self.alpha.pk,
        })

        self.assertEqual(response.status_code, 200)
        entry = AuditLog.objects.filter(
            model_name='User', action=AuditLog.Action.UPDATE,
            object_id=str(self.alpha_staff.pk),
        ).latest('created_at')
        self.assertIn('first_name', entry.changes)

    def test_account_with_linked_records_cannot_be_deleted(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('users:user_delete_ajax', args=[self.ofw_user.pk])
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('Deactivate', response.json()['error'])
        self.assertTrue(User.objects.filter(pk=self.ofw_user.pk).exists())

    def test_empty_account_can_be_deleted(self):
        empty = User.objects.create_user(
            username='empty_account', password='Passw0rd!23'
        )
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('users:user_delete_ajax', args=[empty.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(pk=empty.pk).exists())

    def test_admin_cannot_deactivate_own_account(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('users:user_save_ajax'), {
            'id': self.admin.pk,
            'username': self.admin.username,
            'is_active': 'false',
            'is_staff': 'true',
            'agency': '',
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn('deactivate your own account', response.json()['error'])
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_user_ajax_list_uses_agency_and_role_filters(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('users:user_list_ajax'), {
            'agency': self.alpha.pk,
            'role': 'agency',
        })

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['total'], 1)
        self.assertEqual(payload['data'][0]['username'], 'alpha_user')
        self.assertEqual(payload['data'][0]['agency_name'], 'Alpha Agency')

    def test_agency_staff_cannot_manage_global_accounts(self):
        self.client.force_login(self.alpha_staff)
        response = self.client.post(reverse('users:user_save_ajax'), {
            'username': 'blocked_account',
            'password': 'Str0ngPassw0rd!',
            'is_active': 'true',
            'is_staff': 'false',
        })

        self.assertEqual(response.status_code, 302)
        self.assertFalse(User.objects.filter(username='blocked_account').exists())


class TwoFactorSecurityTests(TestCase):
    """2FA must not be bypassable and must not leak its TOTP seed."""

    def setUp(self):
        from apps.users.models import UserTwoFactor
        from apps.users.totp import generate_secret

        # The rate-limit test below fills the login-verification bucket for the
        # staff account; without a reset the next test inherits the 429.
        cache.clear()
        self.tfa_model = UserTwoFactor
        self.admin = User.objects.create_superuser(
            username='tfa_admin', email='tfa_admin@example.com',
            password='Passw0rd!23',
        )
        self.staff = User.objects.create_user(
            username='tfa_staff', password='Passw0rd!23', is_staff=True
        )
        self.other = User.objects.create_user(
            username='tfa_other', password='Passw0rd!23', is_staff=True
        )
        self.secret = generate_secret()
        self.tfa_model.objects.create(
            user=self.staff, secret_key=self.secret, is_enabled=True,
        )

    def _mark_verified(self):
        session = self.client.session
        session['2fa_verified'] = True
        session.save()

    def test_unverified_session_cannot_disable_2fa(self):
        # Password-only session: the old code let this switch 2FA off and
        # walk into the console.  The endpoint is no longer exempt.
        self.client.force_login(self.staff)
        response = self.client.post(
            reverse('users:twofactor_disable'), {'user_id': self.staff.pk}
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Two-Factor Verification')
        self.assertTrue(self.tfa_model.objects.get(user=self.staff).is_enabled)

    def test_verified_staff_can_disable_own_2fa(self):
        self.client.force_login(self.staff)
        self._mark_verified()
        response = self.client.post(
            reverse('users:twofactor_disable'),
            {'user_id': self.staff.pk, 'password': 'Passw0rd!23'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.tfa_model.objects.get(user=self.staff).is_enabled)

    def test_staff_cannot_disable_another_users_2fa(self):
        self.client.force_login(self.staff)
        self._mark_verified()
        response = self.client.post(
            reverse('users:twofactor_disable'), {'user_id': self.other.pk}
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.tfa_model.objects.get(user=self.staff).is_enabled)

    def test_superuser_can_disable_another_users_2fa(self):
        self.client.force_login(self.admin)
        self._mark_verified()
        response = self.client.post(
            reverse('users:twofactor_disable'),
            {'user_id': self.staff.pk, 'password': 'Passw0rd!23'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.tfa_model.objects.get(user=self.staff).is_enabled)

    def test_login_verification_is_rate_limited(self):
        self.client.force_login(self.staff)
        last = None
        for _ in range(9):
            last = self.client.post(
                reverse('users:twofactor_login_verify'), {'code': '000000'}
            )

        self.assertEqual(last.status_code, 429)

    def test_login_verification_redirects_normal_form_posts(self):
        self.client.force_login(self.staff)
        from apps.users.totp import generate_totp
        code = generate_totp(self.secret)
        response = self.client.post(
            reverse('users:twofactor_login_verify'),
            {'code': code, 'next': '/home/'},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/home/')
        self.assertTrue(self.client.session['2fa_verified'])

    def test_admin_url_requires_verification(self):
        # /admin/ used to be exempt, giving a password-only bypass.
        self.client.force_login(self.staff)
        response = self.client.get('/admin/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Two-Factor Verification')

    def test_setup_does_not_send_secret_to_a_third_party(self):
        self.client.force_login(self.other)
        response = self.client.post(
            reverse('users:twofactor_setup'), {'password': 'Passw0rd!23'}
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('chart.googleapis.com', response.content.decode())
        self.assertIn('manual_entry_key', response.json())
        self.assertEqual(len(response.json()['backup_codes']), 8)

    def test_backup_code_completes_login_only_once(self):
        from apps.users.totp import hash_backup_code

        backup_code = 'ABCD1234'
        self.tfa_model.objects.filter(user=self.staff).update(
            backup_codes_hash=hash_backup_code(backup_code)
        )

        self.client.force_login(self.staff)
        first = self.client.post(
            reverse('users:twofactor_login_verify'), {'code': backup_code}
        )
        self.assertEqual(first.status_code, 302)
        self.assertTrue(self.client.session['2fa_verified'])

        self.client.logout()
        self.client.force_login(self.staff)
        second = self.client.post(
            reverse('users:twofactor_login_verify'), {'code': backup_code}
        )
        self.assertEqual(second.status_code, 200)
        self.assertFalse(self.client.session.get('2fa_verified', False))

    def test_setup_requires_the_current_password(self):
        self.client.force_login(self.other)
        response = self.client.post(
            reverse('users:twofactor_setup'), {'password': 'wrong-password'}
        )

        self.assertEqual(response.status_code, 400)
        self.assertNotIn('manual_entry_key', response.json())

    def test_disable_requires_the_current_password(self):
        self.client.force_login(self.staff)
        self._mark_verified()
        response = self.client.post(
            reverse('users:twofactor_disable'),
            {'user_id': self.staff.pk, 'password': 'wrong-password'},
        )

        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.tfa_model.objects.get(user=self.staff).is_enabled)

    def test_security_page_renders_for_staff_and_ofw(self):
        self.client.force_login(self.staff)
        self._mark_verified()
        response = self.client.get(reverse('users:security_settings'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Two-Factor Authentication')

        ofw_user = User.objects.create_user(
            username='tfa_ofw', password='Passw0rd!23'
        )
        self.client.force_login(ofw_user)
        response = self.client.get(reverse('users:security_settings'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enable two-factor authentication')

    def test_totp_code_cannot_be_replayed(self):
        from apps.users.totp import generate_totp

        code = generate_totp(self.secret)
        self.client.force_login(self.staff)
        first = self.client.post(
            reverse('users:twofactor_login_verify'), {'code': code}
        )
        self.assertEqual(first.status_code, 302)
        self.assertTrue(self.client.session.get('2fa_verified'))

        self.client.logout()
        self.client.force_login(self.staff)
        second = self.client.post(
            reverse('users:twofactor_login_verify'), {'code': code}
        )
        self.assertEqual(second.status_code, 200)
        self.assertFalse(self.client.session.get('2fa_verified', False))

    def test_setup_returns_one_tap_authenticator_uri(self):
        self.client.force_login(self.other)
        response = self.client.post(
            reverse('users:twofactor_setup'), {'password': 'Passw0rd!23'}
        )

        self.assertEqual(response.status_code, 200)
        uri = response.json()['otpauth_uri']
        self.assertTrue(uri.startswith('otpauth://totp/KabayaniTrack:'))
        self.assertIn('issuer=KabayaniTrack', uri)
        self.assertIn('secret=', uri)

    def test_generated_secret_has_at_least_128_bits(self):
        import base64

        from apps.users.totp import generate_secret

        secret = generate_secret()
        padded = secret + '=' * ((8 - len(secret) % 8) % 8)
        self.assertGreaterEqual(len(base64.b32decode(padded)), 16)

    def test_security_page_offers_qr_scanning(self):
        # Typing a 32-character setup key is the main reason enrollment is
        # abandoned.  The page must ship a QR target plus the local library
        # (never a third-party QR service, which would leak the TOTP seed).
        self.client.force_login(self.other)
        response = self.client.get(reverse('users:security_settings'))

        self.assertContains(response, 'id="qrCode"')
        self.assertContains(response, 'libs/qrcodejs/qrcode.min.js')
        self.assertNotContains(response, 'api.qrserver.com')
        self.assertNotContains(response, 'chart.googleapis.com')

    def test_superuser_sees_reset_2fa_button_only_for_enrolled_accounts(self):
        # The reset path is the safety net when a staff member loses both the
        # phone and the backup codes.  It must be visible to superusers only.
        self.client.force_login(self.admin)
        self._mark_verified()
        response = self.client.get(reverse('users:user_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="reset2faModal"')
        self.assertContains(
            response, 'data-bs-target="#reset2faModal"', count=1
        )

    def test_reset_2fa_button_hidden_for_account_without_2fa(self):
        # A disabled half-enrolled row (and a missing row) has nothing to
        # reset, so only the one enabled account gets a button.
        from apps.users.totp import generate_secret

        self.tfa_model.objects.create(
            user=self.other, secret_key=generate_secret(), is_enabled=False,
        )
        self.client.force_login(self.admin)
        self._mark_verified()
        response = self.client.get(reverse('users:user_list'))

        self.assertContains(
            response, 'data-bs-target="#reset2faModal"', count=1
        )

    def test_user_list_shows_two_factor_status(self):
        # One glance should show who still has to enroll.
        User.objects.create_user(
            username='tfa_ofw_list', password='Passw0rd!23'
        )
        self.client.force_login(self.admin)
        self._mark_verified()
        response = self.client.get(reverse('users:user_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<th class="text-center">2FA</th>')
        self.assertContains(response, '>Enabled<')
        self.assertContains(response, 'Not enrolled')
        self.assertContains(
            response, 'Two-factor authentication is optional for OFW accounts'
        )

    def test_ofw_who_enables_2fa_must_verify_before_portal(self):
        # Opt-in must actually enforce; otherwise the feature is decorative.
        from apps.users.totp import generate_secret

        ofw = User.objects.create_user(
            username='tfa_ofw', password='Passw0rd!23'
        )
        self.tfa_model.objects.create(
            user=ofw, secret_key=generate_secret(), is_enabled=True,
        )
        self.client.force_login(ofw)
        response = self.client.get(reverse('ofw:portal'))

        self.assertContains(response, 'Two-Factor Verification')

    def _overdue_staff(self, username):
        from datetime import timedelta

        from django.utils import timezone

        staff = User.objects.create_user(
            username=username, password='Passw0rd!23', is_staff=True
        )
        User.objects.filter(pk=staff.pk).update(
            date_joined=timezone.now() - timedelta(days=30)
        )
        return staff

    def test_staff_must_enroll_after_grace_period(self):
        staff = self._overdue_staff('grace_staff')
        self.client.force_login(staff)
        with override_settings(
            STAFF_2FA_REQUIRED=True,
            STAFF_2FA_GRACE_DAYS=14,
            STAFF_2FA_POLICY_START='2020-01-01',
        ):
            response = self.client.get(reverse('dashboard'))

        self.assertRedirects(response, reverse('users:security_settings'))

    def test_existing_staff_get_grace_from_policy_start(self):
        # Accounts created before 2FA shipped must not be locked out on day 1.
        staff = self._overdue_staff('legacy_staff')
        self.client.force_login(staff)
        with override_settings(
            STAFF_2FA_REQUIRED=True,
            STAFF_2FA_GRACE_DAYS=14,
            STAFF_2FA_POLICY_START='2999-01-01',
        ):
            response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)

    def test_staff_inside_grace_period_keeps_console_access(self):
        staff = User.objects.create_user(
            username='fresh_staff', password='Passw0rd!23', is_staff=True
        )
        self.client.force_login(staff)
        with override_settings(STAFF_2FA_REQUIRED=True, STAFF_2FA_GRACE_DAYS=14):
            response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)

    def test_security_page_is_reachable_after_grace_period(self):
        staff = self._overdue_staff('overdue_staff')
        self.client.force_login(staff)
        with override_settings(STAFF_2FA_REQUIRED=True, STAFF_2FA_GRACE_DAYS=14):
            response = self.client.get(reverse('users:security_settings'))

        self.assertEqual(response.status_code, 200)


class SessionTimeoutTests(TestCase):
    """Role-specific idle and absolute session limits."""

    def setUp(self):
        self.staff = User.objects.create_user(
            username='timeout_staff', password='Passw0rd!23', is_staff=True
        )
        self.ofw = User.objects.create_user(
            username='timeout_ofw', password='Passw0rd!23'
        )

    def _age_session(self, idle_seconds=0, absolute_seconds=0):
        import time

        session = self.client.session
        now = int(time.time())
        session['last_activity'] = now - idle_seconds
        session['auth_started_at'] = now - absolute_seconds
        session.save()

    def test_staff_idle_session_is_logged_out(self):
        self.client.force_login(self.staff)
        self._age_session(idle_seconds=4000, absolute_seconds=10)
        with override_settings(SESSION_IDLE_TIMEOUT=1800):
            response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 302)
        self.assertIn('timeout=idle', response['Location'])
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_staff_absolute_session_expires(self):
        self.client.force_login(self.staff)
        self._age_session(idle_seconds=10, absolute_seconds=50000)
        with override_settings(SESSION_ABSOLUTE_TIMEOUT=12 * 3600):
            response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 302)
        self.assertIn('timeout=expired', response['Location'])

    def test_active_staff_session_is_kept(self):
        self.client.force_login(self.staff)
        self._age_session(idle_seconds=10, absolute_seconds=10)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)

    def test_staff_idle_limit_is_shorter_than_ofw(self):
        self.client.force_login(self.staff)
        self._age_session(idle_seconds=3000, absolute_seconds=10)
        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 302)
        self.assertIn('timeout=idle', response['Location'])

    def test_ofw_session_uses_longer_idle_limit(self):
        self.client.force_login(self.ofw)
        self._age_session(idle_seconds=3000, absolute_seconds=10)
        self.client.get(reverse('ofw:portal'))

        self.assertIn('_auth_user_id', self.client.session)
