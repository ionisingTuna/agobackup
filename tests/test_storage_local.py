from __future__ import annotations

from pathlib import Path

import pytest

from agobackup.storage.local import LocalStorage


def test_put_and_get_roundtrip(tmp_repo: Path, tmp_path: Path):
    storage = LocalStorage(tmp_repo)
    source = tmp_path / "layer.gdb.zip"
    source.write_bytes(b"geodatabase bytes")

    stored = storage.put_file("snap/items/abc/data.gdb.zip", source)
    assert stored.size == 17
    assert stored.sha256

    destination = tmp_path / "restored.zip"
    storage.get_file("snap/items/abc/data.gdb.zip", destination)
    assert destination.read_bytes() == b"geodatabase bytes"


def test_put_bytes_and_stream(tmp_repo: Path):
    storage = LocalStorage(tmp_repo)
    storage.put_bytes("snap/manifest.json", b'{"ok":true}')
    assert b"".join(storage.open_stream("snap/manifest.json")) == b'{"ok":true}'
    assert storage.exists("snap/manifest.json")


def test_delete_prefix_removes_tree(tmp_repo: Path):
    storage = LocalStorage(tmp_repo)
    storage.put_bytes("snap/a.json", b"a")
    storage.put_bytes("snap/nested/b.json", b"b")
    assert storage.delete_prefix("snap") == 2
    assert not storage.exists("snap/a.json")


def test_list_prefix(tmp_repo: Path):
    storage = LocalStorage(tmp_repo)
    storage.put_bytes("snap/a.json", b"a")
    storage.put_bytes("snap/nested/b.json", b"bb")
    keys = sorted(obj.key for obj in storage.list_prefix("snap"))
    assert keys == ["snap/a.json", "snap/nested/b.json"]


def test_copy_within_dedups(tmp_repo: Path, tmp_path: Path):
    storage = LocalStorage(tmp_repo)
    source = tmp_path / "data.zip"
    source.write_bytes(b"x" * 1024)
    storage.put_file("snap1/data.zip", source)

    copied = storage.copy_within("snap1/data.zip", "snap2/data.zip")
    assert copied.size == 1024
    assert storage.exists("snap2/data.zip")


def test_path_traversal_is_refused(tmp_repo: Path):
    storage = LocalStorage(tmp_repo)
    with pytest.raises(ValueError):
        storage.put_bytes("../escaped.json", b"nope")


def test_check_writable(tmp_repo: Path):
    LocalStorage(tmp_repo / "does-not-exist-yet").check_writable()
