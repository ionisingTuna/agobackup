"""Never take somebody's ArcGIS Server down.

A commercial backup tool run against a customer's Enterprise site hit the
REST endpoint of every registered service, woke an ArcSOC process for each
of 1,000+ services, and brought the site down. Backups are worth nothing if
running one is an outage.

Two defences, both tested here: registered services are not touched unless
explicitly opted in, and Enterprise portals are paced far more gently than
ArcGIS Online.
"""

from __future__ import annotations

import httpx
import pytest

from agobackup.agol.inventory import InventoryItem
from agobackup.crypto import encrypt
from agobackup.db import init_db, session_scope
from agobackup.models import (
    BackupPlan,
    Organization,
    PortalKind,
    SelectionMode,
    StorageKind,
    StorageTarget,
)

HOSTED_ID = "h" * 32
REGISTERED_ID = "r" * 32
EXPORT_ID = "e" * 32

REGISTERED_URL = "https://gis.example.gov/server/rest/services/Parcels/MapServer"
HOSTED_URL = "https://services.arcgis.com/org123/arcgis/rest/services/Hydrants/FeatureServer"


# ----------------------------------------------------------------------
# Telling hosted and registered services apart
# ----------------------------------------------------------------------


def make_item(**kwargs) -> InventoryItem:
    defaults = {
        "item_id": HOSTED_ID,
        "title": "Something",
        "item_type": "Feature Service",
        "owner": "svc",
    }
    return InventoryItem(**{**defaults, "raw": {}, **kwargs})


def test_hosted_layers_are_recognised():
    item = make_item(type_keywords=["Hosted Service"], url=HOSTED_URL)
    assert item.is_hosted
    assert not item.is_registered_service
    assert item.has_data


def test_registered_services_are_recognised():
    item = make_item(item_type="Map Service", type_keywords=["Map Service"], url=REGISTERED_URL)
    assert not item.is_hosted
    assert item.is_registered_service


def test_a_feature_service_on_someone_elses_server_counts_as_registered():
    """The dangerous case: looks like a normal feature service, isn't hosted."""
    item = make_item(type_keywords=["Data"], url=REGISTERED_URL)
    assert not item.is_hosted
    assert item.is_registered_service


def test_items_without_a_url_are_not_services():
    assert not make_item(item_type="Web Map", type_keywords=["Web Map"]).is_registered_service


# ----------------------------------------------------------------------
# Pacing
# ----------------------------------------------------------------------


def organization(**kwargs) -> Organization:
    return Organization(name="Test", username="svc", password_encrypted="x", **kwargs)


def test_enterprise_portals_are_paced_far_more_gently_than_online():
    online = organization(portal_kind=PortalKind.ARCGIS_ONLINE)
    enterprise = organization(portal_kind=PortalKind.ENTERPRISE)

    assert enterprise.effective_interval_ms > online.effective_interval_ms
    assert enterprise.effective_concurrency <= online.effective_concurrency
    # One request per second, one item at a time: slow on purpose.
    assert enterprise.effective_interval_ms >= 1000
    assert enterprise.effective_concurrency == 1


def test_explicit_pacing_overrides_the_default():
    org = organization(
        portal_kind=PortalKind.ENTERPRISE, request_interval_ms=250, max_concurrent_items=4
    )
    assert org.effective_interval_ms == 250
    assert org.effective_concurrency == 4


def test_zero_means_use_the_default():
    org = organization(
        portal_kind=PortalKind.ENTERPRISE, request_interval_ms=0, max_concurrent_items=0
    )
    assert org.effective_interval_ms == Organization.ENTERPRISE_INTERVAL_MS
    assert org.effective_concurrency == Organization.ENTERPRISE_CONCURRENCY


# ----------------------------------------------------------------------
# End to end: a registered service must not be contacted
# ----------------------------------------------------------------------


class EnterprisePortal:
    """Records any request to the registered service — that's the outage."""

    def __init__(self) -> None:
        self.registered_service_hits: list[str] = []
        self.export_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path

        # Anything under /server/rest/services/ is the ArcGIS Server itself.
        # Every hit here is an ArcSOC process waking up.
        if "/server/rest/services/" in path:
            self.registered_service_hits.append(url)
            return httpx.Response(200, json={"currentVersion": 11.2})

        if path.endswith("/generateToken"):
            return httpx.Response(200, json={"token": "T0KEN", "expires": 9999999999000})
        if path.endswith("/portals/self"):
            return httpx.Response(
                200,
                json={
                    "id": "org123",
                    "name": "Enterprise Org",
                    "isPortal": True,
                    "user": {"role": "org_admin"},
                },
            )
        if path.endswith("/sharing/rest/search"):
            if int(request.url.params.get("start", 1)) > 1:
                return httpx.Response(200, json={"results": [], "nextStart": -1})
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": REGISTERED_ID,
                            "title": "Parcels (server)",
                            "type": "Feature Service",
                            "owner": "svc_backup",
                            "url": REGISTERED_URL,
                            "typeKeywords": ["Data", "Service"],
                        }
                    ],
                    "nextStart": -1,
                },
            )
        if path.endswith(f"/items/{REGISTERED_ID}"):
            return httpx.Response(
                200,
                json={
                    "id": REGISTERED_ID,
                    "title": "Parcels (server)",
                    "type": "Feature Service",
                    "owner": "svc_backup",
                    "url": REGISTERED_URL,
                    "typeKeywords": ["Data", "Service"],
                },
            )
        if path.endswith("/data"):
            return httpx.Response(200, json={})
        if path.endswith("/groups"):
            return httpx.Response(200, json={"admin": [], "member": [], "other": []})
        if path.endswith("/relatedItems"):
            return httpx.Response(200, json={"relatedItems": []})
        if path.endswith("/resources"):
            return httpx.Response(200, json={"total": 0, "resources": [], "nextStart": -1})
        if path.endswith("/export"):
            self.export_calls += 1
            return httpx.Response(200, json={"exportItemId": EXPORT_ID, "jobId": "job1"})

        return httpx.Response(200, json={"error": {"code": 400, "message": f"unhandled {path}"}})


