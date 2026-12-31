"""Fetch public audio for a platform reference. No shell, no user supplied URLs or paths.

Every provider hands over an identifier it already validated. The extractor receives a
rebuilt URL and a fixed option set, so a Discord message can never choose a host, a
command, an output path or a format filter. Downloaded media is handed back to the
normal FFmpeg pipeline, which only accepts a verified file descriptor.

Only public content is fetched. Members-only, paid, private and DRM protected media is
never requested, and no login, cookie or account token is used.

Concurrency is counted by work that is really running. A cancelled or timed out
request does not hand its slot back while its worker still runs, and a worker that
outlives its caller is moved aside so a half written file can never be published.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .base import Reference, RemoteAudioError, RemoteAudioTemporary

log = logging.getLogger(__name__)

# Public audio only.
MAX_BYTES = 100 * 1024**2
MAX_SECONDS = 1200
SOCKET_TIMEOUT = 20
RETRIES = 2
# A single audio stream, never a playlist, never a video stream.
FORMAT = "bestaudio[ext=m4a]/bestaudio/best"
# The stem of the produced file. The extractor appends the container extension.
STEM = "audio"
# The message the user sees when the platform cannot answer right now.
TEMPORARY_MESSAGE = "平台暂时无法提供该音频，请稍后重试。"
# How many extractions may really run at the same time. This counts running workers,
# not waiting coroutines, so a cancelled request keeps its slot until the worker it
# started has stopped.
EXTRACT_WORKERS = 4
# Poll cancellation even if every slot remains occupied.
SLOT_WAIT_SECONDS = 0.25

_SLOTS = threading.Semaphore(EXTRACT_WORKERS)


@dataclass(frozen=True, slots=True)
class RemoteAudio:
    """A downloadable audio file for one reference."""

    reference: Reference
    path: Path
    title: str
    artist: str = ""
    thumbnail: str | None = None


def javascript_runtime() -> dict[str, dict[str, Any]]:
    """Prefer deno. yt-dlp needs a JavaScript runtime to read YouTube signatures."""
    # A runtime shipped next to the interpreter wins over the ambient PATH.
    bundled = Path(sys.executable).parent / "deno"
    if bundled.is_file():
        return {"deno": {"path": str(bundled)}}
    for name in ("deno", "node"):
        found = shutil.which(name)
        if found:
            return {name: {"path": found}}
    return {}


def _options(directory: Path) -> dict[str, Any]:
    """A fixed option set. Nothing here comes from a Discord message."""
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "no_color": True,
        "socket_timeout": SOCKET_TIMEOUT,
        "retries": RETRIES,
        "format": FORMAT,
        # The output path stays inside the caller owned directory.
        "outtmpl": str(directory / f"{STEM}.%(ext)s"),
        "overwrites": True,
        "postprocessors": [],
        "max_filesize": MAX_BYTES,
        "js_runtimes": javascript_runtime(),
    }


def _eligibility(info: dict[str, Any], max_seconds: int) -> str | None:
    """Reject content this service must not play, before any media is transferred."""
    if info.get("is_live"):
        return "直播链接不支持播放。"
    if info.get("availability") in {"private", "premium_only", "needs_auth"}:
        return "该内容不是公开内容。"
    duration = info.get("duration")
    if duration and duration > max_seconds:
        return f"单曲时长超过 {max_seconds} 秒。"
    return None


def _explain(error: BaseException) -> str:
    """Turn an extractor failure into a message the user can act on."""
    from yt_dlp.utils import GeoRestrictedError, UnavailableVideoError

    if isinstance(error, GeoRestrictedError):
        return "该内容在当前地区不可用。"
    if isinstance(error, UnavailableVideoError):
        # The platform is rate limiting or temporarily refusing the request.
        return TEMPORARY_MESSAGE
    return "平台未提供可播放的公开音频。"


def _progress_hook(cancelled):
    """Abort a running download as soon as the request is no longer wanted."""
    if cancelled is None:
        return None

    def hook(status: dict[str, Any]) -> None:
        if cancelled():
            from yt_dlp.utils import DownloadCancelled

            raise DownloadCancelled("cancelled")

    return hook


class _Workspace:
    """Owns the working directory of one extraction.

    A worker that outlives its caller is moved aside, so it can no longer publish
    into the directory the caller inspects. The moved copy is removed once.

    The worker finishing and the caller cancelling may happen in either order, so
    both sides take the same lock and the directory is cleaned exactly once.
    """

    def __init__(self, directory: Path):
        self.directory = directory
        self._lock = threading.Lock()
        self._aside: Path | None = None
        self._finished = False

    def quarantine(self) -> None:
        """Move the directory aside so no further write can reach the caller's copy."""
        with self._lock:
            if self._finished or self._aside is not None:
                # The worker already stopped. There is nothing left to move aside.
                return
            aside = self.directory.parent / f".quarantine-{self.directory.name}"
            shutil.rmtree(aside, ignore_errors=True)
            try:
                self.directory.rename(aside)
            except OSError:
                return
            self._aside = aside

    def release(self) -> None:
        """Clean both names once a detached worker has stopped writing."""
        with self._lock:
            self._finished = True
            aside = self._aside
            self._aside = None
        if aside is not None:
            # A blocking operation may have retained the original pathname
            # and recreated it after the caller cleaned up. Both names belong
            # to this one randomly allocated private directory.
            shutil.rmtree(self.directory, ignore_errors=True)
            shutil.rmtree(aside, ignore_errors=True)


