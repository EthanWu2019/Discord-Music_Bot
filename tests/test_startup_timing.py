"""Measure handoff timing with a virtual clock and a local voice stand-in."""

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from musicbot import player
from musicbot.library import Track
from musicbot.providers import LibraryFile


@pytest.fixture
def setup(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=player.__name__)
    clock = SimpleNamespace(ms=0)
    monkeypatch.setattr(player, "_clock_ms", lambda: clock.ms)
    guild = SimpleNamespace(id=98273124)
    channel = SimpleNamespace(id=978345, guild=guild)
    voice = SimpleNamespace(
        channel=channel, is_connected=lambda: True, stop=Mock(), disconnect=AsyncMock()
    )
    started = asyncio.Queue()

    async def connect(**kwargs):
        clock.ms += 248
        return voice

    async def prepare(*args):
        clock.ms += 111
        return Path("private-title.opus")

    def prefetch(*args):
        clock.ms += 11
        return SimpleNamespace(error=None, cleanup=Mock())

    async def ready(*args):
        clock.ms += 404

    def play(source, *, after):
        clock.ms += 3
        started.put_nowait(after)

    monkeypatch.setattr(player, "BufferedOpusSource", prefetch)
    monkeypatch.setattr(player, "wait_ready", ready)
    channel.connect = connect
    voice.play = play
    track = Track(
        6894376,
        "private-title",
        "local",
        "https://example.invalid/private",
        None,
        asset=LibraryFile(guild.id, "private-name.wav"),
    )
    return channel, track, voice, clock, started, player.PlayerManager(prepare_asset=prepare)


def timings(caplog):
    messages = [record.getMessage() for record in caplog.records if record.name == player.__name__]
    assert not any(
        s in " ".join(messages) for s in ("98273124", "978345", "6894376", "private", "https")
    )
    return [m for m in messages if m.startswith("Playback startup ")]


async def test_batch_charges_one_join_and_separates_queue_wait(setup, caplog):
    channel, track, _, clock, started, manager = setup
    try:
        await manager.enqueue(channel, [track, track], AsyncMock())
        after = await asyncio.wait_for(started.get(), 2)
        clock.ms += 5000
        after(None)
        await asyncio.wait_for(started.get(), 2)
        assert timings(caplog) == [
            "Playback startup admission_ms=0 join_ms=248 queue_ms=0 prepare_ms=111 "
            "prefetch_wait_ms=0 prefetch_ms=11 ready_ms=404 handoff_ms=3 total_ms=777 retry=0",
            "Playback startup admission_ms=0 join_ms=0 queue_ms=5529 prepare_ms=111 "
            "prefetch_wait_ms=0 prefetch_ms=11 ready_ms=404 handoff_ms=3 total_ms=6058 retry=0",
        ]
    finally:
        await manager.close()


async def test_reconnect_begins_a_fresh_measurement(setup, caplog):
    channel, track, voice, clock, started, manager = setup
    try:
        await manager.enqueue(channel, [track], AsyncMock())
        after = await asyncio.wait_for(started.get(), 2)
        clock.ms += 12500
        voice.is_connected = lambda: False
        after(None)
        await asyncio.wait_for(started.get(), 2)
        retry = timings(caplog)[-1]
        assert "join_ms=0 queue_ms=0" in retry and "total_ms=529 retry=1" in retry
    finally:
        await manager.close()


async def test_failed_handoff_reports_no_success_or_sensitive_ids(setup, caplog):
    channel, track, voice, _, _, manager = setup
    voice.play = Mock(side_effect=RuntimeError("https://example.invalid/private"))
    messages = asyncio.Queue()
    try:
        await manager.enqueue(channel, [track], messages.put)
        assert "失败" in await asyncio.wait_for(messages.get(), 2)
        assert timings(caplog) == []
    finally:
        await manager.close()


async def test_failed_preparation_records_cost_but_not_the_request(setup, caplog):
    channel, track, _, clock, _, manager = setup

    async def fail(*args):
        clock.ms += 3210
        raise RuntimeError("https://example.invalid/private")

    manager.prepare_asset = fail
    messages = asyncio.Queue()
    try:
        await manager.enqueue(channel, [track], messages.put)
        assert "失败" in await asyncio.wait_for(messages.get(), 2)
        assert timings(caplog) == []
        assert "Playback preparation failed join_ms=248 queue_ms=0 prepare_ms=3210" in caplog.text
    finally:
        await manager.close()
