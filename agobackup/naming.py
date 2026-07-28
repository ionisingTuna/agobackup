"""Human-readable names for things on disk.

Backup folders get browsed in Explorer and Finder long after anyone
remembers what the app called them, so ``plan-1`` is not good enough. These
helpers turn organization and plan names into folder names that are still
safe as filesystem paths *and* as S3 object keys.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

MAX_SLUG_LENGTH = 60

#: Reserved device names on Windows. A folder called "con" is unopenable.
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def slugify(text: str, *, fallback: str = "unnamed") -> str:
    """A lowercase, hyphenated, filesystem-safe version of ``text``.

    Accented characters fold to ASCII rather than disappearing, so
    "Cañada Water" becomes "canada-water" and not "aada-water".
    """
    normalized = unicodedata.normalize("NFKD", text or "")
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text).strip("-").lower()
    slug = re.sub(r"-{2,}", "-", slug)[:MAX_SLUG_LENGTH].strip("-")

    if not slug:
        return fallback
    if slug in _WINDOWS_RESERVED:
        return f"{slug}-backup"
    return slug


def unique_slug(base: str, taken: Iterable[str], *, fallback: str = "unnamed") -> str:
    """``base`` slugified, with ``-2``, ``-3``... appended if it collides."""
    slug = slugify(base, fallback=fallback)
    existing = set(taken)
    if slug not in existing:
        return slug
    for suffix in range(2, 1000):
        candidate = f"{slug}-{suffix}"
        if candidate not in existing:
            return candidate
    raise ValueError(f"Could not find a free name based on {base!r}")


# ----------------------------------------------------------------------
# Keeping the stored slugs in step with the names people type
# ----------------------------------------------------------------------


def sync_organization_slug(session, organization) -> str:  # type: ignore[no-untyped-def]
    """Give an organization a folder name matching its display name."""
    from sqlalchemy import select

    from .models import Organization

    if organization.slug == slugify(organization.name, fallback="organization"):
        return organization.slug

    taken = [
        row
        for row in session.execute(select(Organization.slug)).scalars()
        if row and row != organization.slug
    ]
    organization.slug = unique_slug(organization.name, taken, fallback="organization")
    return organization.slug


def sync_plan_slug(session, plan) -> str:  # type: ignore[no-untyped-def]
    """Give a plan a folder name matching its display name.

    Renaming a plan changes where *future* snapshots are written. Existing
    ones keep the location recorded on each snapshot row, so nothing is
    orphaned or lost; the old folder simply stops growing.
    """
    from sqlalchemy import select

    from .models import BackupPlan

    if plan.slug == slugify(plan.name, fallback="backup"):
        return plan.slug

    taken = [
        row
        for row in session.execute(
            select(BackupPlan.slug).where(BackupPlan.organization_id == plan.organization_id)
        ).scalars()
        if row and row != plan.slug
    ]
    plan.slug = unique_slug(plan.name, taken, fallback="backup")
    return plan.slug
