"""Two-factor authentication views (setup, verify, disable, self-service page).

The JSON endpoints are used by the security page and the login flow.
"""

import json
import logging

from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.ofw.ratelimit import rate_limit

from .models import UserTwoFactor
from .totp import (
    consume_backup_code,
    generate_backup_codes,
    generate_secret,
    hash_backup_code,
    match_totp_step,
    verify_backup_code,
)

logger = logging.getLogger(__name__)

User = get_user_model()


def _require_staff_or_self(request, user):
    """Staff/superuser may manage any account; OFW only their own."""
    if request.user.is_superuser or request.user.is_staff:
        return None
    if request.user.pk == user.pk:
        return None
    return JsonResponse({'error': 'Not allowed.'}, status=403)


def _wants_json(request):
    """True for fetch/AJAX callers; normal form posts get a redirect."""
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return True
    return 'application/json' in request.headers.get('accept', '')


def _safe_next(request, value):
    """Return ``value`` only when it is a same-site URL."""
    if value and url_has_allowed_host_and_scheme(
        value,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return value
    return ''


def _audit(request, target, detail):
    """Record a 2FA change; auditing must never break authentication."""
    try:
        from apps.ofw.models import AuditLog

        AuditLog.objects.create(
            user=request.user,
            action=AuditLog.Action.UPDATE,
            model_name='UserTwoFactor',
            object_id=str(target.pk),
            object_repr=target.username[:255],
            changes=json.dumps(detail, default=str),
            ip_address=(
                request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip()
                or request.META.get('REMOTE_ADDR')
                or None
            ),
        )
    except Exception:  # pragma: no cover - never block auth on audit failure
        logger.exception('Could not write 2FA audit entry')


@login_required
@require_POST
@rate_limit('2fa-setup', 5, 300)
def twofactor_setup(request):
    """Generate a TOTP secret and return it with backup codes.

    The secret is shown once (with a QR code URL).  The caller must then call
    ``twofactor_verify`` with a valid code to activate 2FA.  The current
    password is required so a hijacked session cannot start enrollment.
    """
    denied = _require_staff_or_self(request, request.user)
    if denied:
        return denied

    if not request.user.check_password(request.POST.get('password', '')):
        return JsonResponse(
            {'error': 'Enter your current password to continue.'}, status=400,
        )

    tfa, _ = UserTwoFactor.objects.get_or_create(user=request.user)
    if tfa.is_enabled:
        return JsonResponse(
            {'error': 'Two-factor authentication is already enabled.'}, status=400,
        )

    secret = generate_secret()
    tfa.secret_key = secret
    tfa.is_enabled = False  # not active until a code is verified
    tfa.save(update_fields=['secret_key'])

    backup_codes = generate_backup_codes()
    # Keyed digests: the plain codes are shown once and never stored.
    tfa.backup_codes_hash = '\n'.join(
        hash_backup_code(code) for code in backup_codes
    )
    tfa.save(update_fields=['backup_codes_hash'])

    return JsonResponse({
        'ok': True,
        'secret_key': secret,
        'backup_codes': backup_codes,
        # The secret stays inside this response.  Do not build a QR URL on a
        # third-party chart service: that would leak the TOTP seed in a query
        # string.  The client/authenticator app can render it locally.
        'manual_entry_key': secret,
        # One tap on a phone opens the authenticator app directly.  The URI is
        # generated locally and never sent to a third party.  Keep the colon
        # in the label literal (the Key URI format examples use
        # "otpauth://totp/Issuer:account"); only the account part is escaped.
        'otpauth_uri': (
            f'otpauth://totp/{quote("KabayaniTrack:" + request.user.username, safe=":")}'
            f'?secret={secret}&issuer=KabayaniTrack'
            f'&algorithm=SHA1&digits=6&period=30'
        ),
    })


@login_required
@require_POST
@rate_limit('2fa-activate', 8, 300)
def twofactor_verify(request):
    """Verify a TOTP code and activate 2FA for the account."""
    denied = _require_staff_or_self(request, request.user)
    if denied:
        return denied

    tfa = get_object_or_404(UserTwoFactor, user=request.user)
    code = (request.POST.get('code') or '').strip()
    if not tfa.secret_key:
        return JsonResponse(
            {'error': 'No setup in progress. Run setup first.'}, status=400,
        )
    step = match_totp_step(tfa.secret_key, code)
    if step is None:
        return JsonResponse({'error': 'Invalid code. Try again.'}, status=400)
    if tfa.last_totp_step is not None and step <= tfa.last_totp_step:
        return JsonResponse({'error': 'Invalid code. Try again.'}, status=400)

    tfa.is_enabled = True
    tfa.last_totp_step = step
    tfa.last_verified_at = None
    tfa.save(update_fields=['is_enabled', 'last_totp_step', 'last_verified_at'])
    # Activating the factor proves possession of the seed, so the current
    # session is verified too (no second prompt right after enrollment).
    request.session['2fa_verified'] = True
    request.session['2fa_user_id'] = request.user.pk
    _audit(request, request.user, {'event': '2fa_enabled'})
    messages.success(request, 'Two-factor authentication is now active. Save your backup codes.')
    return JsonResponse({'ok': True})


@login_required
@require_POST
@rate_limit('2fa-disable', 5, 300)
def twofactor_disable(request):
    """Disable 2FA for yourself, or for another account as a superuser.

    Staff must not be able to strip 2FA from another account (for example
    the administrator's), so only a superuser may target somebody else.
    """
    user_id = (request.POST.get('user_id') or '').strip() or str(request.user.pk)
    target = get_object_or_404(User, pk=user_id)
    if target.pk != request.user.pk and not request.user.is_superuser:
        return JsonResponse(
            {'error': 'Only administrators can disable 2FA for another account.'},
            status=403,
        )

    if not request.user.check_password(request.POST.get('password', '')):
        return JsonResponse(
            {'error': 'Enter your current password to continue.'}, status=400,
        )

    tfa = get_object_or_404(UserTwoFactor, user=target)
    tfa.is_enabled = False
    tfa.secret_key = ''
    tfa.backup_codes_hash = ''
    tfa.last_verified_at = None
    tfa.last_totp_step = None
    tfa.save(
        update_fields=['is_enabled', 'secret_key', 'backup_codes_hash',
                       'last_verified_at', 'last_totp_step']
    )
    _audit(request, target, {
        'event': '2fa_disabled',
        'by': request.user.username,
    })
    messages.success(
        request,
        f'Two-factor authentication disabled for {target.username}.',
    )
    return JsonResponse({'ok': True})


@login_required
@require_POST
@rate_limit('2fa-login-verify', 8, 300)
def twofactor_login_verify(request):
    """Verify a TOTP code during login (second factor).

    Sets ``request.session['2fa_verified'] = True`` on success.  The middleware
    checks this before serving the console or Django admin.  Normal form posts
    are redirected to their original page; fetch() callers get JSON.
    """
    next_url = _safe_next(request, request.POST.get('next', ''))
    code = (request.POST.get('code') or '').strip()

    def fail(message, status=400):
        if _wants_json(request):
            return JsonResponse({'error': message}, status=status)
        messages.error(request, message)
        return render(
            request, 'auth/twofactor_verify.html',
            {'next': next_url or reverse('dashboard')},
        )

    tfa = UserTwoFactor.objects.filter(user=request.user).first()
    if not tfa or not tfa.is_enabled or not tfa.secret_key:
        return fail('Two-factor is not enabled for this account.')

    used_backup_code = False
    matched_step = None
    if code.isdigit() and len(code) == 6:
        matched_step = match_totp_step(tfa.secret_key, code)
        valid = matched_step is not None and (
            tfa.last_totp_step is None or matched_step > tfa.last_totp_step
        )
    else:
        # Anything else is treated as a single-use backup code.
        valid = verify_backup_code(tfa.backup_codes_hash, code)
        used_backup_code = valid
    if not valid:
        return fail('Invalid code.')

    fields = ['last_verified_at']
    tfa.last_verified_at = timezone.now()
    if matched_step is not None:
        tfa.last_totp_step = matched_step
        fields.append('last_totp_step')
    if used_backup_code:
        tfa.backup_codes_hash = consume_backup_code(
            tfa.backup_codes_hash, code
        )
        fields.append('backup_codes_hash')
    tfa.save(update_fields=fields)
    request.session['2fa_verified'] = True
    request.session['2fa_user_id'] = request.user.pk
    _audit(request, request.user, {
        'event': (
            '2fa_backup_code_used' if used_backup_code
            else '2fa_login_verified'
        ),
    })

    if _wants_json(request):
        return JsonResponse({'ok': True})
    messages.success(request, 'Two-factor verification complete.')
    return redirect(next_url or reverse('dashboard'))


@login_required
def twofactor_status(request):
    """Return 2FA status for the current user (used by the settings sidebar)."""
    tfa = UserTwoFactor.objects.filter(user=request.user).first()
    return JsonResponse({
        'enabled': bool(tfa and tfa.is_enabled),
        'has_secret': bool(tfa and tfa.secret_key),
        'last_verified': (
            tfa.last_verified_at.isoformat() if tfa and tfa.last_verified_at
            else None
        ),
    })


@login_required
def security_settings(request):
    """Self-service security page: enroll or disable 2FA."""
    tfa = UserTwoFactor.objects.filter(user=request.user).first()
    return render(request, 'users/security.html', {
        'page_title': 'Security',
        'page_pretitle': 'Account',
        'tfa': tfa,
        'is_enabled': bool(tfa and tfa.is_enabled),
    })


def twofactor_required_redirect(request):
    """Redirect staff/superuser to 2FA setup or login verification.

    Used by middleware when a staff account has 2FA enabled but the session
    is not yet verified.
    """
    user = request.user
    if not (user.is_staff or user.is_superuser):
        return None
    tfa = UserTwoFactor.objects.filter(user=user).first()
    if not tfa or not tfa.is_enabled:
        # Not set up yet: send to the users management page where setup lives.
        return redirect('users:user_list')
    if not request.session.get('2fa_verified'):
        return render(request, 'auth/twofactor_verify.html', {
            'next': request.GET.get('next', '/home/'),
        })
    return None
