"""Item history and diffs.

The value here is entirely in readability: a diff that says "element 3
changed" is worse than no diff at all, because somebody has to go and work
out what element 3 was. So these tests are mostly about whether the output
names things the way a GIS analyst would.
"""

from __future__ import annotations

import pytest

from agobackup.history import Diff, _walk, compare, item_history


def diff_of(before, after) -> Diff:
    diff = Diff()
    _walk(before, after, "", diff)
    return diff


def paths(diff: Diff, kind: str | None = None) -> list[str]:
    return [c.path for c in diff.changes if kind is None or c.kind == kind]


# ----------------------------------------------------------------------
# Naming things
# ----------------------------------------------------------------------


def test_layers_are_named_not_numbered():
    """"The Parcels layer changed", not "operationalLayers → #3 changed"."""
    before = {"operationalLayers": [{"id": "a", "title": "Parcels", "opacity": 1}]}
    after = {"operationalLayers": [{"id": "a", "title": "Parcels", "opacity": 0.5}]}

    diff = diff_of(before, after)

    assert paths(diff) == ["operationalLayers → Parcels → opacity"]
    assert diff.changes[0].before == "1"
    assert diff.changes[0].after == "0.5"


def test_a_removed_layer_is_reported_by_name():
    before = {
        "operationalLayers": [{"id": "a", "title": "Parcels"}, {"id": "b", "title": "Zoning"}]
    }
    after = {"operationalLayers": [{"id": "a", "title": "Parcels"}]}

    diff = diff_of(before, after)

    assert paths(diff, "removed") == ["operationalLayers → Zoning"]
    assert not diff.changed


def test_an_added_layer_is_reported_by_name():
    before = {"operationalLayers": [{"id": "a", "title": "Parcels"}]}
    after = {"operationalLayers": [{"id": "a", "title": "Parcels"}, {"id": "b", "title": "Wells"}]}

    diff = diff_of(before, after)
    assert paths(diff, "added") == ["operationalLayers → Wells"]


def test_reordering_layers_is_not_reported_as_rewriting_them():
    """Positional diffing would claim every layer changed. It didn't."""
    before = {
        "operationalLayers": [{"id": "a", "title": "Parcels"}, {"id": "b", "title": "Zoning"}]
    }
    after = {
        "operationalLayers": [{"id": "b", "title": "Zoning"}, {"id": "a", "title": "Parcels"}]
    }

    diff = diff_of(before, after)

    assert not diff.added
    assert not diff.removed
    # Both moved, and that's all it should say.
    assert all("position" in (c.before or "") for c in diff.changed)
    assert len(diff.changed) == 2


def test_identical_documents_produce_nothing():
    document = {"operationalLayers": [{"id": "a", "title": "Parcels", "opacity": 1}]}
    assert diff_of(document, dict(document)).is_empty


def test_noise_fields_are_ignored():
    """A save that only bumped a timestamp isn't a change worth reporting."""
    before = {"title": "Map", "modified": 1753600000000}
    after = {"title": "Map", "modified": 1753699999999}
    assert diff_of(before, after).is_empty


def test_nested_changes_keep_a_readable_trail():
    before = {"widgets": [{"name": "Legend", "config": {"position": "left"}}]}
    after = {"widgets": [{"name": "Legend", "config": {"position": "right"}}]}

    diff = diff_of(before, after)
    assert paths(diff) == ["widgets → Legend → config → position"]


def test_lists_without_identities_fall_back_to_positions():
    diff = diff_of({"tags": ["a", "b"]}, {"tags": ["a", "c"]})
    assert paths(diff) == ["tags → #2"]


def test_long_values_are_truncated_not_dumped():
    before = {"note": "x" * 5000}
    after = {"note": "y" * 5000}
    diff = diff_of(before, after)
    assert len(diff.changes[0].after) < 400
    assert diff.changes[0].after.endswith("...")


def test_a_whole_document_replacement_is_still_readable():
    diff = diff_of({"a": 1}, {"b": 2})
    assert set(paths(diff, "removed")) == {"a"}
    assert set(paths(diff, "added")) == {"b"}


# ----------------------------------------------------------------------
# History across backups
# ----------------------------------------------------------------------


def test_history_flags_only_the_captures_that_changed(portal, plan: int):
    """The point of the list: see at a glance when something actually moved."""
    from conftest import WEBMAP_ID

    from agobackup.backup.runner import run_plan
    from agobackup.db import session_scope
    from agobackup.models import BackupPlan, SnapshotItem

    with session_scope() as session:
        backup_plan = session.get(BackupPlan, plan)
        backup_plan.keep_daily = 0
        backup_plan.keep_weekly = 0
        backup_plan.keep_monthly = 0

    first = run_plan(plan, trigger="test")
    second = run_plan(plan, trigger="test")  # nothing changed in between

    # Pretend the map was edited before a third run.
    third = run_plan(plan, trigger="test")
    with session_scope() as session:
        item = (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == third, SnapshotItem.item_id == WEBMAP_ID)
            .one()
        )
        item.definition_sha256 = "different" + "0" * 55

    # Scoped to this plan: other tests back up the same item ids into the
    # shared database, and this assertion is about ordering.
    history = item_history(WEBMAP_ID, plan_id=plan)
    by_snapshot = {entry.snapshot_id: entry for entry in history}

    assert by_snapshot[third].definition_changed is True
    assert by_snapshot[second].definition_changed is False
    assert by_snapshot[first].first_seen is True
    assert [entry.snapshot_id for entry in history] == [third, second, first]


def test_history_is_empty_for_an_unknown_item():
    assert item_history("z" * 32) == []


def test_comparing_captures_of_a_real_backup(portal, plan: int):
    from conftest import WEBMAP_ID

    from agobackup.backup.runner import run_plan
    from agobackup.db import session_scope
    from agobackup.models import BackupPlan

    with session_scope() as session:
        backup_plan = session.get(BackupPlan, plan)
        backup_plan.keep_daily = 0
        backup_plan.keep_weekly = 0
        backup_plan.keep_monthly = 0

    first = run_plan(plan, trigger="test")
    second = run_plan(plan, trigger="test")

    diff = compare(first, second, WEBMAP_ID)
    assert diff.is_empty
    assert "identical" in diff.note


def test_comparing_an_item_with_no_saved_configuration(portal, plan: int):
    from conftest import ITEM_ID

    from agobackup.backup.runner import run_plan

    snapshot_id = run_plan(plan, trigger="test")
    diff = compare(snapshot_id, snapshot_id, ITEM_ID)
    assert diff.is_empty
    assert diff.note is not None


@pytest.mark.parametrize("value", [None, 0, "", [], {}])
def test_diffing_survives_awkward_values(value):
    diff_of({"k": value}, {"k": "something"})
    diff_of({"k": "something"}, {"k": value})
