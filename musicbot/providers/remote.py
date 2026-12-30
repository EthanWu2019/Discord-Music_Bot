"""Fetch public audio for a platform reference. No shell, no user supplied URLs or paths.

Every provider hands over an identifier it already validated. The extractor receives a
rebuilt URL and a fixed option set, so a Discord message can never choose a host, a
command, an output path or a format filter. Downloaded media is handed back to the
normal FFmpeg pipeline, which only accepts a verified file descriptor.

Only public content is fetched. Members-only, paid, private and DRM protected media is
never requested, and no login, cookie or account token is used.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .base import Reference, RemoteAudioError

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


@dataclass(frozen=True, slots=True)
class RemoteAudio:
    """A downloadable audio file for one reference."""

    reference: Reference
    path: Path
    title: str


def _javascript_runtime() -> dict[str, dict[str, Any]]:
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


def _options(directory: Path, *, cancelled) -> dict[str, Any]:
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
        "js_runtimes": _javascript_runtime(),
    }


def _duration_guard(max_seconds: int):
    """Reject oversized media before any bytes are transferred."""

    def guard(info: dict[str, Any], *, incomplete: bool = False) -> None:
        duration = info.get("duration")
        if duration and duration > max_seconds:
            raise RemoteAudioError(f"单曲时长超过 {max_seconds} 秒。")

    return guard


def _progress_hook(cancelled):
    """Abort a running download as soon as the request is no longer wanted."""
    if cancelled is None:
        return None

    def hook(status: dict[str, Any]) -> None:
        if cancelled():
            from yt_dlp.utils import DownloadCancelled

            raise DownloadCancelled("cancelled")

    return hook


async def download(
    reference: Reference,
    url: str,
    directory: Path,
    *,
    max_seconds: int = MAX_SECONDS,
    cancelled=None,
) -> RemoteAudio:
    """Download the public audio for one reference into directory.

    The caller owns the directory. Blocking extractor work runs in a worker thread so
    the event loop keeps serving other guilds.
    """
    try:
        import yt_dlp
    except ImportError as exc:
        raise RemoteAudioError("缺少 yt-dlp，无法获取平台音频。") from exc

    def run() -> RemoteAudio:
        options = _options(directory, cancelled=cancelled)
        options["match_filter"] = _duration_guard(max_seconds)
        hook = _progress_hook(cancelled)
        if hook is not None:
            options["progress_hooks"] = [hook]
        with yt_dlp.YoutubeDL(options) as extractor:
            info = extractor.extract_info(url, download=True)
            if not isinstance(info, dict):
                raise RemoteAudioError("平台没有返回可播放的音频。")
            if info.get("is_live"):
                raise RemoteAudioError("直播链接不支持播放。")
            if info.get("availability") in {"private", "premium_only", "needs_auth"}:
                raise RemoteAudioError("该内容不是公开内容。")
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
        return RemoteAudio(reference, path, " ".join(title.split())[:160])

    try:
        return await asyncio.to_thread(run)
    except RemoteAudioError:
        raise
    except Exception as exc:
        # Extractor errors can carry signed media URLs. Never log the message.
        log.warning("Platform fetch failed for %s (%s)", reference.key, type(exc).__name__)
        raise RemoteAudioError("平台未提供可播放的公开音频。") from exc