def _settle(future: asyncio.Future[Any], error: BaseException | None, value: Any) -> None:
    if future.done():
        return
    if error is not None:
        future.set_exception(error)
    else:
        future.set_result(value)


def _extract(
    reference: Reference,
    url: str,
    directory: Path,
    max_seconds: int,
    cancelled,
    reasons: list[str],
) -> RemoteAudio:
    """Blocking extraction. Runs in a worker thread that holds a real slot."""
    import yt_dlp

    def guard(info: dict[str, Any], *, incomplete: bool = False) -> str | None:
        verdict = _eligibility(info, max_seconds)
        if verdict is not None:
            reasons.append(verdict)
            return verdict
        return None

    options = _options(directory)
    options["match_filter"] = guard
    hook = _progress_hook(cancelled)
    if hook is not None:
        options["progress_hooks"] = [hook]
    with yt_dlp.YoutubeDL(options) as extractor:
        info = extractor.extract_info(url, download=True)
    if not isinstance(info, dict):
        raise RemoteAudioError(reasons[-1] if reasons else "平台没有返回可播放的音频。")
    # The extractor names the file after the format it chose.
    produced = sorted(directory.glob(f"{STEM}.*"))
    if not produced:
        raise RemoteAudioError("平台没有返回可播放的音频。")
    path = produced[0]
    size = path.stat().st_size
    if not 0 < size <= MAX_BYTES:
        path.unlink(missing_ok=True)
        raise RemoteAudioError("音频文件为空或超过大小限制。")
    title = info.get("title")
    if not isinstance(title, str) or not title.strip():
        title = reference.title
    # Reuse display fields already present in the result. Never pass the
    # response itself, signed media URLs or request headers to the card.
    artist = info.get("uploader") or info.get("artist") or info.get("channel")
    thumbnail = info.get("thumbnail")
    return RemoteAudio(
        reference,
        path,
        " ".join(title.split())[:160],
        artist[:160] if isinstance(artist, str) else "",
        thumbnail if isinstance(thumbnail, str) and len(thumbnail) <= 1024 else None,
    )


async def download(
    reference: Reference,
    url: str,
    directory: Path,
    *,
    max_seconds: int = MAX_SECONDS,
    cancelled=None,
) -> RemoteAudio:
    """Download the public audio for one reference into directory.

    The caller owns the directory. A cancelled request leaves that directory empty:
    the worker is moved aside and its copy is removed once the worker has stopped.
    """
    try:
        import yt_dlp  # noqa: F401 - fail early with a clear message
    except ImportError as exc:
        raise RemoteAudioError("缺少 yt-dlp，无法获取平台音频。") from exc
    reasons: list[str] = []
    workspace = _Workspace(directory)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()
    # The deadline belongs to this coroutine. It must also stop the worker
    # when there is no player callback, or the queue has not advanced yet.
    stopped = threading.Event()

    def obsolete() -> bool:
        return stopped.is_set() or (cancelled is not None and cancelled())

    def worker() -> None:
        error = value = None
        try:
            while not _SLOTS.acquire(timeout=SLOT_WAIT_SECONDS):
                if obsolete():
                    raise RemoteAudioTemporary("已取消。")
            try:
                if obsolete():
                    raise RemoteAudioTemporary("已取消。")
                value = _extract(reference, url, directory, max_seconds, obsolete, reasons)
            finally:
                _SLOTS.release()
        except BaseException as exc:  # noqa: BLE001 - reported to the caller
            error = exc
        finally:
            workspace.release()
        if not stopped.is_set():
            try:
                loop.call_soon_threadsafe(_settle, future, error, value)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    threading.Thread(target=worker, daemon=True, name="platform-fetch").start()
    try:
        return await future
    except asyncio.CancelledError:
        stopped.set()
        workspace.quarantine()
        raise
    except RemoteAudioError:
        raise
    except Exception as exc:
        from yt_dlp.utils import DownloadCancelled

        if isinstance(exc, DownloadCancelled):
            # The request was superseded. This is a normal outcome, not a failure.
            log.info("Platform fetch cancelled for %s", reference.key)
            raise RemoteAudioTemporary("已取消。") from exc
        # Extractor errors can carry signed media URLs. Never log the message.
        log.warning("Platform fetch failed for %s (%s)", reference.key, type(exc).__name__)
        message = reasons[-1] if reasons else _explain(exc)
        if message == TEMPORARY_MESSAGE:
            raise RemoteAudioTemporary(message) from exc
        raise RemoteAudioError(message) from exc
