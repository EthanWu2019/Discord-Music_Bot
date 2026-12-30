"""Exercise the public slash command with a simulated guild and no network access."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from musicbot import voice
from musicbot.client import MusicClient
from musicbot.commands import UPLOAD_CHOICE
from musicbot.config import Settings
from musicbot.ingest import Ingest
from musicbot.library import Track
from musicbot.spotify_search import SearchUnavailable, Song

GUILD = 17
URL = "https://open.spotify.com/track/" + "a" * 22
BV = "https://www.bilibili.com/video/BV1ZFStzSEUs"


@pytest.fixture
async def setup(tmp_path):
    settings = Settings(tmp_path, fetch_platform=True)
    async with MusicClient(settings) as bot:
        http = Mock(spec=[])
        bot.ingest = Ingest(settings, bot.library, http)
        bot.ingest.spotify.first = AsyncMock(return_value=Song(URL, "Test — Artist"))
        bot.players.enqueue = AsyncMock(return_value=1)
        ch = Mock(spec=discord.VoiceChannel)
        ch.guild = NS(id=GUILD, me=object())
        ch.permissions_for.return_value = discord.Permissions(3165184)
        i = NS(
            guild_id=GUILD,
            channel_id=2,
            user=NS(id=1, voice=NS(channel=ch)),
            response=NS(is_done=lambda: True),
            edit_original_response=AsyncMock(),
        )
        yield bot, i, bot.tree.get_command("play")


async def test_slash_command_order_and_local_autocomplete(setup):
    bot, i, cmd = setup
    text, audio = cmd.to_dict(bot.tree)["options"]
    assert (text["name"], text["required"], text["type"]) == ("歌名或链接", True, 3)
    assert (audio["name"], audio["required"], audio["description"]) == ("audio", False, "上传本地音频")
    assert audio["type"] == 11
    assert cmd.get_parameter("title") is None
    assert bot.tree.get_command("upload").get_parameter("title")
    choices = await cmd._params["query"].autocomplete(i, "")
    assert choices[0].value == UPLOAD_CHOICE
    assert not await cmd._params["query"].autocomplete(i, BV)
    bot.ingest.spotify.first.assert_not_awaited()


@pytest.mark.parametrize(
    ("text", "name", "link"),
    [(UPLOAD_CHOICE, None, None), ("我的录音", "我的录音", None), (BV, None, BV)],
)
async def test_play_upload_does_not_search(setup, text, name, link):
    bot, i, cmd = setup
    audio = Mock(spec=discord.Attachment)
    track = Track(20, "本地音频", "本地", None, bot.settings.root / "test.opus")
    bot.ingest.upload = AsyncMock(return_value=track)
    await cmd.callback(i, text, audio)
    bot.ingest.upload.assert_awaited_once_with(GUILD, audio, name, link)
    bot.ingest.spotify.first.assert_not_awaited()
    assert bot.players.enqueue.await_args.args[1] == [track]


async def test_title_paste_and_id_never_search_spotify(setup):
    bot, i, cmd = setup
    await cmd.callback(i, f"【What do you think？】 {BV}/?share_source=copy_web&vd_source=fake")
    (track,) = bot.players.enqueue.await_args.args[1]
    assert track.title == "What do you think？" and track.url == BV and track.playable
    assert track.title != bot.library.track(GUILD, track.id).title
    await cmd.callback(i, f"#{track.id}")
    assert bot.players.enqueue.await_args.args[1][0].id == track.id
    bot.ingest.spotify.first.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "  ",
        UPLOAD_CHOICE,
        "https://invalid.example/test",
        "【标题】 https://invalid.example/",
        "www.youtube.com/watch?v=bad",
    ],
)
async def test_invalid_queries_never_use_search_or_voice(setup, text):
    bot, i, cmd = setup
    with pytest.raises(ValueError):
        await cmd.callback(i, text)
    bot.ingest.spotify.first.assert_not_awaited()
    bot.players.enqueue.assert_not_awaited()


async def test_submitted_name_searches_first_and_uses_existing_local_binding(setup):
    bot, i, cmd = setup
    await cmd.callback(i, "  Test Artist  ")
    bot.ingest.spotify.first.assert_awaited_once_with("Test Artist")
    (track,) = bot.players.enqueue.await_args.args[1]
    assert track.stream and track.url == URL and track.title == "Test — Artist"
    folder = bot.settings.root / "audio" / str(GUILD)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "local.opus"
    path.touch()
    bound = bot.library.register(GUILD, "自定标题", path, URL)
    await cmd.callback(i, "Test Artist")
    assert bot.players.enqueue.await_args.args[1] == [bound]
    assert bound.id == track.id


async def test_search_unavailable_offers_private_fallback_and_preserves_library(setup):
    bot, i, cmd = setup
    bot.ingest.spotify.first.side_effect = SearchUnavailable("暂时不可用")
    await cmd.callback(i, "A & B")
    bot.players.enqueue.assert_not_awaited()
    message = i.edit_original_response.await_args.kwargs
    assert message["view"].children[0].url == "https://open.spotify.com/search/A%20%26%20B"
    item = bot.library.resolve(GUILD, URL)
    bot.library.set_reference_title(GUILD, item.id, "Previously saved")
    await cmd.callback(i, "Previously saved")
    assert bot.players.enqueue.await_args.args[1][0].id == item.id


@pytest.mark.parametrize("changed", [False, True])
async def test_join_grace_overlaps_preparation_only_on_stable_voice(monkeypatch, changed):
    class LocalVoice:
        channel = None
        _connection = NS(dave_protocol_version=0, dave_session=None)

        def is_connected(self):
            return True

    monkeypatch.setattr(voice, "MusicVoiceClient", LocalVoice)
    fake = LocalVoice()
    state, session, ts = voice.ready_mark(fake)
    if changed:
        fake._connection = NS(dave_protocol_version=0, dave_session=None)
    delay = AsyncMock()
    monkeypatch.setattr(voice, "asyncio", NS(sleep=delay, get_running_loop=asyncio.get_running_loop))
    await voice.wait_ready(fake, lambda: True, True, (state, session, ts - 1))
    if changed:
        delay.assert_awaited_once_with(0.4)
    else:
        delay.assert_not_awaited()
