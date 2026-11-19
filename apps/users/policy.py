"""Shared staff 2FA enrollment policy helpers."""

from datetime import datetime, time, timedelta

from django.conf import settings
from django.utils import timezone


def policy_start():
    """Return the datetime the staff 2FA policy took effect, or ``None``."""
    raw = getattr(settings, 'STAFF_2FA_POLICY_START', '')
    if not raw:
        return None
    try:
        day = datetime.strptime(str(raw), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None
    return timezone.make_aware(datetime.combine(day, time.min))


def enrollment_deadline(user, now=None):
    """Return when ``user`` must have 2FA enabled.

    The grace period counts from the later of the account's creation and the
    policy start date.  Counting from ``date_joined`` alone would instantly
    lock out every account that existed before 2FA shipped.
    """
    now = now or timezone.now()
    joined = user.date_joined or now
    start = policy_start()
    base = max(joined, start) if start else joined
    grace = int(getattr(settings, 'STAFF_2FA_GRACE_DAYS', 14))
    return base + timedelta(days=grace)
