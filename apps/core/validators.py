"""Shared validators for contact details entered across the system."""

import re

from django.core.exceptions import ValidationError

# Digits plus the separators people normally type.  A single optional ``+``
# is allowed at the start for international numbers.
_PHONE_PATTERN = r'^\+?[\d\s\-.()]+$'

# Reference data (safe places, agencies) may store several numbers in one
# field, so semicolons and slashes are allowed there as separators.
_PHONE_LIST_PATTERN = r'^\+?[\d\s\-.();/]+$'


def validate_phone_number(value, *, max_length=20, min_digits=3, allow_lists=False):
    """Return a cleaned phone number, or raise ``ValidationError``.

    The rule accepts the formats people actually type (``+63 917 000 0000``,
    ``(02) 8556-7548``, ``0917.123.4567``) while rejecting letters and other
    symbols.  Short emergency hotlines such as ``911`` and ``1348`` stay
    valid because only three digits are required.

    ``allow_lists`` additionally permits ``;`` and ``/`` for reference data
    that stores several numbers in a single field.
    """
    text = (value or '').strip()
    if not text:
        return ''

    if len(text) > max_length:
        raise ValidationError(
            f'Phone number must be {max_length} characters or less.'
        )

    pattern = _PHONE_LIST_PATTERN if allow_lists else _PHONE_PATTERN
    if not re.fullmatch(pattern, text):
        allowed = 'digits, spaces, +, -, parentheses, and periods'
        if allow_lists:
            allowed += ', semicolons, and slashes'
        raise ValidationError(
            f'Enter a valid phone number ({allowed} only).'
        )

    if text.count('+') > 1 or ('+' in text and not text.startswith('+')):
        raise ValidationError('A phone number can only use + at the start.')

    if len(re.sub(r'\D', '', text)) < min_digits:
        raise ValidationError(
            f'Phone number must contain at least {min_digits} digits.'
        )

    return text
