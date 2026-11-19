"""Idle and absolute session timeouts.

Django's ``SESSION_COOKIE_AGE`` is one value for every account, so the
role-specific limits are enforced here instead:

* Staff/superuser sessions are short because those accounts reach bulk OFW
  data (NPC Circular 2023-06 treats them as privileged access).
* OFW sessions are longer because the portal is used on mobile phones with
  intermittent connectivity.

Both limits are configurable through settings; see ``mysite/settings.py``.
"""

import time

from django.conf import settings
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse
from django.utils.http import urlencode

# Authentication pages must stay reachable even when the session expired,
# otherwise the redirect below would loop.
_EXEMPT_URL_NAMES = {
    'login',
    'logout',
    'agency_login',
    'agency_register',
    'password_reset',
    'password_reset_done',
    'password_reset_confirm',
    'password_reset_complete',
    'twofactor_setup',
    'twofactor_verify',
    'twofactor_login_verify',
    'twofactor_status',
}

_EXEMPT_PREFIXES = (settings.STATIC_URL, settings.MEDIA_URL)

# Writing the session row on every request would hammer SQLite.  One-minute
# resolution is enough for a 30-60 minute idle timeout.
_ACTIVITY_RESOLUTION = 60


class SessionTimeoutMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            response = self._check(request, user)
            if response is not None:
                return response
        return self.get_response(request)

    def _url_name(self, request):
        match = getattr(request, 'resolver_match', None)
        if match is None:
            try:
                match = resolve(request.path_info)
            except Resolver404:
                return None
        return match.url_name

    def _limits(self, user):
        if user.is_staff or user.is_superuser:
            return (
                settings.SESSION_IDLE_TIMEOUT,
                settings.SESSION_ABSOLUTE_TIMEOUT,
            )
        return (
            settings.SESSION_IDLE_TIMEOUT_OFW,
            settings.SESSION_ABSOLUTE_TIMEOUT_OFW,
        )

    def _check(self, request, user):
        path = request.path_info
        if path.startswith(_EXEMPT_PREFIXES):
            return None
        if self._url_name(request) in _EXEMPT_URL_NAMES:
            return None

        now = int(time.time())
        session = request.session
        started = session.get('auth_started_at')
        if not started:
            session['auth_started_at'] = started = now
        last = session.get('last_activity')
        if not last:
            session['last_activity'] = now
            return None

        idle_limit, absolute_limit = self._limits(user)
        if now - started > absolute_limit:
            reason = 'expired'
        elif now - last > idle_limit:
            reason = 'idle'
        else:
            if now - last >= _ACTIVITY_RESOLUTION:
                session['last_activity'] = now
            return None

        logout(request)
        if self._wants_json(request):
            return JsonResponse(
                {'error': 'Your session has expired. Please sign in again.',
                 'reason': reason},
                status=401,
            )
        return redirect(
            f"{reverse('login')}?{urlencode({'timeout': reason})}"
        )

    @staticmethod
    def _wants_json(request):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return True
        return 'application/json' in request.headers.get('accept', '')
