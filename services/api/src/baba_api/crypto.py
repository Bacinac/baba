"""Symmetric encryption for at-rest secrets (AI provider API keys, etc.).

Strategy:
- Derive a 32-byte key from BABA_SECRET_KEY via HKDF-SHA256 with a fixed,
  feature-scoped info string. That way the same secret can be used to derive
  independent keys for different features without one leak collapsing the others.
- Use Fernet (AES-128-CBC + HMAC-SHA256, with timestamp). Library is mature,
  format is self-describing, and rotation is trivial (`MultiFernet`).

The encrypted ciphertext is stored as `bytea` in Postgres. The plaintext never
appears in logs or API responses — read-paths return only metadata + a masked
preview of the key.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_INFO = b"baba-ai-credentials-v1"


def _derive_fernet(secret_key: str) -> Fernet:
    raw = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_INFO,
    ).derive(secret_key.encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(raw))


def encrypt_secret(plaintext: str, secret_key: str) -> bytes:
    return _derive_fernet(secret_key).encrypt(plaintext.encode("utf-8"))


def decrypt_secret(ciphertext: bytes, secret_key: str) -> str:
    try:
        return _derive_fernet(secret_key).decrypt(ciphertext).decode("utf-8")
    except InvalidToken as e:
        raise ValueError("ciphertext is not valid (wrong key or corrupted)") from e


def mask_key(plaintext: str) -> str:
    """UI-safe preview: keep first 4 + last 4 chars, ellipsis in the middle.
    For very short keys, just stars."""
    if len(plaintext) <= 12:
        return "•" * len(plaintext)
    return f"{plaintext[:4]}…{plaintext[-4:]}"


# app_settings rows that carry a secret: the plaintext field a row written
# before sealing still holds.
_PLAINTEXT_FIELDS = {"opus": "token", "immich": "api_key"}


async def seal_plaintext_settings(pool: Any, secret_key: str) -> list[str]:
    """Seal every settings secret still stored in the clear; returns the keys sealed."""
    sealed: list[str] = []
    for key, field in _PLAINTEXT_FIELDS.items():
        async with pool.acquire() as conn, conn.transaction():
            raw = await conn.fetchval(
                "SELECT value FROM app_settings WHERE key = $1 FOR UPDATE", key
            )
            value = json.loads(raw) if isinstance(raw, str) else raw
            if not value or field not in value:
                continue
            plaintext = str(value.pop(field) or "").strip()
            if plaintext and not value.get(f"{field}_encrypted"):
                value[f"{field}_encrypted"] = encrypt_secret(plaintext, secret_key).decode("ascii")
            await conn.execute(
                "UPDATE app_settings SET value = $2::jsonb, updated_at = now() WHERE key = $1",
                key,
                json.dumps(value),
            )
            sealed.append(key)
    return sealed
