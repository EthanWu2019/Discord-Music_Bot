"""Playback state and repeat controls with no network, music files or Discord login."""

import asyncio
import threading
import wave
from collections import deque
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from musicbot import audio, player
from musicbot.library import Track
from musicbot.player import Origin, PlayerManager


@pytest.mark.parametrize("duration", [100, 1275, 10200])
def test_actual_local_duration_and_progress_ignore_encoder_padding(tmp_path, duration):
    file = tmp_path / "test.wav"
    with wave.open(str(file), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", ""))
        stream.writeframes(bytes(96 * duration))
    path = audio.transcode(file, tmp_path, 1)
    source = audio.BufferedOpusSource(path, buffer_seconds=11)
    try:
        assert source.duration_ms == duration
        assert source.elapsed_ms == 0
        assert source.read()
        assert source.elapsed_ms == 20
        assert all(iter(source.read, b""))
        assert source.elapsed_ms == duration
        assert source.error is None
    finally:
        source.cleanup()


def test_stall_silence_never_advances_playhead(tmp_path, monkeypatch):
    release = threading.Event()

    def delayed(_):
        yield b"ABC"
        release.wait(2)

    monkeypatch.setattr(audio, "_packets", delayed)
    source = audio.BufferedOpusSource(tmp_path / "fake", 0.02)
    try:
        assert source.read() == b"ABC"
        assert source.duration_ms is None
        assert [source.read() for _ in range(10)] == [b"\xf8\xff\xfe"] * 10
        assert source.elapsed_ms == 20
    finally:
        release.set()
        source.cleanup()


class Voice:
    def __init__(self, guild=1, channel=10):
        self.channel = NS(guild=NS(id=guild), id=channel, connect=AsyncMock(return_value=self))
        self.disconnect = AsyncMock()
        self.history = deque()
        self.paused = False
        self.starts = asyncio.Queue()
        self.callback = None

    def is_connected(self):
        return True

    def play(self, source, *, after):
        assert not self.callback
        self.callback = after
        self.history.append(source)
        self.starts.put_nowait(source.path)

    def stop(self):
        self.callback = None
        self.paused = False

    def is_playing(self):
        return self.callback and not self.paused

    def is_paused(self):
        return self.paused

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def finish(self, error=None):
        callback = self.callback
        self.stop()
        callback(error)

    async def expect(self, n):
        assert await asyncio.wait_for(self.starts.get(), 2) == Path(f"{n}.opus")


class LocalSource:
    def __init__(self, path, _):
        self.path = path
        self.elapsed_ms = 0
        self.duration_ms = 234500
        self.error = None

    def cleanup(self):
        pass


def queue(*numbers):
    return [Track(x, f"T{x}", "本地", None, Path(f"{x}.opus")) for x in numbers]


@pytest.fixture
async def manager(monkeypatch):
    monkeypatch.setattr(player, "BufferedOpusSource", LocalSource)
    instance = PlayerManager(on_change=lambda *_: None)
    yield instance
    await instance.close()


async def begin(manager, *numbers, guild=1):
    v = Voice(guild)
    await manager.enqueue(v.channel, queue(*numbers), AsyncMock(), origin=Origin(44, "原点播人"))
    await v.expect(numbers[0])
    return v


async def test_repeat_one_does_not_grow_queue_skip_can_escape_and_back_keeps_requester(manager):
    v = await begin(manager, 1)
    await manager.enqueue(v.channel, queue(2), AsyncMock(), origin=Origin(45, "第二位"))
    await manager.control(v.channel, "loop")
    assert manager.playback(1).repeat == "one"
    first = manager.playback(1)
    v.finish()
    await v.expect(1)
    assert first.token != manager.playback(1).token
    assert manager.snapshot(1) == queue(1, 2)
    assert not manager.playback(1).has_previous
    await manager.control(v.channel, "skip")
    await v.expect(2)
    assert manager.playback(1).origin == Origin(45, "第二位")
    await manager.control(v.channel, "previous")
    await v.expect(1)
    assert manager.snapshot(1) == queue(1, 2)
    assert manager.playback(1).origin == first.origin
    with pytest.raises(ValueError, match="上一首"):
        await manager.control(v.channel, "previous")


async def test_repeat_all_rotates_only_one_occurrence_and_back_does_not_duplicate(manager):
    v = await begin(manager, 1, 2, 3)
    for _ in range(2):
        await manager.control(v.channel, "loop")
    assert manager.playback(1).repeat == "all"
    manager.max_queue = 3
    for nxt in (2, 3, 1, 2):
        v.finish()
        await v.expect(nxt)
        assert len(manager.snapshot(1)) == 3
    await manager.control(v.channel, "previous")
    await v.expect(1)
    assert manager.snapshot(1) == queue(1, 2, 3)
    await manager.control(v.channel, "skip")
    await v.expect(2)
    assert manager.snapshot(1) == queue(2, 3, 1)
    await manager.control(v.channel, "remove")
    await v.expect(3)
    assert manager.snapshot(1) == queue(3, 1)
    await manager.control(v.channel, "previous")
    await v.expect(1)
    assert manager.snapshot(1) == queue(1, 3)
    await manager.control(v.channel, "loop")
    assert manager.playback(1).repeat == "off"


async def test_remove_and_stale_button_cannot_skip_the_next_duplicate(manager):
    v = await begin(manager, 1, 1, 2)
    token = manager.playback(1).token
    late = v.callback
    results = await asyncio.gather(
        *(manager.control(v.channel, "remove", expected=token) for _ in range(2)),
        return_exceptions=True,
    )
    await v.expect(1)
    late(None)
    await asyncio.sleep(0)
    assert sum(isinstance(r, ValueError) for r in results) == 1
    assert manager.snapshot(1) == queue(1, 2)
    assert not manager.playback(1).has_previous
    assert manager.playback(1).token != token


@pytest.mark.parametrize("action", ["previous", "pause", "loop", "remove", "skip"])
async def test_wrong_voice_channel_is_denied(manager, action):
    await begin(manager, 1, 2)
    with pytest.raises(ValueError, match="机器人所在"):
        await manager.control(Voice(channel=77).channel, action)
    assert manager.snapshot(1) == queue(1, 2)


async def test_pause_and_loop_do_not_cross_guilds_and_last_remove_resets(manager):
    v = await begin(manager, 1)
    await begin(manager, 1, guild=2)
    v.history[-1].elapsed_ms = 9555
    await manager.control(v.channel, "pause")
    await manager.control(v.channel, "loop")
    first, second = manager.playback(1), manager.playback(2)
    assert (first.phase, first.elapsed_ms, first.repeat) == ("paused", 9555, "one")
    assert (second.phase, second.elapsed_ms, second.repeat) == ("playing", 0, "off")
    await manager.control(v.channel, "resume")
    assert manager.playback(1).phase == "playing"
    await manager.control(v.channel, "remove")
    assert manager.playback(1) is None
    assert manager.snapshot(2) == queue(1)
    await manager.enqueue(v.channel, queue(2), AsyncMock(), origin=Origin(44, "原创"))
    await v.expect(2)
    assert manager.playback(1).repeat == "off"
    assert not manager.playback(1).has_previous


async def test_previous_at_capacity_is_non_destructive(manager):
    manager.max_queue = 2
    v = await begin(manager, 1, 2)
    v.finish()
    await v.expect(2)
    await manager.enqueue(v.channel, queue(3), AsyncMock())
    with pytest.raises(ValueError, match="已满"):
        await manager.control(v.channel, "previous")
    assert manager.snapshot(1) == queue(2, 3)
    assert v.is_playing()


async def test_error_or_soundcheck_never_enters_an_endless_repeat(manager):
    v = await begin(manager, 1, 2)
    await manager.control(v.channel, "loop")
    v.finish(RuntimeError())
    await v.expect(2)
    assert manager.snapshot(1) == queue(2)
    assert not manager.playback(1).has_previous
    await manager.control(v.channel, "stop")
    await manager.enqueue(v.channel, queue(0), AsyncMock(), origin=Origin(44, "检查"))
    await v.expect(0)
    with pytest.raises(ValueError, match="试音"):
        await manager.control(v.channel, "loop")
    v.finish()
    await asyncio.sleep(0)
    assert manager.playback(1) is None


async def test_entire_play_command_to_live_controls_and_metadata(tmp_path, monkeypatch):
    from unittest.mock import Mock

    import discord

    from musicbot import panels
    from musicbot.client import MusicClient
    from musicbot.config import Settings
    from musicbot.ingest import Ingest
    from musicbot.panel import PanelButton

    monkeypatch.setattr(panels, "MIN_EDIT", 0.01)
    monkeypatch.setattr(player, "BufferedOpusSource", LocalSource)
    async with MusicClient(Settings(tmp_path, metadata=False)) as bot:
        bot._connection.user = NS(id=123)
        bot.ingest = Ingest(bot.settings, bot.library, Mock())
        folder = tmp_path / "audio" / "1"
        folder.mkdir(parents=True)
        path = folder / "1.opus"
        path.touch()
        one = bot.library.register(1, "First", path)
        path2 = folder / "2.opus"
        path2.touch()
        two = bot.library.register(1, "Second", path2)
        bot.library.create(1, "Mix", 11)
        for t in (one, two):
            bot.library.add(1, "Mix", t.id)
        v = Voice()
        channel = Mock(spec=discord.VoiceChannel)
        channel.guild = NS(id=1, me=object())
        channel.id = 10
        channel.permissions_for.return_value = discord.Permissions(3165184)
        channel.connect = AsyncMock(return_value=v)
        v.channel = channel
        posted = asyncio.Queue()
        msg = NS(id=456, author=bot.user, flags=NS(ephemeral=False))

        async def send(**kwargs):
            posted.put_nowait(kwargs["view"])
            return msg

        msg.edit = AsyncMock(side_effect=send)
        target = NS(send=AsyncMock(side_effect=send))
        bot.get_partial_messageable = Mock(return_value=target)
        i = NS(
            guild_id=1,
            channel_id=3,
            user=NS(id=11, voice=NS(channel=channel), display_name="Listener"),
            client=bot,
            message=msg,
            response=NS(is_done=lambda: True, defer=AsyncMock()),
            edit_original_response=AsyncMock(),
        )
        await bot.tree.get_command("playlist").get_command("play").callback(i, "Mix")
        assert await asyncio.wait_for(v.starts.get(), 2) == path
        view = await asyncio.wait_for(posted.get(), 2)
        assert "Listener" in str(view.to_components()) and "First" in str(view.to_components())
        await bot.tree.get_command("now").callback(i)
        assert i.edit_original_response.await_args.kwargs["view"].has_components_v2()
        for action, expected in (
            ("pause", "继续"),
            ("resume", "暂停"),
            ("loop", "单曲"),
            ("remove", "Second"),
        ):
            button = next(
                c for c in view.walk_children() if isinstance(c, PanelButton) and c.action == action
            )
            await button.callback(i)
            view = await asyncio.wait_for(posted.get(), 2)
            assert expected in str(view.to_components())
        assert await asyncio.wait_for(v.starts.get(), 2) == path2
        assert bot.players.snapshot(1) == [two]
        assert bot.library.tracks(1, "Mix") == [one, two]
        assert bot.library.track(1, one.id) == one and path.exists()
        target.send.assert_awaited_once()
        await bot.players.control(channel, "stop")
        assert bot.players.playback(1) is None
