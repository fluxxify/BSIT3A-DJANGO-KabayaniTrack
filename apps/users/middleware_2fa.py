"""Two-factor enforcement middleware.

Staff and superuser accounts that manage sensitive OFW data must complete
2FA before accessing the management console.  The middleware:

1. Allows anonymous users, login, and 2FA endpoints through.
2. For staff/superuser with 2FA enabled but no verified session: redirects to
   the 2FA verification page (or setup if 2FA is not enabled yet).
3. Sets a session flag ``2fa_verified`` after successful TOTP verification.
4. OFW accounts are never forced into 2FA (opt-in only).
"""

import logging

from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve

logger = logging.getLogger(__name__)

# Paths that do not require 2FA verification even for staff.
#
# ``twofactor_disable`` is deliberately NOT exempt: otherwise a stolen
# password alone could switch 2FA off and walk into the console.  The same
# applies to /admin/ (see below) - a superuser with 2FA enabled must verify
# before Django admin is served, otherwise that URL is a full bypass.
_EXEMPT_PATHS = {
    'twofactor_setup',
    'twofactor_verify',
    'twofactor_login_verify',
    'twofactor_status',
    'logout',
    'login',
    'password_reset',
    'password_reset_done',
    'password_reset_confirm',
    'password_reset_complete',
}

# Paths a staff member may still reach while being forced to enroll.  This is
# intentionally narrower than ``_EXEMPT_PATHS``: in particular it does NOT let
# an unverified session disable 2FA.
_ENROLLMENT_EXEMPT = {
    'security_settings',
    'twofactor_setup',
    'twofactor_verify',
    'twofactor_status',
    'logout',
    'login',
}


class TwoFactorMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        response = None

        if user is not None and user.is_authenticated:
            response = self._enforce(request, user)
        if response is None:
            response = self.get_response(request)
        return response

    @staticmethod
    def _enrollment_overdue(user):
        """True when a staff account is past its 2FA enrollment grace period."""
        from datetime import timedelta

        from django.conf import settings
        from django.utils import timezone

        if not getattr(settings, 'STAFF_2FA_REQUIRED', False):
            return False
        grace = int(getattr(settings, 'STAFF_2FA_GRACE_DAYS', 14))
        if grace <= 0:
            return True
        joined = user.date_joined or timezone.now()
        return timezone.now() - joined > timedelta(days=grace)

    def _url_name(self, request):
        """Resolve the URL name even before the view handler runs.

        ``request.resolver_match`` is only set by Django's innermost handler,
        which runs *after* middleware.  Relying on it alone made every path
        look unexempt - including the verify endpoint itself (an unbreakable
        loop) and the disable endpoint.
        """
        match = getattr(request, 'resolver_match', None)
        if match is None:
            try:
                match = resolve(request.path_info)
            except Resolver404:
                return None
        return match.url_name

    def _enforce(self, request, user):
        # Only staff/superuser are subject to mandatory 2FA.
        if not (user.is_staff or user.is_superuser):
            return None

        # Always allow 2FA setup / login and auth pages.
        if self._url_name(request) in _EXEMPT_PATHS:
            return None

        from apps.users.models import UserTwoFactor
        tfa = UserTwoFactor.objects.filter(user=user).first()

        if not tfa or not tfa.is_enabled:
            # 2FA not enabled yet.  During the grace period the console stays
            # usable and a banner reminds the user; after it, staff are sent
            # to the enrollment page (never a dead end: that page works).
            if (
                self._enrollment_overdue(user)
                and self._url_name(request) not in _ENROLLMENT_EXEMPT
            ):
                return redirect('users:security_settings')
            return None

        if request.session.get('2fa_verified'):
            return None

        # 2FA enabled but session not verified: show the verification page.
        from django.shortcuts import render
        return render(
            request, 'auth/twofactor_verify.html',
            {'next': request.get_full_path()},
        )
