"""Exercise discord.py's command-only installation and real guild cache offline."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from musicbot.client import MusicClient
from musicbot.commands import voice
from musicbot.config import Settings

GUILD, USER, CHANNEL, BOT = 124501, 124502, 124503, 124504
TOKEN = "fake-interaction-token"
QUERY = "private-song-query"


def user(uid):
    return {"id": str(uid), "username": "private-user", "avatar": None, "discriminator": "0"}


@pytest.fixture
async def bot(tmp_path):
    async with MusicClient(Settings(tmp_path)) as client:
        state = client._connection
        state.user = discord.ClientUser(state=state, data={**user(BOT), "bot": True})
        client._ready.set()
        yield client


def invite(bot, *, kind=discord.ChannelType.voice, connected=True, unavailable=False):
    return bot._connection._add_guild_from_data(
        {
            "id": str(GUILD),
            "unavailable": unavailable,
            "channels": [
                {
                    "id": str(CHANNEL),
                    "type": kind.value,
                    "name": "private-channel",
                    "position": 0,
                    "bitrate": 64000,
                    "user_limit": 0,
                }
            ],
            "voice_states": [{"user_id": str(USER), "channel_id": str(CHANNEL)}] if connected else [],
        }
    )


def interaction(bot):
    return discord.Interaction(
        state=bot._connection,
        data={
            "id": "124505",
            "guild_id": str(GUILD),
            "authorizing_integration_owners": {"0": str(GUILD)},
            "member": {"user": user(USER), "roles": [], "flags": 0, "permissions": "8"},
            "type": discord.InteractionType.application_command.value,
            "token": TOKEN,
            "version": 1,
            "application_id": str(BOT),
            "attachment_size_limit": 1024,
        },
    )


async def test_synthetic_guild_member_does_not_imply_bot_install(bot):
    i = interaction(bot)
    # discord.py supplies a fallback Guild, even with a synthetic bot member.
    assert i.is_guild_integration() and i.guild.me and bot.get_guild(GUILD) is None
    with pytest.raises(ValueError, match="安装|邀请") as exc:
        voice(i)
    assert "机器人" in str(exc.value) or "邀请" in str(exc.value)


async def test_commands_only_install_rejected_before_search_or_queue(bot, caplog):
    i = interaction(bot)
    bot.ingest = SimpleNamespace(play_request=AsyncMock())
    bot.players.enqueue = AsyncMock()
    caplog.set_level(logging.INFO, logger="musicbot.commands")
    with pytest.raises(ValueError, match="安装|邀请"):
        await bot.tree.get_command("play").callback(i, QUERY)
    bot.ingest.play_request.assert_not_awaited()
    bot.players.enqueue.assert_not_awaited()
    messages = [r.getMessage() for r in caplog.records if r.name == "musicbot.commands"]
    assert messages
    for private in (GUILD, USER, CHANNEL, BOT, TOKEN, QUERY, "private-user"):
        assert str(private) not in " ".join(messages)


@pytest.mark.parametrize(
    ("options", "hint"),
    [
        ({"connected": False}, "请先加入"),
        ({"kind": discord.ChannelType.stage_voice}, "舞台"),
        ({"unavailable": True, "connected": False}, "暂时不可用"),
    ],
)
async def test_connected_bot_distinguishes_voice_problems(bot, options, hint):
    invite(bot, **options)
    with pytest.raises(ValueError, match=hint):
        voice(interaction(bot))


async def test_voice_accepts_only_the_callers_guild(bot):
    guild = invite(bot)
    i = interaction(bot)
    channel = voice(i)
    assert channel is guild.get_channel(CHANNEL)
    other = bot._connection._add_guild_from_data({"id": str(GUILD + 10)})
    channel.guild = other
    with pytest.raises(ValueError, match="同一个服务器"):
        voice(i)
