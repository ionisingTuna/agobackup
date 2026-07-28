from __future__ import annotations

import pytest

from agobackup.crypto import DecryptionError, decrypt, encrypt, hash_password, verify_password


def test_password_roundtrip():
    stored = hash_password("correct horse battery staple")
    assert verify_password("correct horse battery staple", stored)
    assert not verify_password("wrong", stored)


def test_hashes_are_salted():
    assert hash_password("same") != hash_password("same")


def test_malformed_hash_is_rejected_not_crashed():
    assert not verify_password("anything", "not-a-real-hash")
    assert not verify_password("anything", "bcrypt$1$2$3$4$5")


def test_credential_roundtrip():
    ciphertext = encrypt("s3cret-password", "my-secret-key")
    assert ciphertext != "s3cret-password"
    assert decrypt(ciphertext, "my-secret-key") == "s3cret-password"


def test_changing_the_secret_key_makes_credentials_unreadable():
    """Documented behaviour — surfaced in the UI, so pin it here."""
    ciphertext = encrypt("s3cret", "original-key")
    with pytest.raises(DecryptionError):
        decrypt(ciphertext, "rotated-key")
