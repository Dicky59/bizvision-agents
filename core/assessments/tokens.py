"""Link tokens: HMAC-SHA256(secret, assessment_id | purpose).

Nothing but a hash is stored, so a database leak alone exposes no links, and a token can be
derived again when an email needs it. A token has no lifetime of its own: it is found only through
its assessment's row, so it stops working when that expires or is deleted. Never log a token.
"""

import base64
import hashlib
import hmac
import uuid
from typing import Literal

Purpose = Literal["view", "email", "unsubscribe"]
MIN_SECRET_CHARS = 32


class TokenSecretMissing(Exception):
    """ASSESSMENT_TOKEN_SECRET is unset or too short."""


def derive(secret: str, assessment_id: uuid.UUID, purpose: Purpose) -> str:
    if len(secret) < MIN_SECRET_CHARS:
        raise TokenSecretMissing(f"the secret needs at least {MIN_SECRET_CHARS} characters")
    message = f"{assessment_id}|{purpose}".encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def token_hash(token: str) -> str:
    """What the database stores and is searched by."""
    return hashlib.sha256(token.encode()).hexdigest()
