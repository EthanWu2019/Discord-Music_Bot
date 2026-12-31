"""Convert an authorized local upload once, then feed Discord 20 ms Opus packets."""

from __future__ import annotations

import hashlib
import io
import math
import os
import stat
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import BinaryIO

import discord
from discord.oggparse import OggError, OggPage

from .providers.cache import publish, verify_folder

MAX_INPUT_BYTES = 100 * 1024**2
_FORMATS = "mp3,aac,wav,flac,aiff,ogg,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm"
_RATE = 48_000
_PACKETS_PER_SECOND = 50
_CACHE_LOCK = threading.Lock()
_SILENCE = b"\xf8\xff\xfe"
_READ_TIMEOUT = 10


class _InvalidCache(ValueError):
    """A fresh copy of the original upload can repair this cache entry."""


def _open_regular(path: Path) -> BinaryIO:
    # Do not follow the last symlink or block on named pipes.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("只接受本地普通文件。")
    return os.fdopen(fd, "rb")


def _duration_ms(path: Path) -> int | None:
    """Read the pre-skip and end granule, not the length of the linked video.

    Only the first and last Ogg pages of our single-stream Opus cache are
    needed. Keep this optional lookup off the event loop and audio thread.
    """
    try:
        with _open_regular(path) as stream:
            if stream.read(4) != b"OggS":
                return None
            head = OggPage(stream)
            if not head.data.startswith(b"OpusHead") or len(head.data) < 12:
                return None
            skip = int.from_bytes(head.data[10:12], "little")
            # 27 header bytes, up to 255 segment sizes and 255 bytes per segment.
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65307))
            tail = stream.read(65307)
        pos = tail.rfind(b"OggS\x00\x04")
        if pos >= 0:
            end = OggPage(io.BytesIO(tail[pos + 4 :]))
            samples = end.gran_pos - skip
            if (
                head.serial == end.serial
                and pos + 27 + end.segnum + sum(end.segtable) == len(tail)
                and 0 < samples <= 7200 * _RATE
            ):
                return round(samples * 1000 / _RATE)
    except (OSError, ValueError, OggError):
        pass
    return None


def _packets(path: Path, max_seconds: int | None = None) -> Iterator[bytes]:
    """Read only our own single-stream, stereo, 20 ms Ogg/Opus cache format."""
    with _open_regular(path) as stream:
        sequence = headers = frames = skip = 0
        while stream.read(4) == b"OggS":
            page = OggPage(stream)
            if page.pagenum != sequence or len(page.data) != sum(page.segtable):
                break
            sequence += 1
            for packet, complete in page.iter_packets():
                # FFmpeg creates tiny headers without artwork, and no split packets.
                if not complete or not packet:
                    raise _InvalidCache("音频缓存不完整。")
                if headers == 0:
                    if len(packet) < 19 or not packet.startswith(b"OpusHead\x01\x02"):
                        raise _InvalidCache("音频缓存不是双声道 Opus。")
                    skip = int.from_bytes(packet[10:12], "little")
                    headers += 1
                elif headers == 1:
                    if not packet.startswith(b"OpusTags"):
                        raise _InvalidCache("音频缓存缺少 Opus 标签。")
                    headers += 1
                else:
                    frames += 1
                    yield packet
            if page.flag & 4:  # Last page. The granule accounts for encoder delay and end padding.
                samples = page.gran_pos - skip
                if not frames or samples <= 0 or stream.read(1):
                    break
                if max_seconds is not None and samples > max_seconds * _RATE:
                    raise ValueError(f"单曲时长不能超过 {max_seconds} 秒。")
                return
    raise _InvalidCache("音频缓存为空或已损坏。")


def _validate(path: Path, max_seconds: int) -> None:
    for _ in _packets(path, max_seconds):
        pass


def _encode(source: BinaryIO, output: BinaryIO, max_seconds: int) -> None:
    # fd: is seekable even for MP4 with a trailing index. Neither file paths, HTTP
    # nor other nested resources are valid input protocols. No shell or remote URLs.
    command = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-xerror",
        "-max_alloc",
        "67108864",
        "-protocol_whitelist",
        "fd",
        "-format_whitelist",
        _FORMATS,
        "-threads",
        "1",
        "-fd",
        "0",
        "-i",
        "fd:",
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-vn",
        "-sn",
        "-dn",
        "-af",
        "asetpts=N/SR/TB",
        "-ar",
        str(_RATE),
        "-ac",
        "2",
        "-c:a",
        "libopus",
        "-application",
        "audio",
        "-b:a",
        "160k",
        "-vbr",
        "constrained",
        "-frame_duration",
        "20",
        "-threads",
        "1",
        # Encode past the limit by two frames, then reject, never silently truncate.
        "-frames:a",
        str(max_seconds * _PACKETS_PER_SECOND + 2),
        "-f",
        "opus",
        "pipe:1",
    ]
    try:
        subprocess.run(
            command,
            stdin=source,
            stdout=output,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=180,
            env={"PATH": os.environ.get("PATH", os.defpath)},
        )
    except FileNotFoundError as exc:
        raise ValueError("找不到 FFmpeg，请联系机器人管理员。") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("转码超时，请检查音频文件或缩短时长。") from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError("无法转码，请上传完整、格式受支持的音频文件。") from exc


