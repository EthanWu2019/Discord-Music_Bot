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
import stat
import tempfile
import time
from collections.abc import Callable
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
    if ".." in relative.parts:
        raise ValueError("缓存目录不在数据目录内。")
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


_NO_SPACE = "本服务器音频库空间不足，请联系管理员。"


def _eviction_plan(
    folder: Path,
    remaining: int,
    *,
    replacing: Path | None = None,
    keep: Path | None = None,
) -> list[Path]:
    """Plan from one snapshot. A replaced file contributes zero bytes to the final size."""
    if remaining < 0:
        raise ValueError(_NO_SPACE)
    candidates = []
    for path in folder.glob("*.opus"):
        if path == replacing:
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            continue
        remaining -= info.st_size
        if path != keep:
            candidates.append((info.st_mtime_ns, path, info.st_size))
    if remaining >= 0:
        return []
    victims = []
    for _, path, size in sorted(candidates):
        victims.append(path)
        remaining += size
        if remaining >= 0:
            return victims
    raise ValueError(_NO_SPACE)


def publish(
    temp: Path,
    target: Path,
    *,
    root: Path,
    limit_bytes: int,
    before_publish: Callable[[], bool] | None,
) -> None:
    """Publish under the caller's cache lock. Only platform files may be evicted."""

    def check_current() -> None:
        if before_publish is not None and not before_publish():
            raise ValueError("已取消。")

    check_current()
    folder = target.parent
    verify_folder(folder, root=root)
    victims = _eviction_plan(folder, limit_bytes - temp.stat().st_size, replacing=target)
    check_current()
    if not victims:
        os.replace(temp, target)
        return
    if folder.parent != root / "platform":
        raise ValueError(_NO_SPACE)

    # The new file already occupies disk space. Stage old entries on the same
    # volume so cancellation or a failed replace can restore them without copying.
    with tempfile.TemporaryDirectory(dir=folder, prefix=".evict-") as staging:
        moved = []
        try:
            for path in victims:
                check_current()
                moved.append((path.rename(Path(staging) / path.name), path))
            check_current()
            os.replace(temp, target)
        except BaseException:
            for staged, original in reversed(moved):
                staged.rename(original)
            raise


def prune(
    folder: Path,
    limit_bytes: int,
    *,
    needed_bytes: int = 0,
    keep: Path | None = None,
    root: Path | None = None,
) -> int:
    """Trim an existing platform cache, counting the protected entry against its quota."""
    if limit_bytes <= 0 or needed_bytes < 0 or folder.parent.name != "platform":
        return 0
    try:
        verify_folder(folder, root=root or folder.parent.parent)
        victims = _eviction_plan(folder, limit_bytes - needed_bytes, keep=keep)
    except ValueError:
        return 0
    removed = 0
    for path in victims:
        try:
            path.unlink()
        except OSError:
            continue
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
