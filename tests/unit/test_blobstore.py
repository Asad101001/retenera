from pathlib import Path

import pytest

from retenera_core.blobstore import FilesystemBlobStore


def test_roundtrip(tmp_path: Path) -> None:
    store = FilesystemBlobStore(tmp_path)
    store.put("raw/a/b.pdf", b"data", "application/pdf")
    assert store.exists("raw/a/b.pdf")
    assert store.get("raw/a/b.pdf") == b"data"


def test_missing_key(tmp_path: Path) -> None:
    store = FilesystemBlobStore(tmp_path)
    assert not store.exists("nothing")
    with pytest.raises(FileNotFoundError):
        store.get("nothing")


def test_keys_cannot_escape_root(tmp_path: Path) -> None:
    store = FilesystemBlobStore(tmp_path / "root")
    with pytest.raises(ValueError):
        store.put("../outside.txt", b"x", "text/plain")