def transcode(
    source: Path | BinaryIO,
    root: Path,
    guild: int,
    *,
    max_seconds: int = 1200,
    max_storage_mb: int = 1024,
    before_publish: Callable[[], bool] | None = None,
    cache: str = "audio",
) -> Path:
    """Blocking. Validate and atomically publish an upload inside this guild's cache.

    ``before_publish`` is a repeatable eligibility check. A false result aborts
    publication even if the request was superseded during quota accounting.
    Only the platform cache is eligible for automatic eviction.
    """
    if not isinstance(guild, int) or guild <= 0 or max_seconds <= 0 or max_storage_mb <= 0:
        raise ValueError("服务器或音频限制无效。")
    if not isinstance(cache, str) or not cache.isalnum():
        raise ValueError("缓存目录无效。")
    root = root.resolve()
    folder = root / cache / str(guild)
    # The layout is verified before anything is listed, written or removed. A
    # symbolic link here could point the cache at the uploaded library.
    verify_folder(folder, root=root, create=True)
    limit_bytes = max_storage_mb * 1024**2
    temp = None
    try:
        # A library file arrives through an already verified, directory-scoped descriptor.
        with _open_regular(source) if isinstance(source, Path) else nullcontext(source) as upload:
            info = os.fstat(upload.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_INPUT_BYTES:
                raise ValueError("请上传非空且不超过 100 MiB 的音频文件。")
            key = hashlib.file_digest(upload, "sha256").hexdigest()
            target = folder / f"{key}.opus"
            if target.is_file():
                try:
                    _validate(target, max_seconds)
                    return target
                except (_InvalidCache, OggError):
                    # Keep the old file in place until the replacement is validated.
                    pass
            upload.seek(0)
            with tempfile.NamedTemporaryFile(dir=folder, suffix=".partial", delete=False) as dst:
                temp = Path(dst.name)
                _encode(upload, dst, max_seconds)
        _validate(temp, max_seconds)
        # Encode outside the lock. Only the final quota check and rename are serialized.
        with _CACHE_LOCK:
            publish(temp, target, root=root, limit_bytes=limit_bytes, before_publish=before_publish)
        return target
    except (OSError, OggError) as exc:
        raise ValueError("无法读写音频，请检查文件及缓存目录。") from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


class _Prefetch:
    """Worker state is independent of AudioSource so dropping the source stops the worker."""

    def __init__(self, capacity: int):
        self.capacity = capacity
        self.packets: deque[bytes] = deque()
        self.condition = threading.Condition()
        self.done = self.stopped = False
        self.error: Exception | None = None
        self.stalled_at: float | None = None

    def fill(self, path: Path) -> None:
        try:
            for packet in _packets(path):
                with self.condition:
                    self.condition.wait_for(lambda: self.stopped or len(self.packets) < self.capacity)
                    if self.stopped:
                        return
                    self.packets.append(packet)
                    if len(self.packets) == self.capacity:
                        self.condition.notify_all()
        except (OSError, OggError, ValueError):
            self.error = ValueError("无法读取音频缓存，请重新上传。")
        finally:
            with self.condition:
                self.done = True
                self.condition.notify_all()


class BufferedOpusSource(discord.AudioSource):
    """Blocking constructor for asyncio.to_thread. Prefetch disk I/O off the voice thread."""

    def __init__(self, path: Path, buffer_seconds: float = 8):
        if not math.isfinite(buffer_seconds) or not 0 <= buffer_seconds <= 120:
            raise ValueError("缓冲时间必须在 0 到 120 秒之间。")
        self.duration_ms = _duration_ms(path)
        self._frames_read = 0
        state = self._state = _Prefetch(max(1, math.ceil(buffer_seconds * _PACKETS_PER_SECOND)))
        self._thread = threading.Thread(
            target=state.fill, args=(path,), daemon=True, name="opus-prefetch"
        )
        self._thread.start()
        with state.condition:
            ready = state.condition.wait_for(
                lambda: state.done or len(state.packets) == state.capacity, timeout=_READ_TIMEOUT
            )
        if not ready or state.error:
            self.cleanup()
            raise state.error or ValueError("读取本地音频超时。")

    @property
    def error(self) -> Exception | None:
        return self._state.error

    @property
    def elapsed_ms(self) -> int:
        # Only advance for packets actually consumed, never prefetch or stall silence.
        elapsed = self._frames_read * 1000 // _PACKETS_PER_SECOND
        return elapsed if self.duration_ms is None else min(elapsed, self.duration_ms)

    def is_opus(self) -> bool:
        return True

    def read(self) -> bytes:
        state = self._state
        with state.condition:
            if state.stopped:
                return b""
            if state.packets:
                state.stalled_at = None
                packet = state.packets.popleft()
                self._frames_read += 1
                state.condition.notify()
                return packet
            # A transient disk stall must not signal EOF to discord.py.
            if state.done:
                return b""
            now = time.monotonic()
            if state.stalled_at is None:
                state.stalled_at = now
            elif now - state.stalled_at >= _READ_TIMEOUT:
                state.error = ValueError("读取本地音频超时。")
                state.stopped = True
                state.condition.notify_all()
                return b""
            return _SILENCE

    def cleanup(self) -> None:
        state = getattr(self, "_state", None)
        if state is not None:
            with state.condition:
                state.stopped = True
                state.packets.clear()
                state.condition.notify_all()
