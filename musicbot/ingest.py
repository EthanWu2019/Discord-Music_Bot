"""Ingest uploads and match platform references against authorized guild audio."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import shutil
import struct
import tempfile
import threading
import wave
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import aiohttp
import discord

from .audio import MAX_INPUT_BYTES, transcode
from .config import Settings
from .library import Library, Track, normalize_url
from .providers import (
    DEFAULT_PROVIDERS,
    LibraryFile,
    PlatformAudio,
    ProviderRegistry,
    RemoteAudioTemporary,
)
from .providers.cache import sweep_stale
from .providers.catalog import open_asset
from .providers.registry import looks_like_link
from .resolution import AudioResolver
from .spotify_search import SearchUnavailable, SpotifySearch

log = logging.getLogger(__name__)
# A platform download is slower than a local file. It gets its own budget.
FETCH_SECONDS = 180
# Never hold more than this many platform fetches at once across all guilds.
FETCH_SLOTS = 4
# A download directory older than this is left over from an earlier run.
STALE_SECONDS = 3600


async def metadata_title(
    http: aiohttp.ClientSession, url: str, *, providers: ProviderRegistry = DEFAULT_PROVIDERS
) -> str | None:
    """Fetch at most 64 KiB of public JSON. Never follow redirects or load embeds."""
    try:
        ref = providers.parse(url)
        spec = providers.get(ref.key).title_request(ref)
        if spec is None:
            return None
        async with (
            asyncio.timeout(3.5),
            http.get(
                spec.endpoint,
                params=spec.params,
                allow_redirects=False,
                headers={"Accept": "application/json"},
            ) as response,
        ):
            if response.status != 200 or response.content_type != "application/json":
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(8192):
                body.extend(chunk)
                if len(body) > 65536:
                    return None
            title = json.loads(body)
            for field in spec.fields:
                title = title[field]
            if isinstance(title, str):
                return " ".join(title.replace("\x00", "").split())[:160] or None
    except Exception as exc:
        # Optional metadata must never prevent a library match, even for custom providers.
        log.debug("Title lookup failed (%s)", type(exc).__name__)
    return None


async def fetch_attachment(http: aiohttp.ClientSession, audio: discord.Attachment, dest: Path) -> None:
    """Only accept an actual attachment URL supplied in Discord's interaction payload."""
    if not 0 < audio.size <= MAX_INPUT_BYTES:
        raise ValueError("请上传非空且不超过 100 MiB 的文件，实际上传上限还取决于 Discord。")
    parsed = urlsplit(audio.url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "cdn.discordapp.com"
        or not re.fullmatch(rf"/(?:ephemeral-)?attachments/[0-9]+/{audio.id}/[^/]+", parsed.path)
    ):
        raise ValueError("请使用 Discord 文件上传选项。")
    # Restart partial downloads. Signed attachment URLs are never persisted or logged.
    for attempt in range(3):
        try:
            async with asyncio.timeout(90), http.get(audio.url, allow_redirects=False) as response:
                if response.status in {408, 429, 500, 502, 503, 504}:
                    raise TimeoutError
                if response.status != 200:
                    raise ValueError("附件无法读取，请重新上传。")
                written = 0
                with dest.open("wb") as out:
                    async for data in response.content.iter_chunked(65536):
                        written += len(data)
                        if written > audio.size:
                            raise ValueError("附件大小与 Discord 声明不符。")
                        out.write(data)
                if written == audio.size:
                    return
        except (aiohttp.ClientError, TimeoutError):
            pass
        if attempt < 2:
            await asyncio.sleep(2**attempt)
    raise ValueError("附件下载不完整，重试后仍未成功，请稍后重新上传。")


SOUNDCHECK_SECONDS = 7


def test_signal(file: Path) -> None:
    """Four gently faded 750 Hz pulses. Leave room for voice startup and playout."""
    with wave.open(str(file), "wb") as output:
        output.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        samples = bytearray()
        for i in range(SOUNDCHECK_SECONDS * 48000):
            t = (i / 48000 - 1) % 1.5
            envelope = max(0, min(1, t * 40, (0.62 - t) * 40)) if i >= 48000 else 0
            samples.extend(struct.pack("<h", int(7000 * envelope * math.sin(2 * math.pi * 750 * t))))
        output.writeframes(samples)


