from __future__ import annotations

from agobackup.backup.manifest import Manifest, ManifestItem


def build() -> Manifest:
    manifest = Manifest.new(
        plan_id=1,
        plan_name="Nightly",
        snapshot_key="plan-1/2026-07-27T020000Z",
        portal_url="https://example.maps.arcgis.com",
        org_id="abc123",
        version="0.1.0",
    )
    manifest.add(
        ManifestItem(
            item_id="a" * 32,
            title="Hydrants",
            item_type="Feature Service",
            owner="gisadmin",
            data_bytes=2048,
            data_sha256="deadbeef",
            feature_count=1200,
            method="export",
        )
    )
    manifest.add(
        ManifestItem(
            item_id="b" * 32,
            title="Broken layer",
            item_type="Feature Service",
            owner="gisadmin",
            status="failed",
            error="export timed out",
        )
    )
    return manifest


def test_totals_are_computed():
    manifest = build()
    manifest.finalize()
    assert manifest.totals["items"] == 2
    assert manifest.totals["ok"] == 1
    assert manifest.totals["failed"] == 1
    assert manifest.totals["bytes"] == 2048
    assert manifest.totals["features"] == 1200


def test_roundtrips_through_json():
    manifest = build()
    manifest.finalize()
    restored = Manifest.from_json(manifest.to_json())
    assert restored.plan_name == "Nightly"
    assert len(restored.items) == 2
    assert restored.items[0].feature_count == 1200
    assert restored.totals == manifest.totals


def test_feature_count_is_recorded_for_verification():
    """A zip that opens but holds zero features is a silent total failure."""
    manifest = build()
    hydrants = manifest.items[0]
    assert hydrants.feature_count == 1200
    assert hydrants.data_sha256
