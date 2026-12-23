"""TOTP second factor and single-use recovery codes."""

import base64
import hashlib
import secrets
import time

import pyotp
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .models import RecoveryCode, TwoFactor

RECOVERY_CODE_COUNT = 10
# No 0/O or 1/I/L: people copy these codes by hand.
CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
STEP_SECONDS = 30


def _cipher():
    # A leaked database or backup must not also disclose every second factor.
    key = hashlib.sha256(b'chat.two-factor:' + settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def is_enabled(user):
    return TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).exists()


def start_enrolment(user):
    """Create or reuse an unconfirmed secret, so a reloaded page shows the same QR code."""
    factor = TwoFactor.objects.filter(user=user).first()
    if factor is None or (factor.confirmed_at is None and read_secret(factor) is None):
        secret = pyotp.random_base32()
        factor, _ = TwoFactor.objects.update_or_create(user=user, defaults={
            'encrypted_secret': _cipher().encrypt(secret.encode()).decode(),
            'confirmed_at': None, 'last_step': 0,
        })
    return factor


def read_secret(factor):
    try:
        return _cipher().decrypt(factor.encrypted_secret.encode()).decode()
    except InvalidToken:
        return None  # SECRET_KEY was rotated; recovery codes were invalidated with it.


def provisioning_uri(factor):
    return pyotp.TOTP(read_secret(factor)).provisioning_uri(
        name=factor.user.username, issuer_name='micutu',
    )


def verify_totp(user, code, confirm=False):
    """Accept the current step, or one step of clock drift, and never the same step twice."""
    code = ''.join(code.split())
    factor = TwoFactor.objects.filter(user=user, confirmed_at__isnull=confirm).first()
    if factor is None or len(code) != 6 or not code.isascii() or not code.isdecimal():
        return False
    secret = read_secret(factor)
    if secret is None:
        return False
    totp = pyotp.TOTP(secret)
    current = int(time.time()) // STEP_SECONDS
    for step in (current, current - 1, current + 1):
        if secrets.compare_digest(totp.at(step * STEP_SECONDS), code):
            changes = {'last_step': step}
            if confirm:
                changes['confirmed_at'] = timezone.now()
            # The conditional update also decides between two concurrent submissions.
            return TwoFactor.objects.filter(pk=factor.pk, last_step__lt=step).update(**changes) == 1
    return False


def _hash_code(code):
    normalized = ''.join(char for char in code.upper() if char.isalnum())
    return salted_hmac('chat.recovery-code', normalized, algorithm='sha256').hexdigest()


def generate_recovery_codes(user):
    """Replace all codes; the plain values are returned once and never stored."""
    codes = [
        '-'.join(''.join(secrets.choice(CODE_ALPHABET) for _ in range(5)) for _ in range(2))
        for _ in range(RECOVERY_CODE_COUNT)
    ]
    with transaction.atomic():
        RecoveryCode.objects.filter(user=user).delete()
        RecoveryCode.objects.bulk_create(
            RecoveryCode(user=user, code_hash=_hash_code(code)) for code in codes
        )
    return codes


def _unused_code(user, code):
    return RecoveryCode.objects.filter(
        user=user, code_hash=_hash_code(code), used_at__isnull=True,
    )


def has_recovery_code(user, code):
    return _unused_code(user, code).exists()


def use_recovery_code(user, code):
    return _unused_code(user, code).update(used_at=timezone.now()) == 1


def remaining_recovery_codes(user):
    return RecoveryCode.objects.filter(user=user, used_at__isnull=True).count()
