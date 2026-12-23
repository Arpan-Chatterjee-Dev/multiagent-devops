"""Webhook signature verification (HMAC-SHA256 of the raw body)."""

import hashlib
import hmac


def verify_signature(secret: str | None, raw_body: bytes, signature_header: str | None) -> bool:
    """Return True only when the X-Hub-Signature-256 header matches the HMAC of the raw request body."""
    if not secret or not signature_header:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature_header, expected)
