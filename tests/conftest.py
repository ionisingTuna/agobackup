from __future__ import annotations

import os
import re
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path

import httpx
import pytest

# Point the application at a throwaway directory before anything imports
# settings, so tests never touch a real repository.
_TMP = Path(tempfile.mkdtemp(prefix="agobackup-tests-"))
os.environ.setdefault("AGOBACKUP_DATA_DIR", str(_TMP / "data"))
os.environ.setdefault("AGOBACKUP_BACKUP_DIR", str(_TMP / "backups"))
os.environ.setdefault("AGOBACKUP_SECRET_KEY", "test-secret-key")

from agobackup.crypto import encrypt  # noqa: E402
from agobackup.db import init_db, session_scope  # noqa: E402
from agobackup.models import (  # noqa: E402
    BackupPlan,
    Organization,
    SelectionMode,
    StorageKind,
    StorageTarget,
)


@pytest.fixture
def tmp_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


# ----------------------------------------------------------------------
# A stand-in ArcGIS portal, shared by the tests that run real backups.
# ----------------------------------------------------------------------

ITEM_ID = "a" * 32
WEBMAP_ID = "b" * 32
EXPORT_ID = "e" * 32


def fake_gdb_zip() -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("layer.gdb/a00000001.gdbtable", b"pretend geodatabase")
    return buffer.getvalue()


class FakePortal:
    """Minimal ArcGIS portal. Records what was called so we can assert on it."""

    def __init__(self) -> None:
        self.deleted_export_items: list[str] = []
        self.export_calls = 0
        #: When the layer's features were last edited. Tests move this to
        #: simulate somebody editing data — which, crucially, does NOT move
        #: the item's own `modified` timestamp.
        self.last_edit_date: int | None = 1753600000000

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path

        if path.endswith("/generateToken"):
            return httpx.Response(200, json={"token": "T0KEN", "expires": 9999999999000})

        if path.endswith("/portals/self"):
            return httpx.Response(
                200,
                json={"id": "org123", "name": "Test Org", "user": {"role": "org_admin"}},
            )

        if path.endswith("/sharing/rest/search"):
            start = int(request.url.params.get("start", 1))
            if start > 1:
                return httpx.Response(200, json={"results": [], "nextStart": -1})
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": ITEM_ID,
                            "title": "Hydrants",
                            "type": "Feature Service",
                            "owner": "svc_backup",
                            "modified": 1753600000000,
                            "url": "https://services.arcgis.com/org123/arcgis/rest/services/Hydrants/FeatureServer",
                            "typeKeywords": ["Hosted Service"],
                        },
                        {
                            "id": WEBMAP_ID,
                            "title": "Utilities Map",
                            "type": "Web Map",
                            "owner": "svc_backup",
                            "modified": 1753600001000,
                            "typeKeywords": ["Web Map"],
                        },
                    ],
                    "nextStart": -1,
                },
            )

        # ---- item definition endpoints -------------------------------
        if path.endswith(f"/items/{ITEM_ID}"):
            return httpx.Response(
                200,
                json={
                    "id": ITEM_ID,
                    "title": "Hydrants",
                    "type": "Feature Service",
                    "owner": "svc_backup",
                    "access": "org",
                    "modified": 1753600000000,
                    # Hosted feature services always carry their service URL;
                    # restore-in-place needs it.
                    "url": (
                        "https://services.arcgis.com/org123/arcgis/rest/services/"
                        "Hydrants/FeatureServer"
                    ),
                    "typeKeywords": ["Hosted Service"],
                },
            )
        if path.endswith(f"/items/{WEBMAP_ID}"):
            return httpx.Response(
                200,
                json={
                    "id": WEBMAP_ID,
                    "title": "Utilities Map",
                    "type": "Web Map",
                    "owner": "svc_backup",
                    "access": "private",
                },
            )
        if path.endswith("/data") and WEBMAP_ID in path:
            # A real web map references a layer twice: by item id and by a
            # hard-coded service URL. Both have to be rewired on restore.
            return httpx.Response(
                200,
                json={
                    "operationalLayers": [
                        {
                            "id": "Hydrants_1234",
                            "itemId": ITEM_ID,
                            "url": (
                                "https://services.arcgis.com/org123/arcgis/rest/services/"
                                "Hydrants/FeatureServer/0"
                            ),
                        }
                    ]
                },
            )
        if path.endswith("/data") and ITEM_ID in path:
            return httpx.Response(200, json={})
        if path.endswith("/groups"):
            return httpx.Response(200, json={"admin": [], "member": [], "other": []})
        if path.endswith("/relatedItems"):
            return httpx.Response(200, json={"relatedItems": []})
        if path.endswith("/resources"):
            return httpx.Response(200, json={"total": 0, "resources": [], "nextStart": -1})

        # ---- export flow ---------------------------------------------
        if path.endswith("/export"):
            self.export_calls += 1
            return httpx.Response(200, json={"exportItemId": EXPORT_ID, "jobId": "job1"})
        if path.endswith(f"/items/{EXPORT_ID}/status"):
            return httpx.Response(200, json={"status": "completed"})
        if path.endswith(f"/items/{EXPORT_ID}/data"):
            return httpx.Response(
                200,
                content=fake_gdb_zip(),
                headers={"content-type": "application/zip"},
            )
        if path.endswith(f"/items/{EXPORT_ID}/delete"):
            self.deleted_export_items.append(EXPORT_ID)
            return httpx.Response(200, json={"success": True, "itemId": EXPORT_ID})

        # ---- feature service -----------------------------------------
        if path.endswith("/FeatureServer/0/query"):
            return httpx.Response(200, json={"count": 1200})
        if path.endswith("/FeatureServer"):
            return httpx.Response(
                200, json={"layers": [{"id": 0, "name": "Hydrants"}], "tables": []}
            )
        if re.search(r"/FeatureServer/\d+$", path):
            editing_info = (
                {"lastEditDate": self.last_edit_date} if self.last_edit_date is not None else {}
            )
            return httpx.Response(200, json={"id": 0, "editingInfo": editing_info})

        return httpx.Response(200, json={"error": {"code": 400, "message": f"unhandled {path}"}})


@pytest.fixture
def portal(monkeypatch) -> FakePortal:
    from agobackup.agol.client import AgolClient
    from agobackup.backup import runner

    fake = FakePortal()

    def factory(*args, **kwargs):
        kwargs.pop("client", None)
        kwargs["min_interval"] = 0
        kwargs["max_retries"] = 0
        return AgolClient(*args, client=httpx.Client(transport=httpx.MockTransport(fake)), **kwargs)

    monkeypatch.setattr(runner, "AgolClient", factory)
    return fake


@pytest.fixture
def plan(tmp_path: Path) -> int:
    from agobackup.config import get_settings

    init_db()
    settings = get_settings()
    with session_scope() as session:
        organization = Organization(
            name="Test Org",
            portal_url="https://test.maps.arcgis.com",
            username="svc_backup",
            password_encrypted=encrypt("hunter2", settings.secret_key),
        )
        target = StorageTarget(name=f"repo-{tmp_path.name}", kind=StorageKind.LOCAL)
        target.config = {"path": str(tmp_path / "repo")}
        session.add_all([organization, target])
        session.flush()
        backup_plan = BackupPlan(
            name="Nightly",
            organization_id=organization.id,
            storage_target_id=target.id,
            selection_mode=SelectionMode.ALL,
            include_data=True,
            schedule_cron=None,
            enabled=False,
        )
        session.add(backup_plan)
        session.flush()
        return backup_plan.id


