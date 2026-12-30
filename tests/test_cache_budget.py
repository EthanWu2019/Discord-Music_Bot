"""Use exact byte counts for the post-encoding publication step."""

import os
from pathlib import Path

import pytest

from musicbot.providers.cache import prune, publish


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "platform" / "17"
    path.mkdir(parents=True)
    return path


def entry(folder, name, size, stamp):
    path = folder / name
    path.write_bytes(b"x" * size)
    os.utime(path, (stamp, stamp))
    return path


def replace_entry(folder, size, check=None):
    temp = entry(folder, "new.partial", size, 10)
    publish(temp, folder / "target.opus", root=folder.parents[1], limit_bytes=10, before_publish=check)


def test_impossible_replacement_leaves_all_entries_untouched(folder):
    original = entry(folder, "target.opus", 3, 1)
    recent = entry(folder, "recent.opus", 7, 2)
    with pytest.raises(ValueError, match="空间不足"):
        replace_entry(folder, 11)
    assert original.read_bytes() == b"x" * 3
    assert recent.read_bytes() == b"x" * 7


@pytest.mark.parametrize("size", [4, 5])
def test_repair_only_evicts_for_net_growth(folder, size):
    # The target is newer than both entries, so counting it twice would evict both.
    oldest = entry(folder, "oldest.opus", 1, 1)
    recent = entry(folder, "recent.opus", 5, 2)
    target = entry(folder, "target.opus", 4, 3)
    replace_entry(folder, size)
    assert oldest.exists() == (size == 4)
    assert recent.read_bytes() == b"x" * 5
    assert target.read_bytes() == b"x" * size


@pytest.mark.parametrize("failure", ["during-scan", "after-eviction", "replace-error"])
def test_interrupted_publication_preserves_existing_entries(folder, failure, monkeypatch):
    oldest = entry(folder, "oldest.opus", 2, 1)
    current = entry(folder, "target.opus", 8, 2)
    scanned = False
    glob = Path.glob

    def scan(path, pattern, **kwargs):
        nonlocal scanned
        yield from glob(path, pattern, **kwargs)
        scanned = True

    def fail_replace(source, target):
        assert current.exists()
        raise OSError("synthetic failure")

    with monkeypatch.context() as scope:
        if failure == "replace-error":
            scope.setattr(os, "replace", fail_replace)
            with pytest.raises(OSError, match="synthetic failure"):
                replace_entry(folder, 10)
        elif failure == "after-eviction":
            with pytest.raises(ValueError, match="取消"):
                replace_entry(folder, 10, check=oldest.exists)
        else:
            scope.setattr(Path, "glob", scan)
            with pytest.raises(ValueError, match="取消"):
                replace_entry(folder, 8, check=lambda: not scanned)
    assert oldest.read_bytes() == b"x" * 2
    assert current.read_bytes() == b"x" * 8
    assert not list(folder.glob(".evict-*"))


def test_explicit_pruning_refuses_uploads_and_linked_platform_root(tmp_path):
    uploaded = tmp_path / "audio" / "17"
    uploaded.mkdir(parents=True)
    song = entry(uploaded, "keep.opus", 10, 1)
    (tmp_path / "platform").symlink_to(uploaded.parent, target_is_directory=True)
    assert prune(uploaded, 1) == 0
    assert prune(tmp_path / "platform" / "17", 1) == 0
    assert song.read_bytes() == b"x" * 10
