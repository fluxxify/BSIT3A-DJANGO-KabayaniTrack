"""TOTP (RFC 6238) helpers for two-factor authentication.

Implemented with the standard library only so KabayaniTrack needs no extra
dependency.  Time-based one-time passwords are 6-digit codes valid for 30
seconds, with a +/-1 step window to tolerate clock drift.
"""

import base64
import hashlib
import hmac
import os
import secrets
import struct
import time

from django.conf import settings


def generate_secret(length=20):
    """Return a random base32-encoded secret key.

    RFC 4226 section 4 (R6) requires a shared secret of at least 128 bits and
    recommends 160 bits, so 20 random bytes (160 bits, 32 base32 chars) is the
    default.
    """
    return base64.b32encode(os.urandom(length)).decode('ascii').rstrip('=')


def generate_totp(secret, timestep=30, now=None):
    """Generate the current 6-digit TOTP code for ``secret``."""
    now = now or int(time.time())
    key = base64.b32decode(secret + '=' * ((8 - len(secret) % 8) % 8))
    counter = struct.pack('>q', now // timestep)
    digest = hmac.new(key, counter, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    truncated = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f'{truncated % 1000000:06d}'


def match_totp_step(secret, code, timestep=30, window=1, now=None):
    """Return the time step that ``code`` matched, or ``None``.

    Callers must persist the returned step and reject any step that is less
    than or equal to the last accepted one.  RFC 6238 section 5.2 requires a
    verifier to reject a second use of an OTP that has already been accepted
    for the same time step (replay protection).
    """
    now = now or int(time.time())
    code = str(code).strip()
    if not code.isdigit() or len(code) != 6:
        return None
    current = now // timestep
    for offset in range(-window, window + 1):
        step = current + offset
        if generate_totp(secret, timestep, now=step * timestep) == code:
            return step
    return None


def verify_totp(secret, code, timestep=30, window=1, now=None):
    """Return True when ``code`` is a valid TOTP for ``secret``.

    ``window`` allows checking adjacent time steps so a clock that is a few
    seconds off still works.  This check does not detect replays; callers that
    must enforce single use should use :func:`match_totp_step` instead.
    """
    return match_totp_step(
        secret, code, timestep=timestep, window=window, now=now,
    ) is not None


def generate_backup_codes(count=8, length=8):
    """Return a list of single-use backup codes."""
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'
    codes = []
    while len(codes) < count:
        code = ''.join(secrets.choice(alphabet) for _ in range(length))
        if code not in codes:
            codes.append(code)
    return codes


# Backup codes are stored as keyed digests.  The digest is truncated to 28
# hex characters (112 bits) so eight codes still fit the 255-character model
# field; that is far beyond any brute-force budget for an 8-character code.
BACKUP_DIGEST_LENGTH = 28


def hash_backup_code(code):
    """Return a stable, keyed digest for a backup code."""
    normalized = str(code or '').strip().upper().encode('ascii', 'ignore')
    return hmac.new(
        settings.SECRET_KEY.encode('utf-8'), normalized, hashlib.sha256,
    ).hexdigest()[:BACKUP_DIGEST_LENGTH]


def verify_backup_code(stored, code):
    """Check ``code`` against a newline-separated list of hashed codes."""
    if not stored or not code:
        return False
    digest = hash_backup_code(code)
    return any(
        hmac.compare_digest(line.strip(), digest)
        for line in stored.splitlines() if line.strip()
    )


def consume_backup_code(stored, code):
    """Return the remaining hashes after removing the used backup code."""
    digest = hash_backup_code(code)
    return '\n'.join(
        line for line in (stored or '').splitlines()
        if line.strip() and not hmac.compare_digest(line.strip(), digest)
    )