@pytest.fixture
def enterprise_plan(tmp_path, monkeypatch) -> tuple[int, EnterprisePortal]:
    from agobackup.agol.client import AgolClient
    from agobackup.backup import runner
    from agobackup.config import get_settings

    init_db()
    fake = EnterprisePortal()

    def factory(*args, **kwargs):
        kwargs.pop("client", None)
        kwargs["min_interval"] = 0  # don't actually sleep through the test
        kwargs["max_retries"] = 0
        return AgolClient(
            *args, client=httpx.Client(transport=httpx.MockTransport(fake)), **kwargs
        )

    monkeypatch.setattr(runner, "AgolClient", factory)

    with session_scope() as session:
        org = Organization(
            name="Enterprise Org",
            portal_url="https://gis.example.gov/portal",
            username="svc_backup",
            password_encrypted=encrypt("hunter2", get_settings().secret_key),
            portal_kind=PortalKind.ENTERPRISE,
            org_id="org123",
        )
        target = StorageTarget(name=f"ent-repo-{tmp_path.name}", kind=StorageKind.LOCAL)
        target.config = {"path": str(tmp_path / "repo")}
        session.add_all([org, target])
        session.flush()
        plan = BackupPlan(
            name="Enterprise nightly",
            organization_id=org.id,
            storage_target_id=target.id,
            selection_mode=SelectionMode.ALL,
            include_data=True,
            schedule_cron=None,
            enabled=False,
        )
        session.add(plan)
        session.flush()
        return plan.id, fake


def test_registered_services_are_never_contacted_by_default(enterprise_plan):
    """The whole point: back up the item, don't wake the server."""
    from agobackup.backup.runner import run_plan
    from agobackup.models import Snapshot, SnapshotItem

    plan_id, portal = enterprise_plan
    snapshot_id = run_plan(plan_id, trigger="test")

    assert portal.registered_service_hits == []
    assert portal.export_calls == 0

    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        assert snapshot.item_count == 1
        assert snapshot.failed_count == 0
        item = (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == snapshot_id)
            .one()
        )
        # The item definition is still captured — only its data is skipped.
        assert item.method == "external-not-read"
        assert item.data_key is None


def test_the_skipped_services_are_named(enterprise_plan):
    """"2 services were skipped" isn't actionable; which two, and on whose
    server, is."""
    from agobackup.backup.runner import run_plan
    from agobackup.models import LogLine

    plan_id, _ = enterprise_plan
    snapshot_id = run_plan(plan_id, trigger="test")

    with session_scope() as session:
        log = "\n".join(
            line.message
            for line in session.query(LogLine).filter(LogLine.snapshot_id == snapshot_id)
        )

    assert "Parcels (server)" in log  # named, not just counted
    assert "gis.example.gov" in log  # and attributed to a server


def test_services_are_grouped_by_server():
    from agobackup.agol.inventory import InventoryItem
    from agobackup.backup.runner import describe_external_services

    items = [
        InventoryItem("1" * 32, "Zoning", "Map Service", "svc", url="https://a.example/x/rest/s"),
        InventoryItem("2" * 32, "Parcels", "Map Service", "svc", url="https://a.example/x/rest/s"),
        InventoryItem("3" * 32, "Wells", "Map Service", "svc", url="https://b.example/x/rest/s"),
    ]

    lines = "\n".join(describe_external_services(items))

    assert "On a.example (2 item(s))" in lines
    assert "On b.example (1 item(s))" in lines
    # Alphabetical within a server, so the list is scannable.
    assert lines.index("Parcels") < lines.index("Zoning")


def test_a_very_long_list_is_summarised_not_dumped():
    from agobackup.agol.inventory import InventoryItem
    from agobackup.backup.runner import MAX_NAMED_SERVICES, describe_external_services

    items = [
        InventoryItem(str(i) * 32, f"Layer {i:03d}", "Map Service", "svc", url="https://a.example/s")
        for i in range(MAX_NAMED_SERVICES + 10)
    ]

    lines = describe_external_services(items)

    assert any("and 10 more" in line for line in lines)
    assert len(lines) == MAX_NAMED_SERVICES + 2  # header + names + the summary


def test_the_run_log_says_why_data_was_skipped(enterprise_plan):
    from agobackup.backup.runner import run_plan
    from agobackup.models import LogLine

    plan_id, _ = enterprise_plan
    snapshot_id = run_plan(plan_id, trigger="test")

    with session_scope() as session:
        messages = " ".join(
            line.message
            for line in session.query(LogLine).filter(LogLine.snapshot_id == snapshot_id)
        )
    assert "server agobackup" in messages and "doesn't host" in messages
    assert "ArcGIS Enterprise portal" in messages  # pacing was announced


def test_opting_in_does_contact_the_service(enterprise_plan):
    """The escape hatch works — it just isn't the default."""
    from agobackup.backup.runner import run_plan

    plan_id, portal = enterprise_plan
    with session_scope() as session:
        session.get(BackupPlan, plan_id).include_registered_services = True

    run_plan(plan_id, trigger="test")

    assert portal.export_calls == 1
