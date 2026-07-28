"""Folder names people will read in Explorer a year from now."""

from __future__ import annotations

import pytest

from agobackup.backup.runner import snapshot_key
from agobackup.naming import MAX_SLUG_LENGTH, slugify, unique_slug


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Riverside County", "riverside-county"),
        ("Nightly — everything", "nightly-everything"),
        ("City of Example, CA", "city-of-example-ca"),
        ("  Weekly / Water   Utilities ", "weekly-water-utilities"),
        ("Cañada Water", "canada-water"),
        ("2026 Q3", "2026-q3"),
    ],
)
def test_slugify(text: str, expected: str):
    assert slugify(text) == expected


def test_slug_is_safe_as_a_path_and_an_s3_key():
    hostile = 'My "Plan": C:\\bad/path *?<>|'
    slug = slugify(hostile)
    assert all(char.isalnum() or char == "-" for char in slug)
    assert not slug.startswith("-") and not slug.endswith("-")


def test_empty_and_symbol_only_names_get_a_fallback():
    assert slugify("") == "unnamed"
    assert slugify("***") == "unnamed"
    assert slugify("", fallback="backup") == "backup"


def test_windows_reserved_names_are_avoided():
    """A folder called CON cannot be opened on Windows."""
    assert slugify("CON") == "con-backup"
    assert slugify("lpt1") == "lpt1-backup"


def test_long_names_are_truncated_cleanly():
    slug = slugify("A " * 200)
    assert len(slug) <= MAX_SLUG_LENGTH
    assert not slug.endswith("-")


def test_collisions_get_a_numeric_suffix():
    assert unique_slug("Nightly", []) == "nightly"
    assert unique_slug("Nightly", ["nightly"]) == "nightly-2"
    assert unique_slug("Nightly", ["nightly", "nightly-2"]) == "nightly-3"


def test_snapshot_key_is_readable():
    from datetime import UTC, datetime

    moment = datetime(2026, 7, 28, 0, 12, tzinfo=UTC)
    key = snapshot_key("riverside", "nightly-everything", moment, 14, "America/Los_Angeles")
    assert key == "riverside/nightly-everything/2026-07-27_1712-14"


def test_snapshot_key_uses_the_plans_timezone():
    """A folder stamped 00:12 for a backup watched running at 17:12 is a
    support ticket waiting to happen."""
    from datetime import UTC, datetime

    moment = datetime(2026, 7, 28, 0, 12, tzinfo=UTC)
    local = snapshot_key("o", "p", moment, 1, "America/Los_Angeles")
    utc = snapshot_key("o", "p", moment, 1, "UTC")
    assert "2026-07-27_1712" in local
    assert "2026-07-28_0012" in utc


def test_snapshot_keys_sort_chronologically():
    from datetime import UTC, datetime, timedelta

    base = datetime(2026, 7, 28, 0, 0, tzinfo=UTC)
    keys = [
        snapshot_key("org", "plan", base + timedelta(hours=i), i, "UTC") for i in range(1, 24)
    ]
    assert keys == sorted(keys)


def test_snapshot_key_survives_missing_slugs():
    from datetime import UTC, datetime

    key = snapshot_key("", "", datetime(2026, 7, 28, tzinfo=UTC), 3, "UTC")
    assert key.startswith("organization/backup/")
