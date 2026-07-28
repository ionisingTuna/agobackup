"""Nobody should have to run a shell command before the app will start.

The quick start used to ask for `openssl rand -hex 32` piped through `sed`,
which works on Linux, needs a different `sed -i` on macOS, and does not exist
on Windows at all. So the app generates its own key instead. What these tests
pin down is that the key survives a restart, that two installs do not share
one, and that a key an operator supplied is never quietly replaced.
"""

from __future__ import annotations

from pathlib import Path

from agobackup.config import (
    PLACEHOLDER_SECRETS,
    SECRET_FILENAME,
    build_settings,
    load_or_create_secret,
)
from agobackup.crypto import decrypt, encrypt


def test_a_key_is_created_when_there_is_none(tmp_path: Path):
    key = load_or_create_secret(tmp_path)

    assert key
    assert (tmp_path / SECRET_FILENAME).read_text(encoding="utf-8").strip() == key


def test_the_same_key_comes_back_next_time(tmp_path: Path):
    """A new key on every restart would orphan every stored credential."""
    first = load_or_create_secret(tmp_path)
    second = load_or_create_secret(tmp_path)

    assert first == second


def test_the_key_survives_a_round_trip_through_encryption(tmp_path: Path):
    key = load_or_create_secret(tmp_path)

    assert decrypt(encrypt("hunter2", key), key) == "hunter2"


def test_the_data_folder_is_created_if_it_is_missing(tmp_path: Path):
    nested = tmp_path / "does" / "not" / "exist"

    key = load_or_create_secret(nested)

    assert (nested / SECRET_FILENAME).exists()
    assert key


def test_the_generated_key_is_long_enough_to_be_worth_having(tmp_path: Path):
    key = load_or_create_secret(tmp_path)

    assert len(key) >= 64  # 32 bytes, hex encoded
    assert key not in PLACEHOLDER_SECRETS


def test_two_installs_do_not_share_a_key(tmp_path: Path):
    assert load_or_create_secret(tmp_path / "a") != load_or_create_secret(tmp_path / "b")


def test_a_configured_key_is_used_as_given(tmp_path: Path, monkeypatch):
    """An operator who supplies a key expects that key, not one we invented."""
    monkeypatch.setenv("AGOBACKUP_SECRET_KEY", "a-key-i-manage-myself")
    monkeypatch.setenv("AGOBACKUP_DATA_DIR", str(tmp_path))

    settings = _fresh_settings()

    assert settings.secret_key == "a-key-i-manage-myself"
    assert not (tmp_path / SECRET_FILENAME).exists(), "wrote a key file it had no use for"


def test_no_configured_key_means_one_is_generated(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGOBACKUP_SECRET_KEY", "")
    monkeypatch.setenv("AGOBACKUP_DATA_DIR", str(tmp_path))

    settings = _fresh_settings()

    assert settings.secret_key_generated
    assert settings.secret_key == (tmp_path / SECRET_FILENAME).read_text().strip()


def test_a_placeholder_key_is_kept_but_flagged(tmp_path: Path, monkeypatch):
    """Replacing it would silently orphan credentials already encrypted with it.

    An install that has been running on the old .env.example value has real
    passwords stored under that key. Swapping in a generated one would make
    them undecryptable, so the value stands and the UI says it is unsafe.
    """
    placeholder = "changeme-generate-with-openssl-rand-hex-32"
    monkeypatch.setenv("AGOBACKUP_SECRET_KEY", placeholder)
    monkeypatch.setenv("AGOBACKUP_DATA_DIR", str(tmp_path))

    settings = _fresh_settings()

    assert settings.secret_key == placeholder
    assert settings.secret_is_default
    assert not settings.secret_key_generated


def test_a_generated_key_is_not_flagged_as_insecure(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGOBACKUP_SECRET_KEY", "")
    monkeypatch.setenv("AGOBACKUP_DATA_DIR", str(tmp_path))

    assert not _fresh_settings().secret_is_default


def _fresh_settings():
    """The real resolution path, without poisoning the app-wide settings cache."""
    return build_settings()
