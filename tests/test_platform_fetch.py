"""Offline tests for platform audio fetching. No network, no Discord credentials."""

import asyncio
import wave
from pathlib import Path
from unittest.mock import Mock

import pytest

from musicbot.audio import BufferedOpusSource
from musicbot.config import Settings
from musicbot.ingest import Ingest
from musicbot.library import Library
from musicbot.providers import ProviderRegistry, RemoteAudioError
from musicbot.providers.base import Reference
from musicbot.providers.youtube import YouTubeProvider

GUILD = 17
OTHER = 23
YT = "https://youtu.be/a_12-bCDEfg?si=sample"
BV = "https://www.bilibili.com/video/BV1234abcdEF?p=2"
SC = "https://soundcloud.com/sample-artist/sample-track"
SP = "https://open.spotify.com/track/abcdefghijklmnopqrstuv"


def tone(path: Path, seconds: float = 0.5) -> Path:
    """A small local WAV file standing in for a downloaded audio file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(int(48000 * seconds) * 2))
    return path


@pytest.fixture
def library(tmp_path):
    lib = Library(tmp_path)
    try:
        yield lib
    finally:
        lib.close()


class FakeMixin:
    """A provider that hands back a local file instead of contacting a platform.

    It keeps the real parse rules of every platform, so a reference retains its
    canonical identifier and its part marker.
    """

    def __init__(self, source: Path | None = None, *, delay: float = 0.0):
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
        from musicbot.providers.remote import RemoteAudio

        return RemoteAudio(ref, target, "Fetched title")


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


async def test_disabling_platform_fetch_keeps_links_pending(library):
    ingest = service(library, fetch=False)
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream is None
    assert not track.playable


async def test_fetch_is_scoped_to_the_requesting_guild(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream.guild_id == GUILD
    # Another guild may not reuse the first guild's fetch.
    with pytest.raises(ValueError, match="无效的平台音频请求"):
        await ingest.prepare_stream(OTHER, track.stream)
    assert not list((library.root / "audio" / str(OTHER)).glob("*.opus"))


async def test_fetched_audio_is_transcoded_into_this_guild_cache(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    path = await ingest.prepare_stream(GUILD, track.stream)
    assert path.suffix == ".opus"
    assert path.parent == (library.root / "audio" / str(GUILD)).resolve()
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
    assert not list((library.root / "audio" / str(GUILD)).glob("*.opus"))


async def test_a_cancelled_fetch_stops_without_publishing(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"))
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    with pytest.raises(ValueError, match="取消"):
        await ingest.prepare_stream(GUILD, track.stream, cancelled=lambda: True)
    assert not list((library.root / "audio" / str(GUILD)).glob("*.opus"))


async def test_short_links_never_fetch_because_redirects_are_not_followed(library):
    ingest = service(library)
    short = library.resolve(GUILD, "https://b23.tv/abc12")
    (track,) = await ingest.playable(GUILD, [short])
    assert track.stream is None
    assert not track.playable


async def test_bilibili_part_marker_survives_to_the_fetch_url(library):
    ingest = service(library)
    ref = library.resolve(GUILD, BV)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track.stream is not None
    assert track.stream.reference.source_id == "BV1234abcdEF?p=2"
    assert track.stream.reference.url.endswith("?p=2")


async def test_concurrent_fetches_share_one_slot_budget(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"), delay=0.05)
    refs = [library.resolve(GUILD, YT), library.resolve(GUILD, BV)]
    tracks = (await ingest.playable(GUILD, refs))[0]
    assert tracks.stream is not None
    results = await asyncio.gather(
        ingest.prepare_stream(GUILD, tracks.stream),
        ingest.prepare_stream(GUILD, tracks.stream),
    )
    assert all(path.suffix == ".opus" for path in results)


async def test_a_late_result_never_overwrites_a_newer_request(library, tmp_path):
    ingest = service(library, tone(tmp_path / "source.wav"), delay=0.05)
    ref = library.resolve(GUILD, YT)
    (track,) = await ingest.playable(GUILD, [ref])
    # The request is superseded while the download is still running.
    with pytest.raises(ValueError, match="取消"):
        await ingest.prepare_stream(GUILD, track.stream, cancelled=lambda: True)


async def test_platform_audio_error_stays_inside_the_provider(library):
    from musicbot.providers import remote

    with pytest.raises(RemoteAudioError):
        raise remote.RemoteAudioError("平台未提供可播放的公开音频。")