class Ingest:
    def __init__(
        self,
        settings: Settings,
        library: Library,
        http: aiohttp.ClientSession,
        *,
        providers: ProviderRegistry | None = None,
    ):
        self.providers = providers or library.providers
        self.resolver = AudioResolver(library, self.providers, fetch_platform=settings.fetch_platform)
        self.settings = settings
        self.lib = library
        self.http = http
        self.spotify = SpotifySearch(settings, http)
        self.workers = asyncio.Semaphore(2)
        # Platform downloads are slower and heavier than a local file open.
        self.fetches = asyncio.Semaphore(FETCH_SLOTS)
        self.locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        # A previous run may have left a download directory behind.
        sweep_stale(self.settings.root, STALE_SECONDS)

    async def play_request(self, guild: int, query: str) -> Track:
        """Route only submitted /play names to Spotify. Keep links and IDs local."""
        text = query.strip()
        if looks_like_link(text) or re.fullmatch(r"#[0-9]+", text):
            # A valid web share already supplied a display title. Never store
            # its untrusted label or overwrite the name of a bound local file.
            if text.startswith("【"):
                track = self.lib.resolve(guild, text)
                (resolved,) = await self.playable(guild, [track])
                if (
                    track.url
                    and not track.path
                    and track.title == self.providers.parse(track.url).title
                ):
                    label = " ".join(text[1:].rpartition("】")[0].replace("\x00", "").split())[:160]
                    if label:
                        return replace(resolved, title=label)
                return resolved
            return await self.reference(guild, text)

        if not 0 < len(text) <= 160 or not text.isprintable():
            raise ValueError("请输入 1 至 160 个字符的歌名或单曲链接。")
        try:
            hit = await self.spotify.first(text)
        except SearchUnavailable:
            if not self.lib.search(guild, text, 1):
                raise
            hit = None
        if hit is None:
            if self.lib.search(guild, text, 1):
                return await self.reference(guild, text)
            raise SearchUnavailable("没有找到这首歌，请补充歌手名或直接粘贴单曲链接。")

        track = self.lib.resolve(guild, hit.url)
        if not track.path and track.title == self.providers.parse(hit.url).title:
            track = self.lib.set_reference_title(guild, track.id, hit.title)
        (resolved,) = await self.playable(guild, [track])
        return resolved

    async def reference(self, guild: int, query: str) -> Track:
        track = self.lib.resolve(guild, query)
        if track.url and not track.path and self.settings.metadata:
            try:
                fallback = self.lib.providers.parse(track.url).title
            except ValueError:
                fallback = None
            if track.title == fallback:
                title = await metadata_title(self.http, track.url, providers=self.providers)
                if title:
                    track = self.lib.set_reference_title(guild, track.id, title)
        return (await self.playable(guild, [track]))[0]

    async def playable(self, guild: int, tracks: list[Track]) -> list[Track]:
        return await self.resolver.batch(guild, tracks)

    def _lock(self, guild: int) -> asyncio.Lock:
        return self.locks.setdefault(guild, asyncio.Lock())

    async def prepare_asset(self, guild: int, asset: LibraryFile) -> Path:
        """Reopen at play time so a removed file cannot be revived from cache."""

        def prepare() -> Path:
            with open_asset(self.settings.root, guild, asset) as source:
                return transcode(
                    source,
                    self.settings.root,
                    guild,
                    max_seconds=self.settings.max_seconds,
                    max_storage_mb=self.settings.max_storage_mb,
                )

        async with self._lock(guild), self.workers:
            return await asyncio.to_thread(prepare)

    async def prepare_stream(self, guild: int, stream: PlatformAudio, *, cancelled=None) -> Path:
        """Download the public audio for a reference and cache it in this guild.

        The download lands in a private temporary directory. It is handed to the normal
        FFmpeg pipeline as a file descriptor, so the transcoder never sees a network
        address. The result is published into this guild's Opus cache by content hash.
        """
        if (
            type(guild) is not int
            or not 0 < guild < 2**63
            or type(stream) is not PlatformAudio
            or stream.guild_id != guild
        ):
            raise ValueError("无效的平台音频请求。")
        # The execution entry point honours the same switch as the matching one.
        if not self.settings.fetch_platform:
            raise ValueError("平台音频获取已停用。")
        reference = stream.reference
        provider = self.providers.get(reference.key)
        root = self.settings.root
        # Each job has private storage. Do not serialize remote waits with the
        # guild's next song or uploads. The cache lock protects publication.
        async with self.fetches:
            if cancelled is not None and cancelled():
                raise RemoteAudioTemporary("已取消。")
            # The temporary directory is owned by this call. A worker that outlives a
            # timeout moves its own copy aside and removes it once it stops, so the
            # directory is only removed here when the work really finished.
            folder = Path(tempfile.mkdtemp(dir=root, prefix="fetch-"))
            try:
                try:
                    async with asyncio.timeout(FETCH_SECONDS):
                        fetched = await provider.fetch_audio(
                            reference, folder, cancelled=cancelled, client=self.http
                        )
                except TimeoutError:
                    raise RemoteAudioTemporary("获取平台音频超时，请稍后重试。") from None
                # A skip can happen during the final read, even if the provider
                # never gets another chunk at which to observe cancellation.
                if cancelled is not None and cancelled():
                    raise RemoteAudioTemporary("已取消。")
                if fetched is None:
                    # The platform answered that it has no public audio for this
                    # track. Only that answer is remembered, and only for this guild.
                    provider.remember_for(reference, False, guild)
                    raise ValueError("该平台没有提供可播放的公开音频。")
                # The provider must answer for the reference it was asked about and
                # must stay inside the directory it was given.
                if fetched.reference != reference:
                    raise ValueError("平台返回的音频与请求不匹配。")
                path = await self._encode_platform(guild, folder, fetched.path, cancelled)
                provider.remember_for(reference, True, guild)
                return path
            finally:
                shutil.rmtree(folder, ignore_errors=True)

    async def _encode_platform(self, guild: int, folder: Path, source: Path, cancelled) -> Path:
        """Keep the private input and slot until the encoder has really exited."""
        stopped = threading.Event()

        def current() -> bool:
            return not stopped.is_set() and (cancelled is None or not cancelled())

        def encode() -> Path:
            # Validate the file and its ownership off the event loop.
            if not current():
                raise RemoteAudioTemporary("已取消。")
            try:
                if source.resolve().parent != folder.resolve():
                    raise ValueError("平台返回的音频不在本次下载目录内。")
                if not 0 < source.stat().st_size <= MAX_INPUT_BYTES:
                    raise ValueError("下载的音频为空或超过大小限制。")
            except OSError:
                raise ValueError("无法读取下载的音频。") from None
            return transcode(
                source,
                self.settings.root,
                guild,
                max_seconds=self.settings.max_seconds,
                max_storage_mb=self.settings.platform_storage_mb,
                before_publish=current,
                cache="platform",
            )

        encoding = asyncio.create_task(asyncio.to_thread(encode))
        try:
            path = await asyncio.shield(encoding)
        except asyncio.CancelledError:
            # FFmpeg cannot be cancelled by cancelling an asyncio task. Keep
            # the input alive even if shutdown sends another cancellation.
            stopped.set()
            drained = asyncio.gather(encoding, return_exceptions=True)
            while not drained.done():
                try:
                    await asyncio.shield(drained)
                except asyncio.CancelledError:
                    continue
            raise
        if not current():
            raise RemoteAudioTemporary("已取消。")
        return path

    async def upload(
        self, guild: int, audio: discord.Attachment, title: str | None, link: str | None
    ) -> Track:
        if link:
            _, link, _ = normalize_url(link, providers=self.lib.providers)
        title = (title or Path(audio.filename).stem).strip()
        if not 0 < len(title) <= 160:
            raise ValueError("请指定 1 至 160 个字符的歌名。")
        if not 0 < audio.size <= MAX_INPUT_BYTES:
            raise ValueError("单个附件须在 100 MiB 以内且不能为空。")
        async with self._lock(guild), self.workers:
            root = self.settings.root
            if shutil.disk_usage(root).free < 2 * 1024**3:
                raise ValueError("主机可用空间不足 2 GiB，暂时停止接收新文件。")
            with tempfile.TemporaryDirectory(dir=root, prefix="input-") as folder:
                src = Path(folder) / "upload"
                await fetch_attachment(self.http, audio, src)
                target = await asyncio.to_thread(
                    transcode,
                    src,
                    root,
                    guild,
                    max_seconds=self.settings.max_seconds,
                    max_storage_mb=self.settings.max_storage_mb,
                )
            try:
                return self.lib.register(guild, title, target, link)
            except ValueError:
                if not self.lib.uses_path(guild, target):
                    target.unlink(missing_ok=True)
                raise

    async def soundcheck(self, guild: int) -> Track:
        async with self._lock(guild), self.workers:
            root = self.settings.root / "soundcheck"
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root) as folder:
                src = Path(folder) / "check.wav"
                await asyncio.to_thread(test_signal, src)
                path = await asyncio.to_thread(
                    transcode, src, root, guild, max_seconds=SOUNDCHECK_SECONDS, max_storage_mb=1
                )
            return Track(0, "试音 · 四声提示音", "本地", None, path)
