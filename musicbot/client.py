"""Gateway client with no web listener or message-content permission."""

import logging
from pathlib import Path

import aiohttp
import discord
from discord import app_commands as ac

from .commands import Controls, MusicTree, install
from .config import Settings
from .ingest import Ingest
from .library import Library
from .panels import Panels
from .player import PlayerManager
from .providers import LibraryFile, PlatformAudio

log = logging.getLogger(__name__)


class MusicClient(discord.Client):
    def __init__(self, settings: Settings):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        super().__init__(
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.listening, name="/help · 一起听歌"),
            max_messages=None,
        )
        self.settings = settings
        self.library = Library(settings.root)
        self.panels = Panels(self)
        self.players = PlayerManager(
            idle_seconds=settings.idle_seconds,
            buffer_seconds=settings.buffer_seconds,
            prepare_asset=self._prepare_asset,
            prepare_stream=self._prepare_stream,
            on_change=self.panels.changed,
        )
        self.tree = MusicTree(
            self,
            allowed_contexts=ac.AppCommandContext(guild=True, dm_channel=False, private_channel=False),
            allowed_installs=ac.AppInstallationType(guild=True, user=False),
        )
        self.controls = Controls(self)
        self.web: aiohttp.ClientSession | None = None
        self.ingest: Ingest
        self._shutting_down = False
        install(self)

    async def _prepare_asset(self, guild: int, asset: LibraryFile) -> Path:
        return await self.ingest.prepare_asset(guild, asset)

    async def _prepare_stream(self, guild: int, stream: PlatformAudio, *, cancelled=None) -> Path:
        return await self.ingest.prepare_stream(guild, stream, cancelled=cancelled)

    async def setup_hook(self) -> None:
        if self.settings.application_id and self.application_id != self.settings.application_id:
            raise ValueError("机器人应用 ID 不匹配，已取消注册。")
        if self.application and self.application.interactions_endpoint_url:
            raise ValueError("请在 Discord 应用后台清空 Interactions Endpoint URL 以使用网关指令。")
        self.web = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=100, sock_connect=12, sock_read=25),
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
            auto_decompress=False,
            headers={"Accept-Encoding": "identity"},
        )
        self.ingest = Ingest(self.settings, self.library, self.web)
        await self.panels.setup()
        self.add_view(self.controls)
        commands = await self.tree.sync()
        log.info("Synced %d global commands", len(commands))

    async def on_ready(self):
        log.info("Gateway ready, connected guilds=%d", len(self.guilds))

    async def on_guild_join(self, guild):
        log.info("Guild joined, total=%d", len(self.guilds))

    async def on_guild_available(self, guild):
        log.info("Guild available, total=%d", len(self.guilds))

    async def on_guild_unavailable(self, guild):
        log.info("Guild temporarily unavailable, total=%d", len(self.guilds))

    async def on_guild_remove(self, guild):
        log.info("Guild removed, total=%d", len(self.guilds))
        await self.players.disconnected(guild.id)

    async def on_voice_state_update(self, member, before, after):
        if self.user and self.user.id == member.id and before.channel and not after.channel:
            await self.players.disconnected(member.guild.id, channel_id=before.channel.id)

    async def close(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        try:
            await self.players.close()
        finally:
            await self.panels.close()
            if self.web is not None:
                await self.web.close()
            self.library.close()
            await super().close()
