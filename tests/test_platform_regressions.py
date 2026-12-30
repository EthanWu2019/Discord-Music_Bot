"""Regressions found by the independent review of the platform audio feature.

Every case is offline. No platform is contacted, no Discord server is used and no
existing library is touched.
"""

import asyncio
import random
import socket
import sys
import threading
import wave
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from musicbot import audio
from musicbot.config import Settings
from musicbot.ingest import Ingest
from musicbot.library import Library
from musicbot.player import PlayerManager
from musicbot.providers import (
    PlatformAudio,
    ProviderRegistry,
    parse_reference,
    preview,
    remote,
    spotify,
)
from musicbot.providers.base import RemoteAudioError, RemoteAudioTemporary
from musicbot.providers.remote import RemoteAudio
from musicbot.providers.spotify import SpotifyProvider
from musicbot.providers.youtube import YouTubeProvider

GUILD = 17
OTHER = 23
WAIT = 5
ONE = "https://open.spotify.com/track/" + "a" * 22
TWO = "https://open.spotify.com/track/" + "b" * 22
YT = "https://youtu.be/a_12-bCDEfg"
REF = parse_reference(YT)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("Network access is forbidden in these tests")

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setitem(sys.modules, "yt_dlp", ModuleType("yt_dlp"))


@pytest.fixture
def library(tmp_path):
    db = Library(tmp_path, providers=ProviderRegistry([SpotifyProvider()]))
    try:
        yield db
    finally:
        db.close()


def build(library, *, fetch: bool = True, providers=None) -> Ingest:
    return Ingest(
        Settings(library.root, metadata=False, fetch_platform=fetch),
        library,
        Mock(spec=[]),
        providers=providers or ProviderRegistry([SpotifyProvider()]),
    )


