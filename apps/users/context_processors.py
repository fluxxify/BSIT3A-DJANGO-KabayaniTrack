"""Template context for the staff 2FA enrollment banner."""

import logging
from datetime import timedelta

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger(__name__)


def staff_2fa(request):
    """Warn staff whose 2FA enrollment grace period is running out.

    Never raises: a broken banner must not turn a page into a 500.
    """
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {}
    if not (user.is_staff or user.is_superuser):
        return {}
    if not getattr(settings, 'STAFF_2FA_REQUIRED', False):
        return {}

    try:
        from .models import UserTwoFactor

        tfa = UserTwoFactor.objects.filter(user=user).only('is_enabled').first()
        if tfa and tfa.is_enabled:
            return {}

        grace = int(getattr(settings, 'STAFF_2FA_GRACE_DAYS', 14))
        now = timezone.now()
        deadline = (user.date_joined or now) + timedelta(days=grace)
        days_left = max(0, (deadline - now).days)
        return {
            'staff_2fa_warning': True,
            'staff_2fa_days_left': days_left,
            'staff_2fa_deadline': deadline,
            'staff_2fa_setup_url': reverse('users:security_settings'),
        }
    except Exception:
        logger.exception('staff_2fa context processor failed')
        return {}
