from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from musicbot.__main__ import single_writer
from musicbot.client import MusicClient
from musicbot.commands import NEEDS_FILE, enqueue, page_of, voice
from musicbot.config import Settings
from musicbot.ingest import Ingest
from musicbot.library import Track

LINK = "https://open.spotify.com/track/" + "a" * 22


@pytest.fixture
async def bot(tmp_path):
    async with MusicClient(Settings(tmp_path, metadata=False)) as client:
        client.ingest = Ingest(client.settings, client.library, Mock())
        yield client


def interaction(guild=11):
    ch = Mock(spec=discord.VoiceChannel)
    ch.guild = NS(id=guild, me=object())
    ch.permissions_for.return_value = discord.Permissions(3165184)
    return NS(
        guild_id=guild,
        channel_id=10,
        user=NS(id=123, voice=NS(channel=ch)),
        type=discord.InteractionType.application_command,
        permissions=discord.Permissions.none(),
        response=NS(is_done=lambda: True, defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


def test_config(tmp_path, monkeypatch):
    file = tmp_path / "bot.env"
    file.write_text("DISCORD_TOKEN=not-a-real-key\nIDLE_SECONDS=1200\nBUFFER_SECONDS=8\n")
    monkeypatch.setenv("MUSIC_ENV_FILE", str(file))
    settings = Settings.load()
    assert "not-a-real-key" not in repr(settings)
    assert (settings.buffer_seconds, settings.idle_seconds) == (8, 1200)
    monkeypatch.setenv("BUFFER_SECONDS", "0")
    with pytest.raises(ValueError, match="BUFFER_SECONDS"):
        Settings.load()


def test_single_process(tmp_path):
    with single_writer(tmp_path):
        with pytest.raises(ValueError), single_writer(tmp_path):
            pass
    with single_writer(tmp_path):
        pass


async def test_command_contract(bot):
    expected = {
        "play",
        "queue",
        "leave",
        "clear",
        "shuffle",
        "help",
        "pause",
        "now",
        "skip",
        "stop",
        "resume",
        "playlist",
        "bind",
        "upload",
        "soundcheck",
        "library",
    }
    assert {c.name for c in bot.tree.get_commands()} == expected
    for c in bot.tree.get_commands():
        exported = c.to_dict(bot.tree)
        assert exported["integration_types"] == [0]
        assert exported["contexts"] == [0]
    assert not bot.intents.message_content and not bot.intents.members
    assert bot.controls.is_persistent()
    assert bot.intents.voice_states
    assert len(bot.tree.get_command("playlist").commands) == 7


async def test_only_guild_commands_deferred(bot):
    i = interaction()
    assert await bot.tree.interaction_check(i)
    i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
    i.type = discord.InteractionType.autocomplete
    assert await bot.tree.interaction_check(i)
    assert i.response.defer.await_count == 1
    i.guild_id = None
    assert not await bot.tree.interaction_check(i)


async def test_attachment_to_mixed_playlist_and_play(bot):
    i = interaction()
    group = bot.tree.get_command("playlist")
    await group.get_command("create").callback(i, "Mix")
    await group.get_command("add").callback(i, "Mix", LINK)
    assert NEEDS_FILE in i.edit_original_response.await_args.kwargs["content"]
    await group.get_command("add").callback(i, "Mix", "https://youtu.be/aaaaaaaaaaa")
    with pytest.raises(ValueError, match="绑定"):
        await group.get_command("play").callback(i, "Mix")
    path = bot.settings.root / "audio" / "11" / "test.opus"
    path.parent.mkdir(parents=True)
    path.touch()
    source = bot.library.register(11, "voice sample", path)
    await bot.tree.get_command("bind").callback(i, f"#{source.id}", LINK)
    bot.players.enqueue = AsyncMock(return_value=1)
    await group.get_command("play").callback(i, "Mix")
    assert "跳过 1" in i.edit_original_response.await_args.kwargs["content"]
    channel, tracks, notify = bot.players.enqueue.await_args.args
    assert channel == i.user.voice.channel
    assert len(tracks) == 1 and tracks[0].path == path
    out = NS(send=AsyncMock())
    bot.get_partial_messageable = Mock(return_value=out)
    await notify("正在播放 sample")
    card = out.send.await_args.kwargs["view"]
    assert card.timeout == 180
    assert [x.custom_id for x in card.children] == [x.custom_id for x in bot.controls.children]
    with pytest.raises(ValueError, match="绑定"):
        await group.get_command("play").callback(i, "Mix", start=2, count=1)
    with pytest.raises(ValueError, match="只有"):
        await group.get_command("play").callback(i, "Mix", start=3)
    await bot.tree.get_command("play").callback(i, LINK)
    assert bot.players.enqueue.await_count == 2
    with pytest.raises(ValueError):
        await group.get_command("play").callback(interaction(22), "Mix")


async def test_no_wrong_channel_join(bot):
    i = interaction()
    i.user.voice = None
    with pytest.raises(ValueError, match="语音频道"):
        voice(i)
    i = interaction()
    i.user.voice.channel.permissions_for.return_value = discord.Permissions.none()
    with pytest.raises(ValueError, match="权限"):
        await enqueue(bot, i, [Track(0, "demo", "本地", None, bot.settings.root / "demo.opus")])
    i.guild_id = 23
    with pytest.raises(ValueError, match="同一个服务器"):
        voice(i)


async def test_application_guard(tmp_path):
    async with MusicClient(Settings(tmp_path, application_id=12345)) as client:
        with pytest.raises(ValueError, match="不匹配"):
            await client.setup_hook()
        assert client.web is None


def test_page_bounds():
    assert len(page_of(["x" * 160] * 25, 2, "mix")) < 1950
    assert "第" not in page_of([], 1, "曲库")
    with pytest.raises(ValueError):
        page_of(["hello"], 2, "mix")
