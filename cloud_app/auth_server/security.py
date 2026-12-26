"""Cryptographic helpers: scrypt password hashing, Fernet tokens, opaque sessions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Any, Final

from cryptography.fernet import Fernet, InvalidToken

SCRYPT_N: Final[int] = 16384
SCRYPT_R: Final[int] = 8
SCRYPT_P: Final[int] = 1
SCRYPT_DKLEN: Final[int] = 32
SESSION_COOKIE_NAME: Final[str] = "davin_session"


def hash_password(password: str) -> str:
    """Hash a password with stdlib scrypt and a 16-byte random salt."""
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${dk_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored scrypt hash in constant time."""
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[5].encode("ascii"))
    except (ValueError, TypeError):
        return False
    actual = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(actual, expected)


def new_opaque_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def pkce_verifier() -> str:
    return secrets.token_urlsafe(48)


def pkce_challenge_s256_b64url(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def pkce_challenge_tiktok_hex(verifier: str) -> str:
    """TikTok Desktop Login Kit PKCE requires lowercase hex SHA-256."""
    return hashlib.sha256(verifier.encode("ascii")).hexdigest()


def verify_meta_signed_request(signed_request: str, app_secret: str) -> dict[str, object] | None:
    """Verify Meta Data Deletion Callback signed_request using HMAC-SHA256."""
    import json

    if not app_secret or "." not in signed_request:
        return None
    sig_b64, payload_b64 = signed_request.split(".", 1)
    try:
        pad_sig = sig_b64 + "=" * (-len(sig_b64) % 4)
        pad_payload = payload_b64 + "=" * (-len(payload_b64) % 4)
        sig = base64.urlsafe_b64decode(pad_sig.encode("ascii"))
        expected = hmac.new(
            app_secret.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(sig, expected):
            return None
        decoded = base64.urlsafe_b64decode(pad_payload.encode("ascii")).decode("utf-8")
        obj = json.loads(decoded)
        return obj if isinstance(obj, dict) else None
    except (ValueError, UnicodeDecodeError):
        return None


class TokenCipher:
    """Fernet symmetric cipher for encrypting OAuth tokens at rest."""

    def __init__(self, key_b64: str) -> None:
        raw = key_b64.strip()
        if not raw:
            raise ValueError("MASTER_ENCRYPTION_KEY is required.")
        self._fernet = Fernet(raw.encode("ascii"))

    @classmethod
    def generate_key(cls) -> str:
        return Fernet.generate_key().decode("ascii")

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt stored token with MASTER_ENCRYPTION_KEY.") from exc


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter against brute force & abuse."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, *, limit: int, window_seconds: float) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            return True


_SECRET_KEY_PARTS = ("password", "token", "secret", "authorization", "cookie", "key", "credential")


def sanitize_telemetry_meta(meta: dict[str, Any] | None) -> dict[str, Any]:
    """Strip any secret-like keys and bound value sizes before storing telemetry metadata."""
    if not meta:
        return {}
    cleaned: dict[str, Any] = {}
    for k, v in list(meta.items())[:20]:
        key = str(k)[:48]
        if any(part in key.lower() for part in _SECRET_KEY_PARTS):
            continue
        if isinstance(v, (bool, int, float)):
            cleaned[key] = v
        elif v is None:
            cleaned[key] = None
        else:
            cleaned[key] = str(v)[:200]
    return cleaned
