"""Fernet-encrypted token and session-URI storage backed by OS keyring."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

import keyring
from cryptography.fernet import Fernet, InvalidToken

from autoposter.core.models import AccountStatus
from autoposter.core.schedule import format_utc, parse_utc
from autoposter.db import repo
from autoposter.logging_setup import register_secret

KEYRING_SERVICE = "autoposter"
KEYRING_USERNAME = "fernet-master-key-v1"


class KeyringUnavailableError(RuntimeError):
    """Raised when the OS keyring cannot be accessed (never falls back to plaintext)."""


class TokenDecryptError(RuntimeError):
    """Raised when ciphertext cannot be decrypted (e.g. DB restored on another PC)."""


class KeyProvider(Protocol):
    """Abstraction so unit tests avoid mutating the real Windows Credential Manager."""

    def get_or_create_key(self) -> bytes: ...


class OSKeyringProvider:
    """Stores a single Fernet key inside the OS keyring."""

    def __init__(
        self,
        service: str = KEYRING_SERVICE,
        username: str = KEYRING_USERNAME,
    ) -> None:
        self._service = service
        self._username = username

    def get_or_create_key(self) -> bytes:
        try:
            existing = keyring.get_password(self._service, self._username)
            if existing:
                return existing.encode("ascii")
            new_key = Fernet.generate_key()
            keyring.set_password(self._service, self._username, new_key.decode("ascii"))
            # Read back immediately to guarantee persistence works.
            verified = keyring.get_password(self._service, self._username)
            if verified != new_key.decode("ascii"):
                raise KeyringUnavailableError(
                    "OS keyring did not persist the encryption key. "
                    "Verify Windows Credential Manager is enabled for your user."
                )
            return new_key
        except KeyringUnavailableError:
            raise
        except Exception as exc:
            raise KeyringUnavailableError(
                f"OS keyring is unavailable ({type(exc).__name__}: {exc}). "
                "Run inside an interactive user session with Credential Manager enabled. "
                "Refusing to fall back to plaintext token storage."
            ) from exc


class InMemoryKeyProvider:
    """Test-only key provider generating an ephemeral Fernet key."""

    def __init__(self, key: bytes | None = None) -> None:
        self._key = key or Fernet.generate_key()

    def get_or_create_key(self) -> bytes:
        return self._key


@dataclass(frozen=True, slots=True)
class StoredToken:
    account_id: int
    kind: str
    access_token: str
    refresh_token: str | None
    scopes: str
    access_expires_at: str | None
    refresh_expires_at: str | None
    updated_at: str

    def is_access_expired(self, now: datetime, *, skew_seconds: int = 120) -> bool:
        if self.access_expires_at is None:
            return False
        expiry = parse_utc(self.access_expires_at)
        return (expiry - now).total_seconds() <= skew_seconds


class TokenCipher:
    """Encrypts and decrypts OAuth tokens and upload session URIs using Fernet."""

    def __init__(self, key_provider: KeyProvider | None = None) -> None:
        self._provider: KeyProvider = key_provider or OSKeyringProvider()
        self._fernet: Fernet | None = None

    def _get_fernet(self) -> Fernet:
        if self._fernet is None:
            key = self._provider.get_or_create_key()
            self._fernet = Fernet(key)
        return self._fernet

    def encrypt_str(self, plaintext: str) -> bytes:
        register_secret(plaintext)
        return self._get_fernet().encrypt(plaintext.encode("utf-8"))

    def decrypt_str(self, token_enc: bytes) -> str:
        try:
            plaintext = self._get_fernet().decrypt(token_enc).decode("utf-8")
        except InvalidToken as exc:
            raise TokenDecryptError(
                "Could not decrypt stored credentials with the local keyring key. "
                "If this database backup was restored on another PC, please reconnect "
                "the account."
            ) from exc
        register_secret(plaintext)
        return plaintext


class TokenStore:
    """High-level encrypted token & session store with per-account refresh locking."""

    def __init__(self, db_path: Path, cipher: TokenCipher | None = None) -> None:
        self._db_path = db_path
        self._cipher = cipher or TokenCipher()
        self._refresh_locks: dict[int, asyncio.Lock] = {}

    @property
    def cipher(self) -> TokenCipher:
        return self._cipher

    def lock_for_account(self, account_id: int) -> asyncio.Lock:
        lock = self._refresh_locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._refresh_locks[account_id] = lock
        return lock

    def save_token(
        self,
        *,
        account_id: int,
        kind: str,
        access_token: str,
        refresh_token: str | None,
        scopes: str,
        access_expires_at: str | None,
        refresh_expires_at: str | None,
        now_utc: str,
        mark_connected: bool = True,
    ) -> None:
        """Encrypt and persist a token pair atomically before it is used."""
        access_enc = self._cipher.encrypt_str(access_token)
        refresh_enc = self._cipher.encrypt_str(refresh_token) if refresh_token is not None else None
        repo.save_oauth_token(
            self._db_path,
            account_id=account_id,
            kind=kind,
            access_token_enc=access_enc,
            refresh_token_enc=refresh_enc,
            scopes=scopes,
            access_expires_at=access_expires_at,
            refresh_expires_at=refresh_expires_at,
            now_utc=now_utc,
            account_status=AccountStatus.CONNECTED if mark_connected else None,
        )

    def get_token(self, account_id: int, kind: str = "user") -> StoredToken | None:
        row = repo.get_oauth_token(self._db_path, account_id, kind)
        if row is None:
            return None
        access = self._cipher.decrypt_str(row["access_token_enc"])
        refresh = (
            self._cipher.decrypt_str(row["refresh_token_enc"])
            if row["refresh_token_enc"] is not None
            else None
        )
        return StoredToken(
            account_id=account_id,
            kind=kind,
            access_token=access,
            refresh_token=refresh,
            scopes=row["scopes"],
            access_expires_at=row["access_expires_at"],
            refresh_expires_at=row["refresh_expires_at"],
            updated_at=row["updated_at"],
        )

    def encrypt_session_uri(self, uri: str) -> bytes:
        return self._cipher.encrypt_str(uri)

    def decrypt_session_uri(self, uri_enc: bytes | None) -> str | None:
        if uri_enc is None:
            return None
        return self._cipher.decrypt_str(uri_enc)

    def mark_reauth_required(
        self,
        account_id: int,
        *,
        now: datetime,
        message: str,
    ) -> int:
        now_utc = format_utc(now)
        return repo.pause_account_for_reauth(
            self._db_path,
            account_id=account_id,
            now_utc=now_utc,
            message=message,
        )
