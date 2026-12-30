"""Exercise the real queue, timers and transitions without a Discord account."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from musicbot import player
from musicbot.library import Track
from musicbot.player import PlayerManager
from musicbot.providers import LibraryFile


class Source:
    def __init__(self, path, buffer_seconds):
        self.path = path
        self.buffer = buffer_seconds
        self.closed = False
        self.error = None

    def cleanup(self):
        self.closed = True


class Channel:
    def __init__(self, guild=1, channel=101):
        self.guild = SimpleNamespace(id=guild)
        self.id = channel
        self.voice = Voice(self)
        self.connect = AsyncMock(return_value=self.voice)


class Voice:
    def __init__(self, channel):
        self.channel = channel
        self.connected = True
        self.paused = False
        self.history = []
        self.after = None
        self.disconnect = AsyncMock(side_effect=self._disconnect)

    def is_connected(self):
        return self.connected

    async def move_to(self, channel, *, timeout):
        self.channel = channel

    async def _disconnect(self, *, force):
        assert force
        self.connected = False

    def play(self, source, *, after):
        assert self.connected and self.after is None
        self.history.append(source)
        self.after = after

    def is_playing(self):
        return self.after is not None and not self.paused

    def is_paused(self):
        return self.paused

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def stop(self):
        if self.after is not None:
            self.after = None
            self.paused = False
            self.history[-1].cleanup()

    async def finish(self, error=None):
        callback = self.after
        self.stop()
        await asyncio.to_thread(callback, error)


def track(n):
    return Track(n, f"test-{n}", "上传", None, Path(f"{n}.opus"))


def library_track(guild=1):
    return Track(7, "library", "曲库", None, None, asset=LibraryFile(guild_id=guild, name="clip.flac"))


async def until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.002)


@pytest.fixture(autouse=True)
def fake_audio(monkeypatch):
    monkeypatch.setattr(player, "BufferedOpusSource", Source)


@pytest.fixture
async def manager():
    instance = PlayerManager()
    yield instance
    await instance.close()


async def test_guilds_play_concurrently_and_joins_are_serialised(manager):
    a, b = Channel(), Channel(2, 201)
    gate = asyncio.Event()

    async def slow_join(**kwargs):
        await gate.wait()
        return a.voice

    a.connect.side_effect = slow_join
    notify = AsyncMock()
    first = asyncio.create_task(manager.enqueue(a, [track(1)], notify))
    await until(lambda: a.connect.await_count == 1)
    second = asyncio.create_task(manager.enqueue(a, [track(2)], notify))
    assert await asyncio.wait_for(manager.enqueue(b, [track(3)], notify), 1) == 1
    await until(b.voice.is_playing)
    gate.set()
    assert await asyncio.gather(first, second) == [1, 2]
    await until(a.voice.is_playing)
    a.connect.assert_awaited_once_with(
        timeout=20, reconnect=True, self_deaf=True, cls=player.MusicVoiceClient
    )
    assert a.voice.history[-1].buffer == 8
    assert manager.snapshot(1) == [track(1), track(2)]
    assert manager.current(2) == track(3)
    await a.voice.finish()
    await until(lambda: len(a.voice.history) == 2)
    assert manager.current(1) == track(2)
    await manager.control(a, "leave")
    assert not manager.snapshot(1) and b.voice.is_playing()


async def test_no_channel_takeover_until_idle(manager):
    a, b = Channel(), Channel(channel=102)
    await manager.enqueue(a, [track(1)], AsyncMock())
    await until(a.voice.is_playing)
    await manager.control(a, "pause")
    with pytest.raises(ValueError, match="其他语音频道"):
        await manager.enqueue(b, [track(2)], AsyncMock())
    with pytest.raises(ValueError, match="所在的语音频道"):
        await manager.control(b, "stop")
    await manager.control(a, "stop")
    await manager.enqueue(b, [track(3)], AsyncMock())
    await until(a.voice.is_playing)
    assert a.voice.channel is b
    b.connect.assert_not_awaited()
    await manager.disconnected(1, channel_id=a.id)
    assert manager.current(1) == track(3)
    await manager.disconnected(1, channel_id=b.id)
    assert not manager.snapshot(1)
    assert not a.voice.is_playing()
    a.voice.disconnect.assert_not_awaited()


async def test_same_song_late_callback_does_not_skip_next(manager):
    channel = Channel()
    song = track(1)
    await manager.enqueue(channel, [song, song, track(2)], AsyncMock())
    await until(channel.voice.is_playing)
    old = channel.voice.after
    await manager.control(channel, "skip")
    await until(lambda: len(channel.voice.history) == 2)
    await asyncio.to_thread(old, None)
    assert manager.snapshot(1) == [song, track(2)]
    await manager.control(channel, "clear")
    assert manager.snapshot(1) == [song]
    assert channel.voice.is_playing()


async def test_failed_move_never_plays_in_previous_channel(manager):
    a, b = Channel(), Channel(channel=102)
    await manager.enqueue(a, [track(1)], AsyncMock())
    await until(a.voice.is_playing)
    await manager.control(a, "stop")
    a.voice.move_to = AsyncMock()  # Discord timed out and retained its old channel.
    with pytest.raises(ValueError, match="目标语音频道"):
        await manager.enqueue(b, [track(2)], AsyncMock())
    assert not manager.snapshot(1) and not a.voice.connected
    assert len(a.voice.history) == 1


async def test_gateway_reconnect_event_preserves_active_session_but_kick_removes_it(manager):
    channel = Channel()
    await manager.enqueue(channel, [track(1)], AsyncMock())
    await until(channel.voice.is_playing)
    guild = channel.guild
    guild.me = SimpleNamespace(voice=None)
    guild.voice_client = channel.voice
    channel.voice.guild = guild
    event = asyncio.create_task(manager.disconnected(1, channel_id=channel.id))
    await asyncio.sleep(0)
    guild.me.voice = SimpleNamespace(channel=channel)
    await event
    assert manager.current(1) == track(1)
    guild.me.voice = guild.voice_client = None
    await manager.disconnected(1, channel_id=channel.id)
    assert manager.snapshot(1) == []
    channel.voice.disconnect.assert_not_awaited()


async def test_shuffle_keeps_current_and_queue_limit_is_atomic(monkeypatch):
    manager = PlayerManager(max_queue=3)
    channel = Channel()
    with pytest.raises(ValueError, match="绑定"):
        await manager.enqueue(channel, [Track(1, "ref", "url", None, None)], AsyncMock())
    channel.connect.assert_not_awaited()
    await manager.enqueue(channel, [track(1), track(2)], AsyncMock())
    with pytest.raises(ValueError, match="最多"):
        await manager.enqueue(channel, [track(3), track(4)], AsyncMock())
    assert manager.snapshot(1) == [track(1), track(2)]
    await manager.enqueue(channel, [track(3)], AsyncMock())
    monkeypatch.setattr(player.random, "shuffle", lambda items: items.reverse())
    await manager.control(channel, "shuffle")
    assert manager.snapshot(1) == [track(1), track(3), track(2)]
    await manager.close()


@pytest.mark.parametrize("action", ["pause", "stop", "eof"])
async def test_idle_disconnects_on_pause_stop_and_end(action):
    manager = PlayerManager(idle_seconds=0.03)
    channel = Channel()
    await manager.enqueue(channel, [track(1)], AsyncMock())
    await until(channel.voice.is_playing)
    if action == "eof":
        await channel.voice.finish()
    else:
        await manager.control(channel, action)
    await until(lambda: not channel.voice.connected)
    channel.voice.disconnect.assert_awaited_once_with(force=True)
    assert manager.snapshot(1) == []
    await manager.close()


async def test_resume_and_new_song_cancel_idle_timer():
    manager = PlayerManager(idle_seconds=0.04)
    channel = Channel()
    await manager.enqueue(channel, [track(1)], AsyncMock())
    await until(channel.voice.is_playing)
    await manager.control(channel, "pause")
    await manager.control(channel, "resume")
    await asyncio.sleep(0.08)
    assert channel.voice.is_playing()
    await manager.control(channel, "stop")
    await manager.enqueue(channel, [track(2)], AsyncMock())
    await asyncio.sleep(0.08)
    assert channel.voice.is_playing() and manager.current(1) == track(2)
    channel.voice.disconnect.assert_not_awaited()
    await manager.close()


async def test_skip_during_buffering_closes_old_source(manager, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    sources = []

    def load(path, buffer_seconds):
        source = Source(path, buffer_seconds)
        sources.append(source)
        if len(sources) == 1:
            started.set()
            assert release.wait(2)
        return source

    monkeypatch.setattr(player, "BufferedOpusSource", load)
    channel = Channel()
    await manager.enqueue(channel, [track(1), track(2)], AsyncMock())
    await until(started.is_set)
    await manager.control(channel, "skip")
    release.set()
    await until(channel.voice.is_playing)
    assert sources[0].closed and channel.voice.history == [sources[1]]
    assert manager.current(1) == track(2)


async def test_library_prepares_only_when_track_becomes_current():
    channel = Channel()
    prepare = AsyncMock(return_value=Path("prepared.opus"))
    manager = PlayerManager(prepare_asset=prepare)
    song = library_track()
    await manager.enqueue(channel, [track(1), song], AsyncMock())
    await until(channel.voice.is_playing)
    prepare.assert_not_awaited()
    await channel.voice.finish()
    await until(channel.voice.is_playing)
    prepare.assert_awaited_once_with(1, song.asset)
    assert channel.voice.history[-1].path == Path("prepared.opus")
    await manager.close()


async def test_library_rejects_cross_guild_and_unconfigured_assets_before_connect(manager):
    channel = Channel()
    with pytest.raises(ValueError, match="授权曲库"):
        await manager.enqueue(channel, [library_track()], AsyncMock())
    prepare = AsyncMock()
    configured = PlayerManager(prepare_asset=prepare)
    with pytest.raises(ValueError, match="本服务器"):
        await configured.enqueue(channel, [track(1), library_track(guild=2)], AsyncMock())
    channel.connect.assert_not_awaited()
    prepare.assert_not_awaited()
    assert not configured.snapshot(1)
    await configured.close()


async def test_skip_during_library_preparation_never_starts_stale_file():
    channel = Channel()
    started, release = asyncio.Event(), asyncio.Event()

    async def prepare(guild, asset):
        started.set()
        await release.wait()
        return Path("stale.opus")

    manager = PlayerManager(prepare_asset=prepare)
    await manager.enqueue(channel, [library_track(), track(2)], AsyncMock())
    await asyncio.wait_for(started.wait(), 2)
    await manager.control(channel, "skip")
    try:
        await until(channel.voice.is_playing)
    finally:
        release.set()
    await asyncio.sleep(0)
    assert manager.current(1) == track(2)
    await manager.close()
    assert [source.path for source in channel.voice.history] == [track(2).path]


async def test_library_preparation_failure_continues_with_next_song():
    channel = Channel()
    notify = AsyncMock()
    prepare = AsyncMock(side_effect=FileNotFoundError)
    manager = PlayerManager(prepare_asset=prepare)
    await manager.enqueue(channel, [library_track(), track(2)], notify)
    await until(channel.voice.is_playing)
    await until(lambda: notify.await_count == 2)
    assert any("已跳过" in call.args[0] for call in notify.await_args_list)
    assert manager.snapshot(1) == [track(2)]
    assert [source.path for source in channel.voice.history] == [track(2).path]
    await manager.close()


async def test_source_failures_advance_and_notification_failure_is_isolated(manager, monkeypatch):
    def load(path, buffer_seconds):
        if path == track(1).path:
            raise FileNotFoundError
        return Source(path, buffer_seconds)

    monkeypatch.setattr(player, "BufferedOpusSource", load)
    channel = Channel()
    notify = AsyncMock(side_effect=PermissionError)
    await manager.enqueue(channel, [track(1), track(2), track(3)], notify)
    await until(channel.voice.is_playing)
    assert manager.current(1) == track(2)
    channel.voice.history[-1].error = ValueError("corrupt")
    await channel.voice.finish()
    await until(channel.voice.is_playing)
    assert manager.current(1) == track(3)
    await until(lambda: notify.await_count == 4)


async def test_interrupted_voice_recovers_once_without_draining_queue(manager):
    channel = Channel()
    await manager.enqueue(channel, [track(1), track(2)], AsyncMock())
    await until(channel.voice.is_playing)
    channel.voice.connected = False
    await channel.voice.finish()
    await asyncio.sleep(0.02)
    assert manager.snapshot(1) == [track(1), track(2)]
    channel.voice.connected = True
    await until(channel.voice.is_playing)
    assert channel.voice.history[-1].path == track(1).path
    channel.voice.connected = False
    await channel.voice.finish()
    await until(lambda: manager.current(1) == track(2))
    channel.voice.connected = True
    await until(channel.voice.is_playing)
    assert channel.voice.history[-1].path == track(2).path


async def test_permanent_outage_is_bounded():
    manager = PlayerManager(reconnect_seconds=0.05)
    channel = Channel()
    await manager.enqueue(channel, [track(1), track(2)], AsyncMock())
    await until(channel.voice.is_playing)
    channel.voice.connected = False
    await channel.voice.finish()
    await until(lambda: channel.voice.disconnect.await_count == 1)
    assert not manager.snapshot(1)
    await manager.close()


async def test_join_failure_and_shutdown(manager):
    channel = Channel()
    channel.connect.side_effect = TimeoutError
    with pytest.raises(ValueError, match="无法加入"):
        await manager.enqueue(channel, [track(1)], AsyncMock())
    assert manager.snapshot(1) == []
    channel.connect.side_effect = None
    await manager.enqueue(channel, [track(2)], AsyncMock())
    await until(channel.voice.is_playing)
    await manager.close()
    channel.voice.disconnect.assert_awaited_once()
    with pytest.raises(ValueError, match="关闭"):
        await manager.enqueue(channel, [track(3)], AsyncMock())


async def test_shutdown_waits_for_in_flight_connect(manager):
    channel = Channel()
    gate = asyncio.Event()

    async def slow_join(**kwargs):
        await gate.wait()
        return channel.voice

    channel.connect.side_effect = slow_join
    join = asyncio.create_task(manager.enqueue(channel, [track(1)], AsyncMock()))
    await until(lambda: channel.connect.await_count == 1)
    closing = asyncio.create_task(manager.close())
    await asyncio.sleep(0)
    gate.set()
    with pytest.raises(ValueError, match="关闭"):
        await join
    await closing
    channel.voice.disconnect.assert_awaited_once_with(force=True)
    assert not channel.voice.history


async def test_transport_connected_but_sender_not_ready(manager):
    channel = Channel()
    dave = SimpleNamespace(ready=False, can_encrypt=False)
    channel.voice._connection = SimpleNamespace(dave_protocol_version=1, dave_session=dave)
    await manager.enqueue(channel, [track(1)], AsyncMock())
    await asyncio.sleep(0.08)
    assert not channel.voice.history
    dave.ready = True
    await asyncio.sleep(0.08)
    assert not channel.voice.history
    dave.can_encrypt = True
    await until(channel.voice.is_playing)
    assert len(channel.voice.history) == 1


async def test_muted_session_does_not_consume_audio():
    manager = PlayerManager(reconnect_seconds=0.08)
    channel = Channel()
    channel.guild.me = SimpleNamespace(
        voice=SimpleNamespace(mute=True, self_mute=False, suppress=False)
    )
    notify = AsyncMock()
    await manager.enqueue(channel, [track(1)], notify)
    await until(lambda: notify.await_count == 1)
    assert "静音" in notify.await_args.args[0]
    assert not channel.voice.history and not channel.voice.connected
    await manager.close()


async def test_skip_during_voice_handshake(manager):
    channel = Channel()
    dave = SimpleNamespace(ready=False, can_encrypt=False)
    channel.voice._connection = SimpleNamespace(dave_protocol_version=1, dave_session=dave)
    await manager.enqueue(channel, [track(1), track(2)], AsyncMock())
    await asyncio.sleep(0.03)
    await manager.control(channel, "skip")
    dave.ready = dave.can_encrypt = True
    await until(channel.voice.is_playing)
    assert [s.path for s in channel.voice.history] == [track(2).path]


async def test_normal_soundcheck_stays_in_channel_during_idle_grace(manager):
    channel = Channel()
    assert manager.idle_seconds == 1200
    await manager.enqueue(channel, [track(0)], AsyncMock())
    await until(channel.voice.is_playing)
    await channel.voice.finish()
    await until(lambda: manager.current(1) is None)
    await asyncio.sleep(0.05)
    assert channel.voice.connected
    channel.voice.disconnect.assert_not_awaited()
    await manager.enqueue(channel, [track(2)], AsyncMock())
    await until(channel.voice.is_playing)
    assert channel.connect.await_count == 1
