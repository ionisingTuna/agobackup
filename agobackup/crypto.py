"""Credential encryption and password hashing.

ArcGIS Online has no long-lived unattended credential that can perform the
portal ``export`` operation (API keys cannot hold admin privileges), so this
tool has to store a real username and password. That obliges us to encrypt
them at rest with a key that lives outside the database.

Password hashing uses :func:`hashlib.scrypt` from the standard library
deliberately, so there is no third-party password library to rot.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os

from cryptography.fernet import Fernet, InvalidToken

_SCRYPT_N = 2**15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32

#: OpenSSL defaults scrypt's memory ceiling to 32 MiB, and these parameters
#: need exactly 128 * N * r = 32 MiB, which trips the limit. Pass an explicit
#: ceiling rather than weakening the parameters.
_SCRYPT_MAXMEM = 128 * _SCRYPT_N * _SCRYPT_R * 2


class DecryptionError(RuntimeError):
    """Raised when stored ciphertext cannot be read with the current key."""


def _fernet(secret_key: str) -> Fernet:
    # Fernet needs exactly 32 url-safe base64 bytes; derive deterministically
    # so operators can supply any-length secrets.
    digest = hashlib.sha256(secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(plaintext: str, secret_key: str) -> str:
    return _fernet(secret_key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str, secret_key: str) -> str:
    try:
        return _fernet(secret_key).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:  # pragma: no cover - defensive
        raise DecryptionError(
            "Stored credential could not be decrypted. This usually means "
            "AGOBACKUP_SECRET_KEY changed since the credential was saved."
        ) from exc


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, dk_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(bytes.fromhex(dk_hex)),
            maxmem=128 * int(n) * int(r) * 2,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), dk_hex)
