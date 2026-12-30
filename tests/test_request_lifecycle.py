"""Exercise queue changes while a fully local worker is blocked."""

import asyncio
import sys
import threading
import wave
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from musicbot import audio, ingest
from musicbot.config import Settings
from musicbot.ingest import Ingest
from musicbot.library import Library, Track
from musicbot.player import PlayerManager
from musicbot.providers import PlatformAudio, ProviderRegistry, Reference, remote

WAIT = 4  # Failure guard. Events control the actual execution order.


def track(guild, number):
    ref = Reference("stub", "local", str(number), "offline", "test")
    return Track(number, ref.title, ref.platform, None, None, stream=PlatformAudio(guild, ref))


@pytest.fixture
def service(tmp_path, monkeypatch):
    async def local(ref, directory, *, cancelled, client):
        return await remote.download(ref, "offline", directory, cancelled=cancelled)

    # No network library or actual extractor is available to these workers.
    monkeypatch.setitem(sys.modules, "yt_dlp", ModuleType("yt_dlp"))
    monkeypatch.setattr(remote, "_extract", Mock(side_effect=AssertionError("Missing worker stub")))
    provider = Mock(key="stub", hosts=(), fetch_audio=local)
    db = Library(tmp_path, providers=ProviderRegistry([provider]))
    try:
        yield Ingest(Settings(db.root, metadata=False, fetch_platform=True), db, Mock(spec=[]))
    finally:
        db.close()


async def join_workers(workers):
    for thread in set(workers):
        await asyncio.to_thread(thread.join, WAIT)
        assert not thread.is_alive()


@pytest.mark.parametrize("case", ["queued-timeout", "running-timeout", "running-cancel"])
async def test_obsolete_work_neither_starts_nor_leaves_files(service, monkeypatch, case):
    loop = asyncio.get_running_loop()
    ready, resume = asyncio.Event(), threading.Event()
    queued = case == "queued-timeout"
    workers, writes = [], []

    class Slots(threading.Semaphore):
        def acquire(self, *args, **kwargs):
            workers.append(threading.current_thread())
            if queued:
                loop.call_soon_threadsafe(ready.set)
            return super().acquire(*args, **kwargs)

    def late_result(ref, url, directory, *args):
        loop.call_soon_threadsafe(ready.set)
        assert resume.wait(2 * WAIT)
        # Simulate a blocking write that already passed its cancellation check.
        directory.mkdir(exist_ok=True)
        target = directory / "stub"
        target.write_bytes(b"synthetic")
        writes.append(target)
        return remote.RemoteAudio(ref, target, ref.title)

    slots = Slots(0 if queued else 1)
    monkeypatch.setattr(remote, "_SLOTS", slots)
    monkeypatch.setattr(remote, "_extract", late_result)
    deadline = asyncio.timeout(None)
    clock = SimpleNamespace(**vars(asyncio))
    clock.timeout = Mock(return_value=deadline)
    with patch.object(ingest, "asyncio", clock):
        task = asyncio.create_task(service.prepare_stream(17, track(17, 1).stream))
        try:
            await asyncio.wait_for(ready.wait(), WAIT)
            if case == "running-cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, WAIT)
            else:
                # No skip flag. Ingest's own deadline must be sufficient.
                deadline.reschedule(loop.time())
                with pytest.raises(ValueError, match="超时"):
                    await asyncio.wait_for(task, WAIT)
        finally:
            task.cancel()
            if queued:
                slots.release()
            resume.set()
            await asyncio.gather(task, return_exceptions=True)
            await join_workers(workers)
    assert len(writes) == (0 if queued else 1)
    assert not list(service.lib.root.glob("*fetch-*"))
    assert not list(service.lib.root.rglob("*.opus"))


def channel(guild):
    ch = SimpleNamespace(id=guild + 1, guild=SimpleNamespace(id=guild))
    voice = Mock(channel=ch, disconnect=AsyncMock())
    voice.is_connected.return_value = True
    ch.connect = AsyncMock(return_value=voice)
    return ch


