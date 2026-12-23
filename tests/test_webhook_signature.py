"""Webhook signature verification: only a correct HMAC of the exact raw body is accepted."""

import hashlib
import hmac

import pytest

from shipyard.github.signature import verify_signature

SECRET = "test-only-secret"
BODY = b'{"action": "opened"}'


def sign(body: bytes, secret: str = SECRET) -> str:
    """Compute the header value GitHub would send."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_correct_signature_is_accepted():
    assert verify_signature(SECRET, BODY, sign(BODY))


@pytest.mark.parametrize("secret, body, header", [
    (SECRET, BODY, None),                                  # header missing
    (SECRET, BODY, "sha256=deadbeef"),                     # wrong signature
    (SECRET, BODY + b" ", sign(BODY)),                     # body changed after signing
    (SECRET, BODY, sign(BODY, "another-secret")),          # signed with a different secret
    (None, BODY, sign(BODY)),                              # server has no secret configured
])
def test_bad_signature_is_rejected(secret, body, header):
    assert not verify_signature(secret, body, header)