def noise(path: Path, seed: str, seconds: float = 0.5) -> Path:
    """A local WAV file standing in for a fetched audio file.

    The samples are noise, so the encoded result is big enough to be worth keeping.
    The seed follows the reference, so two different tracks differ.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 48000, 0, "NONE", ""))
        out.writeframes(random.Random(seed).randbytes(int(48000 * seconds) * 2))
    return path


async def test_a_record_that_disappears_never_lets_a_neighbour_take_its_place(library):
    """A vanished record keeps its own identity and only loses its media fields."""
    service = build(library, fetch=False)
    tracks = [library.resolve(GUILD, url) for url in (ONE, TWO)]
    original = library.track
    reads = 0

    def reread(guild, track_id):
        nonlocal reads
        if track_id == tracks[0].id:
            reads += 1
            if reads == 2:
                raise ValueError("record no longer exists")
        return original(guild, track_id)

    library.track = reread
    result = await service.playable(GUILD, tracks)
    assert [t.id for t in result] == [t.id for t in tracks]
    assert not result[0].playable
    assert result[0].stream is None


async def test_a_match_for_another_track_of_the_same_platform_is_refused(library):
    """The full normalised reference must match, not only the platform."""
    service = build(library)
    provider = service.providers.get("spotify")
    requested = library.providers.parse(ONE)
    other = library.providers.parse(TWO)
    provider.resolve_audio = AsyncMock(return_value=PlatformAudio(GUILD, other))
    track = await service.reference(GUILD, ONE)
    assert track.url == requested.url
    assert track.stream is None


async def test_an_unusable_cache_layout_leaves_the_uploaded_library_alone(library):
    """A cache folder that points at the upload tree must not delete anything."""
    service = build(library, fetch=True)
    uploaded = library.root / "audio" / str(GUILD)
    uploaded.mkdir(parents=True)
    sentinel = uploaded / "keep.opus"
    sentinel.write_bytes(b"x" * 4096)
    alias = library.root / "platform" / str(GUILD)
    alias.parent.mkdir(exist_ok=True)
    alias.symlink_to(uploaded, target_is_directory=True)

    async def fake(ref, destination, **kwargs):
        path = destination / "dummy.bin"
        path.write_bytes(b"test")
        return RemoteAudio(ref, path, "mock")

    service.providers.get("spotify").fetch_audio = fake
    track = await service.reference(GUILD, ONE)
    with pytest.raises(ValueError):
        await service.prepare_stream(GUILD, track.stream)
    assert sentinel.is_file()
    assert sentinel.read_bytes() == b"x" * 4096


async def test_a_second_small_entry_keeps_the_first_one(library):
    """A cache well inside its budget must not evict anything."""
    service = build(library, fetch=True)

    async def local_noise(ref, destination, **kwargs):
        return RemoteAudio(ref, noise(destination / "noise.wav", ref.source_id), "Local noise")

    service.providers.get("spotify").fetch_audio = local_noise
    first = await service.reference(GUILD, ONE)
    old_path = await service.prepare_stream(GUILD, first.stream)
    old_bytes = old_path.read_bytes()
    assert len(old_bytes) > 512
    second = await service.reference(GUILD, TWO)
    new_path = await service.prepare_stream(GUILD, second.stream)
    assert old_path != new_path
    used = len(old_bytes) + new_path.stat().st_size
    assert used < service.settings.platform_storage_mb * 1024**2
    assert old_path.exists()
    assert old_path.read_bytes() == old_bytes


async def test_a_temporary_failure_in_one_guild_does_not_silence_another(library):
    """A temporary failure is not remembered as a lasting answer."""
    cancelled = asyncio.Event()

    async def chunks(size):
        cancelled.set()
        yield b"<html>"

    @asynccontextmanager
    async def response(*args, **kwargs):
        yield SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=chunks))

    service = build(library, fetch=True)
    service.http = SimpleNamespace(get=response)
    track_a = await service.reference(GUILD, ONE)
    assert track_a.stream is not None
    with pytest.raises((ValueError, asyncio.CancelledError)):
        await service.prepare_stream(GUILD, track_a.stream, cancelled=cancelled.is_set)
    assert cancelled.is_set()
    track_b = await service.reference(OTHER, ONE)
    assert track_b.stream is not None
    assert track_b.stream.guild_id == OTHER


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (503, b""),
        (200, b""),
        (200, b"<html>unrelated error</html>"),
        (200, b"<html>" + b"a" * 22),
        (200, b"<html>" + b"a" * preview.MAX_PAGE_BYTES + b"</html>"),
    ],
)
async def test_a_temporary_failure_is_not_remembered(library, status, body):
    """A platform that cannot answer now leaves the track available."""
    service = build(library, fetch=True)

    @asynccontextmanager
    async def response(*args, **kwargs):
        yield SimpleNamespace(status=status, content=SimpleNamespace(iter_chunked=chunks))

    async def chunks(size):
        yield body

    service.http = SimpleNamespace(get=response)
    track = await service.reference(GUILD, ONE)
    assert track.stream is not None
    with pytest.raises(RemoteAudioTemporary):
        await service.prepare_stream(GUILD, track.stream)
    # The track must still be offered, because the platform may answer later.
    again = await service.reference(GUILD, ONE)
    assert again.stream is not None


async def test_skip_at_end_of_input_does_not_poison_later_retries(library):
    cancelled = asyncio.Event()

    async def chunks(size):
        yield b"<html>" + b"a" * 22 + b"</html>"
        cancelled.set()

    @asynccontextmanager
    async def response(*args, **kwargs):
        yield SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=chunks))

    service = build(library)
    service.http = SimpleNamespace(get=response)
    track = await service.reference(GUILD, ONE)
    with pytest.raises(RemoteAudioTemporary, match="取消"):
        await service.prepare_stream(GUILD, track.stream, cancelled=cancelled.is_set)
    assert (await service.reference(GUILD, ONE)).playable


async def test_confirmed_absence_is_scoped_to_one_guild_and_expires(library, monkeypatch):
    clock = SimpleNamespace(monotonic=Mock(return_value=1))
    monkeypatch.setattr(spotify, "time", clock)
    service = build(library)
    service.providers.get("spotify").fetch_audio = AsyncMock(return_value=None)
    track = await service.reference(GUILD, ONE)
    with pytest.raises(ValueError, match="公开音频"):
        await service.prepare_stream(GUILD, track.stream)
    assert not (await service.reference(GUILD, ONE)).playable
    assert (await service.reference(OTHER, ONE)).playable
    clock.monotonic.return_value += 3601
    assert (await service.reference(GUILD, ONE)).playable


@pytest.mark.parametrize(
    ("retry", "unknown"),
    [
        (
            RemoteAudioTemporary("平台暂时无法提供该音频，请稍后重试。"),
            RuntimeError("https://secret.example/x"),
        ),
        (
            RemoteAudioError("平台暂时无法提供该音频，请稍后重试。"),
            RemoteAudioError("LOCAL_DIAGNOSTIC_ONLY"),
        ),
        (
            RemoteAudioTemporary("获取平台音频超时，请稍后重试。"),
            RemoteAudioError("已取消但含有内部信息"),
        ),
    ],
)
async def test_a_retry_hint_reaches_the_discord_notification(library, retry, unknown):
    """A safe retry hint is shown, an unknown error falls back to a generic line."""
    service = build(library, fetch=True)
    track = await service.reference(GUILD, ONE)
    channel = SimpleNamespace(id=31, guild=SimpleNamespace(id=GUILD))
    voice = Mock(channel=channel, disconnect=AsyncMock())
    voice.is_connected.return_value = True
    channel.connect = AsyncMock(return_value=voice)
    received: asyncio.Queue = asyncio.Queue()
    manager = PlayerManager(prepare_stream=AsyncMock(side_effect=retry))
    try:
        await manager.enqueue(channel, [track], received.put)
        message = await asyncio.wait_for(received.get(), timeout=2)
        assert "稍后重试" in message
    finally:
        await manager.close()

    # An unknown failure must not forward its text.
    channel2 = SimpleNamespace(id=32, guild=SimpleNamespace(id=GUILD))
    voice2 = Mock(channel=channel2, disconnect=AsyncMock())
    voice2.is_connected.return_value = True
    channel2.connect = AsyncMock(return_value=voice2)
    received2: asyncio.Queue = asyncio.Queue()
    manager2 = PlayerManager(prepare_stream=AsyncMock(side_effect=unknown))
    try:
        await manager2.enqueue(channel2, [track], received2.put)
        message2 = await asyncio.wait_for(received2.get(), timeout=2)
        assert "secret.example" not in message2
        assert str(unknown) not in message2
        assert "播放失败" in message2
    finally:
        await manager2.close()


async def test_a_cancelled_request_is_reported_quietly(library):
    """A cancellation advances to the next track without sending a failure notice."""
    service = build(library, fetch=True)
    tracks = [await service.reference(GUILD, url) for url in (ONE, TWO)]
    channel = SimpleNamespace(id=33, guild=SimpleNamespace(id=GUILD))
    voice = Mock(channel=channel, disconnect=AsyncMock())
    voice.is_connected.return_value = True
    channel.connect = AsyncMock(return_value=voice)
    notify = AsyncMock()
    attempted = []
    finished = asyncio.Event()

    async def cancel(guild, stream, **kwargs):
        attempted.append(stream)
        if len(attempted) == 1:
            raise RemoteAudioTemporary("已取消。")
        finished.set()
        raise ValueError("已取消。")

    manager = PlayerManager(prepare_stream=cancel)
    try:
        await manager.enqueue(channel, tracks, notify)
        await asyncio.wait_for(finished.wait(), timeout=2)
        assert attempted == [track.stream for track in tracks]
        assert manager.snapshot(GUILD) == []
    finally:
        await manager.close()  # Drain any scheduled notifications before checking silence.
    notify.assert_not_called()


async def test_a_request_that_times_out_while_waiting_never_starts_work(tmp_path, monkeypatch):
    """A request that gave up while queued must not begin extracting later."""
    loop = asyncio.get_running_loop()
    waiting = asyncio.Event()
    workers = []
    cancelled = threading.Event()
    calls = []

    class ObservedSlots(threading.Semaphore):
        def acquire(self, *args, **kwargs):
            workers.append(threading.current_thread())
            loop.call_soon_threadsafe(waiting.set)
            return super().acquire(*args, **kwargs)

    def extract(ref, url, directory, *args):
        calls.append("started after timeout")
        return RemoteAudio(ref, directory / "unused", "synthetic")

    slots = ObservedSlots(0)
    monkeypatch.setattr(remote, "_SLOTS", slots)
    monkeypatch.setattr(remote, "_extract", extract)
    folder = tmp_path / "fetch-waiting"
    folder.mkdir()
    deadline = asyncio.timeout(None)

    async def request():
        async with deadline:
            await remote.download(REF, "offline", folder, cancelled=cancelled.is_set)

    task = asyncio.create_task(request())
    try:
        await asyncio.wait_for(waiting.wait(), WAIT)
        deadline.reschedule(loop.time())
        with pytest.raises(TimeoutError):
            await task
        cancelled.set()
    finally:
        slots.release(remote.EXTRACT_WORKERS)
        for worker in set(workers):
            await asyncio.to_thread(worker.join, WAIT)
            assert not worker.is_alive()
    assert calls == []


async def test_a_worker_that_finished_first_leaves_no_quarantine(tmp_path, monkeypatch):
    """The worker may stop before the caller cancels. The directory is still cleaned."""
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    pending = []
    schedule = loop.call_soon_threadsafe
    folder = tmp_path / "fetch-complete"
    folder.mkdir()

    def defer_result(callback, *args, **kwargs):
        if callback is remote._settle:
            pending.append((threading.current_thread(), callback, args))
            return schedule(ready.set)
        return schedule(callback, *args, **kwargs)

    def extract(ref, url, directory, *args):
        path = directory / "sample"
        path.write_bytes(b"synthetic")
        return RemoteAudio(ref, path, "synthetic")

    monkeypatch.setattr(remote, "_extract", extract)
    monkeypatch.setattr(loop, "call_soon_threadsafe", defer_result)
    task = asyncio.create_task(remote.download(REF, "offline", folder))
    await asyncio.wait_for(ready.wait(), WAIT)
    worker, callback, args = pending.pop()
    await asyncio.to_thread(worker.join, WAIT)
    assert not worker.is_alive()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    callback(*args)
    await asyncio.sleep(0)
    assert not list(tmp_path.glob(".quarantine-*"))


async def test_a_skip_while_waiting_for_the_cache_lock_publishes_nothing(tmp_path, monkeypatch):
    """A request that was superseded while it waited for the lock writes nothing."""
    loop = asyncio.get_running_loop()
    at_lock = asyncio.Event()
    resume = threading.Event()
    skipped = threading.Event()

    class PausedLock:
        def __enter__(self):
            loop.call_soon_threadsafe(at_lock.set)
            assert resume.wait(WAIT), "Cache lock was never released"

        def __exit__(self, *exc):
            pass

    async def fetch(ref, destination, **kwargs):
        path = destination / "silent.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, 48000, 0, "NONE", ""))
            wav.writeframes(bytes(48000 * 2))
        return RemoteAudio(ref, path, "synthetic")

    monkeypatch.setattr(audio, "_CACHE_LOCK", PausedLock())
    provider = YouTubeProvider()
    provider.fetch_audio = fetch
    library = Library(tmp_path)
    try:
        ingest = Ingest(
            Settings(tmp_path, metadata=False, fetch_platform=True),
            library,
            Mock(spec=[]),
            providers=ProviderRegistry([provider]),
        )
        task = asyncio.create_task(
            ingest.prepare_stream(GUILD, PlatformAudio(GUILD, REF), cancelled=skipped.is_set)
        )
        try:
            await asyncio.wait_for(at_lock.wait(), WAIT)
            skipped.set()
        finally:
            resume.set()
        with pytest.raises(ValueError, match="取消"):
            await task
        cache = tmp_path / "platform" / str(GUILD)
        assert not list(cache.glob("*.opus"))
        assert not list(cache.glob("*.partial"))
    finally:
        library.close()
