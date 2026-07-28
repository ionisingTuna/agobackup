"""Upgrades must never lose somebody's backup history.

These exercise the two awkward paths: a database created by an older build
that never used Alembic, and one already under Alembic control.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, text

REPO_ROOT = Path(__file__).resolve().parent.parent
BASELINE = "7b8fd0a07226"


def alembic_config(url: str) -> Config:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    return config


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'agobackup.sqlite').as_posix()}"


def seed_pre_slug_database(url: str) -> None:
    """A database as an older build left it: baseline schema, real rows."""
    config = alembic_config(url)
    command.upgrade(config, BASELINE)
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO organizations (id, name, portal_url, username, "
                "password_encrypted, is_admin_account, enabled, created_at) "
                "VALUES (1, 'Riverside County', 'https://riverside.maps.arcgis.com', "
                "'svc', 'x', 1, 1, '2026-07-27 00:00:00')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO storage_targets (id, name, kind, config_json, created_at) "
                "VALUES (1, 'Local backups', 'LOCAL', '{}', '2026-07-27 00:00:00')"
            )
        )
        for plan_id, name in ((1, "Nightly — everything"), (2, "Nightly — everything")):
            connection.execute(
                text(
                    "INSERT INTO backup_plans (id, name, organization_id, storage_target_id, "
                    "selection_mode, include_data, data_format, allow_query_fallback, "
                    "skip_unchanged, timezone_name, enabled, keep_last, keep_daily, "
                    "keep_weekly, keep_monthly, keep_yearly, created_at) "
                    "VALUES (:id, :name, 1, 1, 'ALL', 1, 'File Geodatabase', 1, 1, 'UTC', 1, "
                    "0, 7, 4, 12, 0, '2026-07-27 00:00:00')"
                ),
                {"id": plan_id, "name": name},
            )
        connection.execute(
            text(
                "INSERT INTO snapshots (id, plan_id, key_prefix, status, trigger, started_at, "
                "item_count, failed_count, bytes_written, bytes_reused) "
                "VALUES (1, 1, 'plan-1/2026-07-27T171200Z-1', 'SUCCESS', 'manual', "
                "'2026-07-27 17:12:00', 12, 0, 4096, 0)"
            )
        )
    engine.dispose()


def test_upgrade_backfills_folder_names(db_url: str):
    seed_pre_slug_database(db_url)
    command.upgrade(alembic_config(db_url), "head")

    engine = create_engine(db_url)
    with engine.connect() as connection:
        org_slug = connection.execute(text("SELECT slug FROM organizations WHERE id = 1")).scalar()
        plan_slugs = [
            row[0]
            for row in connection.execute(text("SELECT slug FROM backup_plans ORDER BY id"))
        ]
    engine.dispose()

    assert org_slug == "riverside-county"
    # Two plans share a name; the second must not collide with the first.
    assert plan_slugs == ["nightly-everything", "nightly-everything-2"]


def test_upgrade_preserves_existing_snapshots(db_url: str):
    """Old snapshots keep pointing at where they were actually written."""
    seed_pre_slug_database(db_url)
    command.upgrade(alembic_config(db_url), "head")

    engine = create_engine(db_url)
    with engine.connect() as connection:
        rows = list(connection.execute(text("SELECT key_prefix, item_count FROM snapshots")))
    engine.dispose()

    assert rows == [("plan-1/2026-07-27T171200Z-1", 12)]


def test_adopting_a_database_with_no_version_table(db_url: str):
    """The path a pre-Alembic install takes: stamp the baseline, then migrate.

    Older builds created their tables with ``create_all`` and never wrote an
    ``alembic_version`` row, so the upgrade has to recognise that shape and
    adopt it rather than refusing or starting over.
    """
    seed_pre_slug_database(db_url)

    engine = create_engine(db_url)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
    with engine.connect() as connection:
        assert MigrationContext.configure(connection).get_current_revision() is None

    config = alembic_config(db_url)
    command.stamp(config, BASELINE)
    command.upgrade(config, "head")

    with engine.connect() as connection:
        revision = MigrationContext.configure(connection).get_current_revision()
        columns = [
            row[1] for row in connection.execute(text("PRAGMA table_info(organizations)"))
        ]
    engine.dispose()

    assert revision is not None
    assert "slug" in columns


def test_upgrade_seeds_the_activity_log_from_existing_snapshots(db_url: str):
    """Upgrading shouldn't present an empty history for backups you still have.

    Only what can be read off a real row is written — no invented deletions
    for backups that disappeared before this table existed.
    """
    seed_pre_slug_database(db_url)
    command.upgrade(alembic_config(db_url), "head")

    engine = create_engine(db_url)
    with engine.connect() as connection:
        rows = list(
            connection.execute(
                text("SELECT kind, snapshot_id, plan_name, actor, summary FROM events")
            )
        )
    engine.dispose()

    kinds = [row[0] for row in rows]
    assert "SNAPSHOT_STARTED" in kinds
    assert "SNAPSHOT_DELETED" not in kinds, "a deletion was invented, not observed"
    assert all(row[1] == 1 for row in rows)
    assert all(row[2] == "Nightly — everything" for row in rows)
    assert all(row[3] == "you" for row in rows)  # the seeded run was manual


def test_downgrade_is_possible(db_url: str):
    seed_pre_slug_database(db_url)
    config = alembic_config(db_url)
    command.upgrade(config, "head")
    command.downgrade(config, BASELINE)

    engine = create_engine(db_url)
    with engine.connect() as connection:
        columns = [row[1] for row in connection.execute(text("PRAGMA table_info(backup_plans)"))]
        snapshots = connection.execute(text("SELECT COUNT(*) FROM snapshots")).scalar()
    engine.dispose()

    assert "slug" not in columns
    assert snapshots == 1  # history survives a rollback
