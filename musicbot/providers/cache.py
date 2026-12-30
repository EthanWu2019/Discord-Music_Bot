"""Keep the platform download cache inside its budget.

The uploaded library holds audio the operator owns. It is never removed here. The
platform cache holds only downloads that the bot can fetch again, so its entries may
be dropped when the cache grows past its budget.

Every function that touches a cache folder verifies the folder and its parents
first. A folder that is a symbolic link, or that sits below one, is refused before
anything is listed or removed.
"""

from __future__ import annotations

import os
import time
from pathlib import Path


def verify_folder(folder: Path, *, root: Path | None = None, create: bool = False) -> Path:
    """Return the cache folder, or refuse it.

    The folder and its parents below ``root`` must be real directories. A symbolic
    link on that path could point the cleanup at the uploaded library. Only the part
    below the root is checked, because the root itself may sit behind a link that the
    operating system created, such as a temporary directory on macOS.

    The path is inspected as it was given. Resolving it first would follow a link and
    hide exactly what must be refused.
    """
    base = root.resolve() if root is not None else None
    if base is not None:
        try:
            relative = folder.relative_to(root)
        except ValueError:
            raise ValueError("缓存目录不在数据目录内。") from None
    else:
        relative = Path(folder.name)
    current = base if base is not None else folder.parent
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("缓存目录不允许使用符号链接。")
        if not current.is_dir():
            if not create:
                raise ValueError("缓存目录不存在。")
            # The parent must be a real directory as well.
            parent = current.parent
            if parent.is_symlink() or not parent.is_dir():
                raise ValueError("缓存目录不允许使用符号链接。")
            current.mkdir(mode=0o700, parents=False, exist_ok=True)
    return current.resolve()


def cache_usage(folder: Path) -> int:
    """Total size of the cached entries in a guild folder."""
    if not folder.is_dir():
        return 0
    return sum(p.stat().st_size for p in folder.glob("*.opus") if p.is_file())


def prune(
    folder: Path,
    limit_bytes: int,
    *,
    needed_bytes: int = 0,
    keep: Path | None = None,
    root: Path | None = None,
) -> int:
    """Remove the oldest cached entries until the folder fits its budget.

    ``needed_bytes`` is the size of the file that is about to be published. The
    cleanup only runs when the folder really would not fit otherwise, and it never
    removes the entry named by ``keep``.

    Returns the number of removed entries. The folder is left untouched when it is not
    a real directory.
    """
    if limit_bytes <= 0:
        return 0
    try:
        verify_folder(folder, root=root)
    except ValueError:
        # An unusable layout is never cleaned. The upload tree stays untouched.
        return 0
    entries = [p for p in folder.glob("*.opus") if p.is_file() and p != keep]
    if not entries:
        return 0
    used = cache_usage(folder)
    if used + needed_bytes <= limit_bytes:
        return 0
    removed = 0
    # Oldest first. The mtime is the last time the entry was written.
    for path in sorted(entries, key=lambda p: p.stat().st_mtime):
        if used + needed_bytes <= limit_bytes:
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
