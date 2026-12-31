"""One coalescing message writer per guild. Audio never waits on a Discord edit."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import discord

from .commands import describe, page_of, voice
from .metadata import Details
from .panel import PanelButton, render
from .player import Playback

if TYPE_CHECKING:
    from .client import MusicClient

log = logging.getLogger(__name__)
TICK = 6.0
MIN_EDIT = 1.2
NO_PINGS = discord.AllowedMentions.none()
STALE = "播放已结束或歌曲已切换，请用 /now 查看最新状态。"


@dataclass(slots=True)
class _Writer:
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    reason: str = "finished"
    message: discord.Message | None = None
    last: Playback | None = None
    info: Details = field(default_factory=Details)
    suppressed: str | None = None
    plain: bool = False


class Panels:
    def __init__(self, bot: MusicClient):
        self.bot = bot
        self.icons: dict[str, int] = {}
        self._writers: dict[int, _Writer] = {}
        self._tasks: set[asyncio.Task] = set()
        self._closing = False

    async def setup(self) -> None:
        self.bot.add_dynamic_items(PanelButton)
        try:
            async with asyncio.timeout(4):
                icons = await self.bot.fetch_application_emojis()
            self.icons = {e.name[3:]: e.id for e in icons if e.name.startswith("np_")}
        except Exception as exc:
            log.info("Using standard player icons (%s)", type(exc).__name__)
        log.info("Player panel ready, application icons=%d", len(self.icons))

    def changed(self, guild: int, reason: str = "update") -> None:
        writer = self._writers.get(guild)
        if writer is None:
            if self._closing or self.bot.players.playback(guild) is None:
                return
            writer = self._writers[guild] = _Writer()
            task = asyncio.create_task(self._run(guild, writer))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        writer.reason = reason
        writer.wake.set()

    async def _finish(self, writer: _Writer, reason: str) -> None:
        message, last = writer.message, writer.last
        writer.message = writer.last = None
        if message is None or not last:
            return
        phase = "finished" if reason in {"update", "refresh"} else reason
        final = replace(last, phase=phase, waiting=0)
        try:
            async with asyncio.timeout(4):
                await message.edit(
                    view=render(final, writer.info, {} if writer.plain else self.icons),
                    allowed_mentions=NO_PINGS,
                )
        except Exception as exc:
            log.info("Player panel closed without edit (%s)", type(exc).__name__)

    async def _publish(self, guild: int, writer: _Writer, state: Playback, info: Details) -> None:
        if writer.suppressed == state.token:
            return
        if writer.plain:
            info = replace(info, cover=None)
        view = render(state, info, {} if writer.plain else self.icons)
        target = self.bot.get_partial_messageable(state.origin.channel_id, guild_id=guild)
        try:
            async with asyncio.timeout(8):
                if writer.message is None:
                    writer.message = await target.send(view=view, allowed_mentions=NO_PINGS)
                else:
                    await writer.message.edit(view=view, allowed_mentions=NO_PINGS)
            writer.last, writer.info = state, info
        except (discord.NotFound, discord.Forbidden) as exc:
            # Do not resurrect a deleted card or retry a forbidden channel every tick.
            writer.message = writer.last = None
            writer.suppressed = state.token
            log.info("Player panel absent (%s)", type(exc).__name__)
        except (discord.HTTPException, TimeoutError, OSError) as exc:
            if getattr(exc, "status", 0) == 400 and not writer.plain and (self.icons or info.cover):
                # A rejected asset should not take controls away. A definite
                # validation rejection, unlike a timeout, cannot duplicate a post.
                writer.plain = True
                if self.bot.players.playback(guild) == state:
                    await self._publish(guild, writer, state, info)
                else:
                    writer.wake.set()
                return
            # The server may have accepted a timed-out POST. Never duplicate the card.
            if writer.message is None or getattr(exc, "status", 0) == 400:
                writer.suppressed = state.token
            log.warning("Player panel write failed (%s)", type(exc).__name__)

    async def _run(self, guild: int, writer: _Writer) -> None:
        loop = asyncio.get_running_loop()
        lookup: asyncio.Task[Details] | None = None
        token = ""
        next_edit = 0.0
        try:
            while True:
                writer.wake.clear()
                state = self.bot.players.playback(guild)
                if not state or self._closing:
                    await self._finish(writer, writer.reason)
                    if not self._closing and self.bot.players.playback(guild):
                        continue
                    return
                if writer.last and writer.last.origin.channel_id != state.origin.channel_id:
                    # Never reveal the next channel's request in the previous one.
                    await self._finish(writer, "moved")
                    continue
                if state.token != token:
                    token = state.token
                    if lookup:
                        lookup.cancel()
                    lookup = asyncio.create_task(self.bot.ingest.display.get(guild, state.track.url))
                    lookup.add_done_callback(lambda _: writer.wake.set())
                    # Short local reads can skip the preparing frame entirely.
                    await asyncio.wait([lookup], timeout=0.45)
                    if state.phase == "preparing" and writer.last is None:
                        await asyncio.sleep(0.25)
                    continue
                if loop.time() < next_edit:
                    await asyncio.sleep(next_edit - loop.time())
                    continue
                info = Details()
                if lookup is not None and lookup.done() and not lookup.cancelled():
                    info = lookup.result()
                if state.track.url:
                    # Preparation may have supplied artwork after the initial lookup.
                    info = self.bot.ingest.display.cached(guild, state.track.url) or info
                if writer.plain:
                    info = replace(info, cover=None)
                if writer.last != state or writer.info != info or writer.reason == "refresh":
                    writer.reason = "update"
                    await self._publish(guild, writer, state, info)
                    next_edit = loop.time() + MIN_EDIT
                if state.phase == "playing" and writer.suppressed != state.token:
                    try:
                        await asyncio.wait_for(writer.wake.wait(), TICK)
                    except TimeoutError:
                        pass
                else:
                    await writer.wake.wait()
        except Exception as exc:
            log.warning("Player panel update failed (%s)", type(exc).__name__)
        finally:
            self._writers.pop(guild, None)
            if lookup:
                lookup.cancel()
                await asyncio.gather(lookup, return_exceptions=True)

    def view(self, guild: int, state: Playback):
        writer = self._writers.get(guild)
        info = Details()
        if writer and writer.last and writer.last.token == state.token:
            info = writer.info
        return render(state, info, {} if writer and writer.plain else self.icons)

    async def click(self, i: discord.Interaction, token: str, action: str) -> None:
        if not i.guild_id or not i.message or i.message.author.id != self.bot.user.id:
            raise ValueError("请使用机器人在本服务器发出的卡片。")
        if token.startswith("demo-"):
            from .preview import click_preview

            await click_preview(i, token, action, self.icons)
            return

        guild = i.guild_id
        state = self.bot.players.playback(guild)
        if state is None or state.token != token:
            raise ValueError(STALE)
        private = i.message.flags.ephemeral
        writer = self._writers.get(guild)
        if not private and (not writer or not writer.message or i.message.id != writer.message.id):
            raise ValueError(STALE)
        if action == "queue":
            lines = [describe(t) for t in self.bot.players.snapshot(guild)]
            await i.response.send_message(
                page_of(lines, 1, "当前队列"),
                ephemeral=True,
                allowed_mentions=NO_PINGS,
                view=QueuePages(lines) if len(lines) > 10 else discord.utils.MISSING,
            )
            return

        await i.response.defer()
        if action == "refresh":
            current = self.bot.players.playback(guild)
            if not current or current.token != token:
                raise ValueError(STALE)
            self.changed(guild, "refresh")
        else:
            await self.bot.players.control(voice(i), action, expected=token)
        if private:
            latest = self.bot.players.playback(guild)
            ended = action if action in {"skip", "remove"} else "finished"
            await i.edit_original_response(
                view=self.view(guild, latest or replace(state, phase=ended)),
                allowed_mentions=NO_PINGS,
            )

    async def close(self) -> None:
        self._closing = True
        for writer in self._writers.values():
            writer.reason = "leave"
            writer.wake.set()
        tasks = list(self._tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class QueuePages(discord.ui.View):
    """A private snapshot: pagination cannot reorder or mutate the live queue."""

    def __init__(self, lines: list[str]):
        super().__init__(timeout=180)
        self.lines = lines
        self.page = 1
        self.previous.disabled = True

    async def show(self, i: discord.Interaction, delta: int):
        last = (len(self.lines) + 9) // 10
        self.page = min(last, max(1, self.page + delta))
        self.previous.disabled = self.page <= 1
        self.next_page.disabled = self.page >= last
        await i.response.edit_message(
            content=page_of(self.lines, self.page, "当前队列"), view=self, allowed_mentions=NO_PINGS
        )

    @discord.ui.button(label="上一页")
    async def previous(self, i: discord.Interaction, button: discord.ui.Button):
        await self.show(i, -1)

    @discord.ui.button(label="下一页")
    async def next_page(self, i: discord.Interaction, button: discord.ui.Button):
        await self.show(i, 1)
