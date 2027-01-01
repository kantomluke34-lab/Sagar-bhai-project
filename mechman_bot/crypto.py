"""Symmetric encryption helpers for storing WhatsApp Business Tokens at rest."""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


def _derive_fernet(secret_material: str) -> Fernet:
    raw = secret_material.strip()
    if not raw:
        raise ValueError("TOKEN_ENCRYPTION_KEY (or fallback secret) is required to encrypt tokens")
    # Accept a native 44-char urlsafe base64 Fernet key directly, or derive a 32-byte key.
    try:
        decoded = base64.urlsafe_b64decode(raw.encode("ascii"))
        if len(decoded) == 32:
            return Fernet(raw.encode("ascii"))
    except Exception:
        pass
    if len(raw) < 16:
        raise ValueError("TOKEN_ENCRYPTION_KEY must be at least 16 characters")
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_token(plaintext: str, secret_material: str) -> str:
    token = plaintext.strip()
    if not token:
        raise ValueError("Access token cannot be empty")
    return _derive_fernet(secret_material).encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_token(ciphertext: str, secret_material: str) -> str:
    if not ciphertext:
        raise ValueError("Encrypted token is empty")
    try:
        return _derive_fernet(secret_material).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Stored WhatsApp token could not be decrypted with the current key") from exc
