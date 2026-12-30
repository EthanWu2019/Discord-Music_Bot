"""Keep the platform download cache inside its budget.

The uploaded library holds audio the operator owns. It is never removed here. The
platform cache holds only downloads that the bot can fetch again, so its entries may
be dropped when the cache grows past its budget.
"""

from __future__ import annotations

import os
import time
from pathlib import Path


def cache_usage(folder: Path) -> int:
    """Total size of the cached entries in a guild folder."""
    if not folder.is_dir():
        return 0
    return sum(p.stat().st_size for p in folder.glob("*.opus") if p.is_file())


def prune(folder: Path, limit_bytes: int, *, keep: Path | None = None) -> int:
    """Remove the oldest cached entries until the folder fits its budget.

    Only files inside the folder are considered. The entry named by ``keep`` is never
    removed, so the audio that is about to be published survives the cleanup.
    """
    if not folder.is_dir() or limit_bytes <= 0:
        return 0
    entries = [p for p in folder.glob("*.opus") if p.is_file() and p != keep]
    if not entries:
        return 0
    used = cache_usage(folder)
    removed = 0
    # Oldest first. The mtime is the last time the entry was written.
    for path in sorted(entries, key=lambda p: p.stat().st_mtime):
        if used <= limit_bytes:
            break
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError:
            continue
        used -= size
        removed += 1
    return removed


def sweep_stale(root: Path, max_age_seconds: float) -> int:
    """Remove leftover temporary directories from an earlier run.

    A crash can leave a download directory behind. Only directories that no worker
    is using any more are removed.
    """
    if not root.is_dir():
        return 0
    removed = 0
    now = time.time()
    for path in root.glob("fetch-*"):
        if not path.is_dir():
            continue
        try:
            if now - path.stat().st_mtime < max_age_seconds:
                continue
            os.rmdir(path)
            removed += 1
        except OSError:
            # Not empty, so a worker may still be writing into it.
            continue
    return removed
