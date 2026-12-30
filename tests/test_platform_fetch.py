"""Offline tests for platform audio fetching. No network, no Discord credentials.

Every provider is replaced by a local stand-in, so these tests never touch a platform.
"""

import asyncio
import os
import wave
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from musicbot.audio import BufferedOpusSource
from musicbot.config import Settings
from musicbot.ingest import Ingest
from musicbot.library import Library
from musicbot.providers import PlatformAudio, ProviderRegistry, parse_reference
from musicbot.providers.base import Reference
from musicbot.providers.cache import prune
from musicbot.providers.remote import RemoteAudio
from musicbot.providers.youtube import YouTubeProvider

GUILD = 17
OTHER = 23
YT = "https://youtu.be/a_12-bCDEfg?si=sample"
BV = "https://www.bilibili.com/video/BV1234abcdEF?p=2"
SP = "https://open.spotify.com/track/abcdefghijklmnopqrstuv"


def tone(path: Path, seconds: float = 0.5) -> Path:
    """A small local WAV file standing in for a downloaded audio file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(int(48000 * seconds) * 2))
    return path


class FakeMixin:
    """A provider that hands back a local file instead of contacting a platform."""

    def __init__(self, source: Path | None = None, *, delay: float = 0.0):
        super().__init__()
        self.source = source
        self.delay = delay
        self.calls: list[tuple[Reference, Path]] = []

    async def fetch_audio(self, ref, destination, *, cancelled=None, client=None):
        self.calls.append((ref, destination))
        if self.delay:
            await asyncio.sleep(self.delay)
        if cancelled is not None and cancelled():
            raise ValueError("已取消。")
        if self.source is None:
            return None
        target = destination / "audio.m4a"
        target.write_bytes(self.source.read_bytes())
        return RemoteAudio(ref, target, "Fetched title")


@pytest.fixture
def library(tmp_path):
    lib = Library(tmp_path)
    try:
        yield lib
    finally:
        lib.close()


def registry_with(source: Path | None = None, *, delay: float = 0.0) -> ProviderRegistry:
    """Register the fake for every platform, keeping the real parse rules."""
    from musicbot.providers.bilibili import BilibiliProvider
    from musicbot.providers.soundcloud import SoundCloudProvider
    from musicbot.providers.spotify import SpotifyProvider

    providers = [
        type(f"Fake{base.__name__}", (FakeMixin, base), {})(source, delay=delay)
        for base in (
            YouTubeProvider,
            BilibiliProvider,
            SoundCloudProvider,
            SpotifyProvider,
        )
    ]
    return ProviderRegistry(providers)


def service(lib, source: Path | None = None, *, fetch: bool = True, delay: float = 0.0) -> Ingest:
    return Ingest(
        Settings(lib.root, metadata=False, fetch_platform=fetch),
        lib,
        Mock(spec=[]),
        providers=registry_with(source, delay=delay),
    )


def single(fetch) -> ProviderRegistry:
    """A registry whose YouTube provider uses the given local fetch."""
    provider = YouTubeProvider()
    provider.fetch_audio = fetch
    return ProviderRegistry([provider])


async def test_platform_link_resolves_to_a_fetch_instead_of_staying_pending(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream is not None
    assert track.stream.guild_id == GUILD
    assert track.stream.reference.key == "youtube"
    assert track.playable
    # The stored row keeps its identity and stays unbound.
    assert library.track(GUILD, ref.id) == ref


async def test_authorized_library_wins_over_a_platform_fetch(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    folder = library.root / "audio" / str(GUILD)
    folder.mkdir(parents=True, exist_ok=True)
    local = folder / "local.opus"
    local.touch()
    library.register(GUILD, "Local", local, YT)
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.path == local
    assert track.stream is None


async def test_platform_fetch_is_off_by_default(library):
    """An existing deployment keeps its behaviour until the operator opts in."""
    ingest = service(library, fetch=False)
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream is None
    assert not track.playable


async def test_disabled_execution_entry_point_never_reaches_the_provider(library, tmp_path):
    """Disabling the feature must also stop the execution path."""
    ingest = service(library, tone(tmp_path / "source.wav"), fetch=False)
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream is None
    with pytest.raises(ValueError, match="停用"):
        await ingest.prepare_stream(GUILD, PlatformAudio(GUILD, parse_reference(YT)))


async def test_a_foreign_guild_cannot_use_another_guilds_fetch(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream.guild_id == GUILD
    with pytest.raises(ValueError, match="无效的平台音频请求"):
        await ingest.prepare_stream(OTHER, track.stream)
    assert not list((library.root / "platform" / str(OTHER)).glob("*.opus"))


async def test_a_record_of_another_guild_loses_every_media_field(library, tmp_path):
    """A record that is not this guild's must not keep any playable reference."""
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream is not None
    (other,) = await ingest.playable(OTHER, [track])
    assert other.stream is None
    assert other.asset is None
    assert other.path is None
    assert not other.playable


