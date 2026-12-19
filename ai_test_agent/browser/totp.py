"""RFC 6238 time-based one-time passwords (stdlib only) for MFA-enabled test accounts."""
from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time
import urllib.parse


def _secret_from(value: str) -> tuple:
    value = (value or "").strip()
    digits, period, algo = 6, 30, "sha1"
    if value.lower().startswith("otpauth://"):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(value).query)
        value = (params.get("secret") or [""])[0]
        digits = int((params.get("digits") or [6])[0])
        period = int((params.get("period") or [30])[0])
        algo = (params.get("algorithm") or ["SHA1"])[0].lower()
    secret = value.replace(" ", "").upper()
    secret += "=" * (-len(secret) % 8)
    return base64.b32decode(secret), digits, period, algo


def totp(secret: str, at: float = None, min_remaining_s: int = 3) -> str:
    """Return the current TOTP code. Waits for the next window when the current one is about to expire."""
    key, digits, period, algo = _secret_from(secret)
    now = time.time() if at is None else at
    if at is None and period - (now % period) < min_remaining_s:
        time.sleep(period - (now % period) + 0.2)
        now = time.time()
    counter = int(now // period)
    digest = hmac.new(key, struct.pack(">Q", counter), getattr(hashlib, algo, hashlib.sha1)).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)
