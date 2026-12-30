"""Validate Meta signed callbacks using the configured Threads app secret."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time

from vera_shared.threads.api import ThreadsError


def signed_user(value: str, secret: str) -> str:
    try:
        signature, encoded = value.split(".", 1)
        raw = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
        data = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        expected = hmac.digest(secret.encode(), encoded.encode(), hashlib.sha256)
        if not hmac.compare_digest(raw, expected) or data.get("algorithm") != "HMAC-SHA256":
            raise ValueError
        user = str(data["user_id"])
        issued = data.get("issued_at")
        if (not user.isdigit() or not isinstance(issued, int | float)
                or issued > time.time() + 300):
            raise ValueError
        return user
    except (ValueError, KeyError, TypeError, AttributeError, binascii.Error):
        raise ThreadsError("Invalid Meta signature") from None
