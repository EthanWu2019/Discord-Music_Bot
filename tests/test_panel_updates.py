"""Simulate Discord edits, slow requests, cross-channel moves and stale clicks."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from musicbot import panels
from musicbot.library import Track
from musicbot.metadata import Details
from musicbot.panel import PanelButton
from musicbot.panels import Panels, QueuePages
from musicbot.player import Origin, Playback
from musicbot.preview import Preview


def snapshot(n=1, channel=123):
    return Playback(
        f"{n:016x}",
        Track(n, f"track-{n}", "本地", None, None),
        Origin(channel, f"requester-{n}"),
        "playing",
        "off",
        2,
        False,
        60000,
        160000,
    )


def as_text(call):
    return json.dumps(call.kwargs["view"].to_components(), ensure_ascii=False)


async def wait(predicate):
    async with asyncio.timeout(2):
        while not predicate():  # noqa: ASYNC110 - observe mock calls independently of the writer
            await asyncio.sleep(0.005)


@pytest.fixture
async def ui(monkeypatch):
    monkeypatch.setattr(panels, "TICK", 0.025)
    monkeypatch.setattr(panels, "MIN_EDIT", 0.01)
    destinations = {}
    states = {1: snapshot()}

    def target(channel, *, guild_id):
        key = (guild_id, channel)
        if key not in destinations:
            msg = NS(id=channel + 200, edit=AsyncMock())
            destinations[key] = NS(send=AsyncMock(return_value=msg), msg=msg)
        return destinations[key]

    players = NS(playback=states.get, control=AsyncMock(), snapshot=Mock())
    display = NS(get=AsyncMock(return_value=Details()), cached=Mock(return_value=None))
    bot = NS(
        user=NS(id=999),
        players=players,
        get_partial_messageable=target,
        ingest=NS(display=display),
    )
    bot.panels = Panels(bot)
    yield bot.panels, states, target(123, guild_id=1), destinations
    await bot.panels.close()
    assert not bot.panels._writers
    assert not bot.panels._tasks


async def test_track_progress_pause_change_and_finalization_edit_a_single_post(ui):
    panel, states, ch, destinations = ui
    panel.changed(1)
    await wait(lambda: ch.send.await_count)
    assert "track-1" in as_text(ch.send.await_args)
    states[1] = replace(states[1], elapsed_ms=67000)
    await wait(lambda: ch.msg.edit.await_count >= 1)
    assert "01:07" in as_text(ch.msg.edit.await_args)
    states[1] = replace(states[1], phase="paused")
    panel.changed(1)
    await wait(lambda: ch.msg.edit.await_count >= 2)
    assert "继续" in as_text(ch.msg.edit.await_args)
    await asyncio.sleep(0.075)
    assert ch.msg.edit.await_count == 2
    panel.changed(1, "refresh")
    await wait(lambda: ch.msg.edit.await_count >= 3)
    states[1] = snapshot(2)
    panel.changed(1)
    await wait(lambda: ch.msg.edit.await_count >= 4)
    assert "track-2" in as_text(ch.msg.edit.await_args)
    assert "requester-1" not in as_text(ch.msg.edit.await_args)
    states.clear()
    panel.changed(1, "finished")
    await wait(lambda: not panel._writers)
    last = as_text(ch.msg.edit.await_args)
    assert "播放完毕" in last and "custom_id" not in last
    assert ch.send.await_count == 1 and len(destinations) == 1
    assert ch.send.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []


async def test_moving_between_text_channels_closes_old_controls_without_leaking_the_next_song(ui):
    panel, states, ch, destinations = ui
    panel.changed(1)
    await wait(lambda: ch.send.await_count)
    states[1] = snapshot(2, 321)
    panel.changed(1)
    await wait(lambda: (1, 321) in destinations and destinations[1, 321].send.await_count)
    last = as_text(ch.msg.edit.await_args)
    assert "转移" in last and "track-2" not in last and "custom_id" not in last
    assert "track-2" in as_text(destinations[1, 321].send.await_args)


async def test_slow_discord_never_blocks_another_guild_and_late_writes_cannot_win(ui):
    panel, states, ch, destinations = ui
    race = asyncio.Event()

    async def delayed(**kw):
        await race.wait()
        return ch.msg

    ch.send.side_effect = delayed
    panel.changed(1)
    await wait(lambda: ch.send.await_count)
    states[2] = snapshot(8, 234)
    panel.changed(2)
    states[1] = snapshot(2)
    panel.changed(1)
    await wait(lambda: (2, 234) in destinations and destinations[2, 234].send.await_count)
    assert "track-8" in as_text(destinations[2, 234].send.await_args)
    race.set()
    await wait(lambda: ch.msg.edit.await_count)
    assert "track-2" in as_text(ch.msg.edit.await_args)
    assert ch.send.await_count == 1


async def test_late_metadata_does_not_replace_another_song(ui):
    panel, states, ch, _ = ui
    release = asyncio.Event()

    async def get(guild, url):
        if url == "old":
            await release.wait()
            return Details(artist="late")
        return Details(artist="new")

    panel.bot.ingest.display.get = get
    states[1] = replace(states[1], track=replace(states[1].track, url="old"))
    panel.changed(1)
    await wait(lambda: ch.send.await_count)
    states[1] = snapshot(3)
    panel.changed(1)
    release.set()
    await wait(lambda: ch.msg.edit.await_count)
    assert "new" in as_text(ch.msg.edit.await_args)
    assert not any("late" in as_text(call) for call in ch.msg.edit.await_args_list)


async def test_deletion_does_not_respawn_or_spam_the_channel(ui):
    panel, states, ch, _ = ui
    panel.changed(1)
    await wait(lambda: ch.send.await_count)
    ch.msg.edit.side_effect = discord.NotFound(NS(status=404, reason="missing"), "not found")
    states[1] = replace(states[1], elapsed_ms=87000)
    panel.changed(1)
    await wait(lambda: ch.msg.edit.await_count)
    for _ in range(5):
        panel.changed(1)
        await asyncio.sleep(0.02)
    assert ch.send.await_count == ch.msg.edit.await_count == 1


def interaction():
    channel = Mock(spec=discord.VoiceChannel)
    channel.guild = NS(id=1)
    return NS(
        message=NS(id=323, flags=NS(ephemeral=False), author=NS(id=999)),
        guild_id=1,
        user=NS(voice=NS(channel=channel)),
        response=NS(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


async def test_queued_click_revalidates_channel_message_and_token(ui):
    panel, states, ch, _ = ui
    panel.changed(1)
    await wait(lambda: ch.send.await_count)
    i = interaction()
    token = states[1].token
    await panel.click(i, token, "pause")
    panel.bot.players.control.assert_awaited_once_with(i.user.voice.channel, "pause", expected=token)
    i.message.id += 1
    with pytest.raises(ValueError, match="切换"):
        await panel.click(i, token, "skip")
    i.message.id -= 1
    with pytest.raises(ValueError, match="切换"):
        await panel.click(i, snapshot(2).token, "remove")
    i.user.voice = None
    with pytest.raises(ValueError, match="加入"):
        await panel.click(i, token, "loop")
    assert panel.bot.players.control.await_count == 1


async def test_private_current_card_refresh_and_last_song_removal(ui):
    panel, states, _, _ = ui
    i = interaction()
    i.message.flags.ephemeral = True
    token = states[1].token
    await panel.click(i, token, "refresh")
    assert "track-1" in as_text(i.edit_original_response.await_args)
    panel.bot.players.control.side_effect = lambda *a, **kw: states.clear()
    await panel.click(i, token, "remove")
    assert "已移除" in as_text(i.edit_original_response.await_args)


async def test_live_queue_button_keeps_pages_private(ui):
    panel, states, ch, _ = ui
    panel.changed(1)
    await wait(lambda: ch.send.await_count)
    i = interaction()
    panel.bot.players.snapshot.return_value = [snapshot(x).track for x in range(1, 14)]
    await panel.click(i, states[1].token, "queue")
    response = i.response.send_message.await_args
    assert response.kwargs["ephemeral"]
    pager = response.kwargs["view"]
    assert isinstance(pager, QueuePages) and pager.previous.disabled
    await pager.show(i, 1)
    assert pager.next_page.disabled
    assert "track-13" in i.response.edit_message.await_args.kwargs["content"]


async def test_preview_buttons_are_isolated_from_all_live_state(ui):
    panel, _, _, _ = ui
    i = interaction()
    card = Preview().view({})
    for action in ["loop", "pause", "resume", "refresh", "skip", "previous", "remove", "queue"]:
        item = next(
            x for x in card.walk_children() if isinstance(x, PanelButton) and x.action == action
        )
        await panel.click(i, item.token, action)
        if action != "queue":
            card = i.response.edit_message.await_args.kwargs["view"]
            assert "静音示例" in as_text(i.response.edit_message.await_args)
    assert i.response.send_message.await_args.kwargs["ephemeral"]
    panel.bot.players.control.assert_not_awaited()
    panel.bot.players.snapshot.assert_not_called()
    panel.bot.ingest.display.get.assert_not_awaited()
    assert not panel._writers


async def test_rejected_emoji_falls_back_to_working_controls_without_resending_forever(ui):
    panel, states, ch, _ = ui
    panel.icons = {"pause": 234, "record": 333}
    invalid = discord.HTTPException(NS(status=400, reason="bad asset"), "Bad emoji")
    ch.send.side_effect = [invalid, ch.msg]
    panel.changed(1)
    await wait(lambda: ch.send.await_count == 2)
    assert "np_pause" in as_text(ch.send.await_args_list[0])
    assert "np_pause" not in as_text(ch.send.await_args)
    assert "暂停" in as_text(ch.send.await_args)
    states[1] = replace(states[1], elapsed_ms=68000)
    await wait(lambda: ch.msg.edit.await_count)
    assert "np_pause" not in as_text(ch.msg.edit.await_args)
    assert ch.send.await_count == 2


async def test_loading_card_can_gain_creator_and_cover_when_playback_starts(ui):
    panel, states, ch, _ = ui
    url = "https://www.bilibili.com/video/BV1234567890"
    artwork = "https://i1.hdslb.com/bfs/archive/example.jpg"
    states[1] = replace(states[1], phase="preparing", track=replace(states[1].track, url=url))
    panel.changed(1)
    await wait(lambda: ch.send.await_count)
    assert "正在准备" in as_text(ch.send.await_args)
    panel.bot.ingest.display.cached.return_value = Details("Song", "Artist", artwork)
    states[1] = replace(states[1], phase="playing")
    panel.changed(1)
    await wait(lambda: ch.msg.edit.await_count)
    assert "Artist" in as_text(ch.msg.edit.await_args)
    assert artwork in as_text(ch.msg.edit.await_args)
    assert ch.send.await_count == 1
    panel.bot.ingest.display.get.assert_awaited_once()