@pytest.mark.parametrize("other_guild", [False, True], ids=["skip", "other-guild"])
async def test_blocked_worker_does_not_stall_another_request(service, monkeypatch, other_guild):
    loop = asyncio.get_running_loop()
    started, next_started = asyncio.Event(), asyncio.Event()
    resume, workers = threading.Event(), []

    def local_worker(ref, *args):
        workers.append(threading.current_thread())
        if ref.source_id == "1":
            loop.call_soon_threadsafe(started.set)
            assert resume.wait(2 * WAIT)
        else:
            loop.call_soon_threadsafe(next_started.set)
        raise remote.RemoteAudioError("synthetic")

    monkeypatch.setattr(remote, "_extract", local_worker)
    manager = PlayerManager(prepare_stream=service.prepare_stream)
    first = channel(17)
    try:
        queue = [track(17, 1)] if other_guild else [track(17, 1), track(17, 2)]
        await manager.enqueue(first, queue, AsyncMock())
        await asyncio.wait_for(started.wait(), WAIT)
        if other_guild:
            await manager.enqueue(channel(23), [track(23, 2)], AsyncMock())
        else:
            await manager.control(first, "skip")
            assert manager.current(17) == queue[1]
        await asyncio.wait_for(next_started.wait(), WAIT)
    finally:
        resume.set()
        await manager.close()
        await join_workers(workers)


@pytest.mark.parametrize("action", ["skip", "stop", "leave", "close"])
async def test_transport_controls_interrupt_pending_io_silently(service, action):
    started, stopped, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def pending(*args, **kwargs):
        started.set()
        try:
            await release.wait()
        finally:
            stopped.set()

    service.providers.get("stub").fetch_audio = pending
    manager = PlayerManager(prepare_stream=service.prepare_stream)
    ch, notify = channel(17), AsyncMock()
    try:
        await manager.enqueue(ch, [track(17, 1)], notify)
        await asyncio.wait_for(started.wait(), WAIT)
        if action == "close":
            await asyncio.wait_for(manager.close(), WAIT)
        else:
            await manager.control(ch, action)
        await asyncio.wait_for(stopped.wait(), WAIT)
        assert manager.snapshot(17) == []
    finally:
        release.set()
        await manager.close()
    notify.assert_not_called()
    assert not list(service.lib.root.glob("fetch-*"))


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancel_during_encode_keeps_input_until_exit(service, monkeypatch, cancellations):
    loop = asyncio.get_running_loop()
    ready, resume = asyncio.Event(), threading.Event()
    input_at_exit = loop.create_future()
    validate, transcode = audio._validate, ingest.transcode

    async def local(ref, directory, **kwargs):
        path = directory / "silence.wav"
        with wave.open(str(path), "wb") as out:
            out.setparams((1, 2, 48000, 0, "NONE", ""))
            out.writeframes(bytes(48000))
        return remote.RemoteAudio(ref, path, ref.title)

    def pause_before_publish(*args):
        validate(*args)  # Real, valid FFmpeg output. Only cancellation should prevent publication.
        loop.call_soon_threadsafe(ready.set)
        assert resume.wait(2 * WAIT)

    def encode(source, *args, **kwargs):
        try:
            return transcode(source, *args, **kwargs)
        finally:
            loop.call_soon_threadsafe(input_at_exit.set_result, source.is_file())

    service.providers.get("stub").fetch_audio = local
    monkeypatch.setattr(audio, "_validate", pause_before_publish)
    monkeypatch.setattr(ingest, "transcode", encode)
    task = asyncio.create_task(service.prepare_stream(17, track(17, 1).stream))
    try:
        await asyncio.wait_for(ready.wait(), WAIT)
        source = next(service.lib.root.glob("fetch-*/silence.wav"))
        for _ in range(cancellations):
            task.cancel()
            await asyncio.sleep(0)  # Let the task process each cancellation separately.
        retained = source.is_file() and not task.done()
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
        present = await asyncio.wait_for(input_at_exit, WAIT)
    assert retained and present and task.cancelled()
    assert not source.parent.exists()
    assert not list(service.lib.root.rglob("*.opus"))
    assert not list(service.lib.root.rglob("*.partial"))