async def test_fetched_audio_is_transcoded_into_the_platform_cache(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    path = await ingest.prepare_stream(GUILD, track.stream)
    assert path.suffix == ".opus"
    # Platform audio has its own cache, separate from the uploaded library.
    assert path.parent == (library.root / "platform" / str(GUILD)).resolve()
    assert not list((library.root / "audio" / str(GUILD)).glob("*.opus"))
    reader = BufferedOpusSource(path, buffer_seconds=8)
    try:
        assert reader.read()
    finally:
        reader.cleanup()
    # The temporary download directory does not survive the fetch.
    assert not list(library.root.glob("fetch-*"))


async def test_a_failing_fetch_skips_only_its_own_song(library, tmp_path):
    ingest = service(library)
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    with pytest.raises(ValueError, match="公开音频"):
        await ingest.prepare_stream(GUILD, track.stream)
    assert not list((library.root / "platform" / str(GUILD)).glob("*.opus"))


async def test_a_cancelled_fetch_stops_without_publishing(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    with pytest.raises(ValueError, match="取消"):
        await ingest.prepare_stream(GUILD, track.stream, cancelled=lambda: True)
    assert not list((library.root / "platform" / str(GUILD)).glob("*.opus"))
    assert not list(library.root.glob("fetch-*"))


async def test_short_links_never_fetch_because_redirects_are_not_followed(library):
    ingest = service(library)
    short = library.resolve(GUILD, "https://b23.tv/abc12")
    (track,) = await ingest.playable(GUILD, [short])
    assert track.stream is None
    assert not track.playable


async def test_bilibili_part_marker_survives_to_the_fetch(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, BV)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream is not None
    assert track.stream.reference.source_id == "BV1234abcdEF?p=2"
    assert track.stream.reference.url.endswith("?p=2")


async def test_a_result_for_another_reference_is_rejected(library, tmp_path):
    """The provider must answer for the reference it was asked about."""

    async def wrong(ref, destination, *, cancelled=None, client=None):
        other = parse_reference(SP)
        target = destination / "audio.m4a"
        tone(target)
        return RemoteAudio(other, target, "wrong")

    ingest = Ingest(
        Settings(library.root, metadata=False, fetch_platform=True),
        library,
        Mock(spec=[]),
        providers=single(wrong),
    )
    (track,) = await ingest.playable(GUILD, [library.resolve(GUILD, YT)])
    with pytest.raises(ValueError, match="不匹配"):
        await ingest.prepare_stream(GUILD, track.stream)
    assert not list((library.root / "platform" / str(GUILD)).glob("*.opus"))


async def test_a_result_outside_the_download_directory_is_rejected(library, tmp_path):
    """The provider may only hand back a file from the directory it was given."""
    outside = tone(library.root / "outside.wav")

    async def escaping(ref, destination, *, cancelled=None, client=None):
        return RemoteAudio(ref, outside, "outside")

    ingest = Ingest(
        Settings(library.root, metadata=False, fetch_platform=True),
        library,
        Mock(spec=[]),
        providers=single(escaping),
    )
    (track,) = await ingest.playable(GUILD, [library.resolve(GUILD, YT)])
    with pytest.raises(ValueError, match="下载目录"):
        await ingest.prepare_stream(GUILD, track.stream)
    assert not list((library.root / "platform" / str(GUILD)).glob("*.opus"))


def test_the_platform_cache_is_pruned_but_the_uploaded_library_is_not(tmp_path):
    """Only reproducible downloads may be removed to make room."""
    platform = tmp_path / "platform" / str(GUILD)
    platform.mkdir(parents=True, exist_ok=True)
    old = platform / "old.opus"
    new = platform / "new.opus"
    old.write_bytes(b"x" * 4096)
    new.write_bytes(b"x" * 4096)
    library_folder = tmp_path / "audio" / str(GUILD)
    library_folder.mkdir(parents=True, exist_ok=True)
    kept = library_folder / "uploaded.opus"
    kept.write_bytes(b"x" * 4096)
    os.utime(old, (0, 0))
    # The budget fits one of the two entries, so the older one goes first.
    removed = prune(platform, 4096 + 1024)
    assert removed == 1
    assert not old.exists()
    assert new.exists()
    # The uploaded library is a different tree and is never touched.
    assert kept.exists()


async def test_a_spotify_track_without_a_preview_stays_unavailable(library):
    """After a failed attempt the track must not keep claiming to be playable."""
    ingest = service(library)
    ref = library.resolve(GUILD, SP)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream is not None
    with pytest.raises(ValueError, match="公开音频"):
        await ingest.prepare_stream(GUILD, track.stream)
    (again,) = await ingest.playable(GUILD, [ref])
    assert again.stream is None
    assert not again.playable


async def test_the_player_refuses_a_reference_from_another_guild(library, tmp_path):
    """A foreign reference is rejected before the bot joins a channel."""
    from musicbot.player import PlayerManager

    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    channel = Mock(guild=Mock(id=OTHER), connect=AsyncMock())
    manager = PlayerManager(prepare_stream=ingest.prepare_stream)
    try:
        with pytest.raises(ValueError, match="不属于本服务器"):
            await manager.enqueue(channel, [track], AsyncMock())
        channel.connect.assert_not_awaited()
    finally:
        await manager.close()


async def test_the_resolved_result_never_changes_the_stored_row(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    stored = library.track(GUILD, ref.id)
    assert stored.id == ref.id
    assert stored.title == ref.title
    assert stored.platform == ref.platform
    assert stored.url == ref.url
    assert stored.path is None
    assert stored.asset is None
    assert stored.stream is None
    assert track.id == stored.id
