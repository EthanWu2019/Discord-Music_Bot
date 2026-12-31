"""Discord command surface. Resolve every request using the caller's current guild."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING
from urllib.parse import quote

import discord
from discord import app_commands as ac

from .library import Track
from .player import Origin
from .providers.registry import looks_like_link
from .spotify_search import SearchUnavailable

if TYPE_CHECKING:
    from .client import MusicClient

log = logging.getLogger(__name__)
Interaction = discord.Interaction
UPLOAD_CHOICE = "上传本地音频"
ACTIONS = {
    "pause": "暂停播放，长时间暂停会自动退出",
    "resume": "继续播放",
    "skip": "跳过当前歌曲",
    "stop": "停止播放并清空队列，空闲后自动退出",
    "shuffle": "打乱等待中的歌曲",
    "clear": "清空等待队列，保留当前歌曲",
    "leave": "清空队列并立刻退出语音频道",
}
NEEDS_FILE = "该链接还没有可用音频。用 /upload 上传有权播放的文件并填写 link，或用 /bind 绑定库内歌曲。"


def safe(value: str) -> str:
    return discord.utils.escape_markdown(discord.utils.escape_mentions(value))


def describe(track: Track) -> str:
    ref = f"#{track.id} " if track.id else ""
    status = "" if track.playable else " · 待绑定"
    return f"{ref}{safe(track.title)}〔{track.platform}{status}〕"


def page_of(entries: list[str], page: int, heading: str) -> str:
    start = (page - 1) * 10
    return _format_page(entries[start : start + 10], len(entries), page, heading)


def _format_page(entries: list[str], count: int, page: int, heading: str) -> str:
    if not count:
        return f"{heading} 暂无内容。"
    total = (count + 9) // 10
    if page < 1 or page > total:
        raise ValueError(f"页码范围为 1 至 {total}。")
    start = (page - 1) * 10
    lines = [f"**{heading}**　{count} 项　{page}/{total} 页"]
    for position, entry in enumerate(entries, start + 1):
        lines.append(
            f"{position}. {discord.utils.escape_mentions(entry[:115])}{'…' if len(entry) > 115 else ''}"
        )
    return "\n".join(lines)


def voice(i: Interaction) -> discord.VoiceChannel:
    # A commands-only installation still gets a synthetic Guild and even a
    # synthetic bot member from discord.py. Only the gateway has voice states.
    if isinstance(i.user, discord.Member):
        guild = i.client.get_guild(i.guild_id)
        if guild is None and i.client.is_ready():
            log.info("Voice check blocked reason=guild_missing")
            raise ValueError(
                "机器人还没连接到本服务器。如果刚邀请，请稍后重试。"
                "若成员列表里没有机器人，请管理员重新「添加到服务器」，安装时同时授权 bot 和应用命令。"
            )
        if guild is None or guild.unavailable or guild is not i.user.guild:
            log.info("Voice check blocked reason=guild_unavailable")
            raise ValueError("本服务器的语音状态暂时不可用，请等 Discord 完成同步后重试。")
    state = getattr(i.user, "voice", None)
    if state and isinstance(state.channel, discord.StageChannel):
        log.info("Voice check blocked reason=stage_channel")
        raise ValueError("当前是舞台频道，请切换到本服务器的普通语音频道。")
    if not state or not isinstance(state.channel, discord.VoiceChannel):
        log.info("Voice check blocked reason=no_voice_channel")
        raise ValueError("请先加入本服务器的普通语音频道。")
    channel = state.channel
    if channel.guild.id != i.guild_id:
        log.info("Voice check blocked reason=guild_mismatch")
        raise ValueError("语音频道与指令不属于同一个服务器。")
    return channel


async def reply(i: Interaction, message: str) -> None:
    if i.response.is_done():
        await i.edit_original_response(
            content=message[:1950], allowed_mentions=discord.AllowedMentions.none()
        )
    else:
        await i.response.send_message(
            message[:1950], ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )


async def handle_error(i: Interaction, error: Exception) -> None:
    exc = getattr(error, "original", error)
    if isinstance(exc, ValueError):
        message = str(exc)
    elif isinstance(exc, ac.CommandOnCooldown):
        message = f"操作太快了，请在 {exc.retry_after:.0f} 秒后重试。"
    else:
        log.error("Command error guild=%s kind=%s", i.guild_id, type(exc).__name__)
        message = "这次操作未完成，请稍后重试。若多次失败，请联系管理员检查日志。"
    try:
        await reply(i, message)
    except discord.HTTPException:
        log.warning("Could not send an interaction response")


class MusicTree(ac.CommandTree):
    async def interaction_check(self, i: Interaction) -> bool:
        if not i.guild_id:
            if i.type == discord.InteractionType.application_command:
                await reply(i, "请在服务器内使用。")
            return False
        if i.type == discord.InteractionType.application_command:
            await i.response.defer(thinking=True, ephemeral=True)
        return True

    async def on_error(self, interaction: Interaction, error: ac.AppCommandError) -> None:
        await handle_error(interaction, error)


async def do_control(bot: MusicClient, i: Interaction, action: str) -> None:
    result = await bot.players.control(voice(i), action)
    await reply(i, result)


class MusicButton(discord.ui.Button):
    def __init__(self, bot: MusicClient, action: str, label: str, style: discord.ButtonStyle):
        super().__init__(style=style, label=label, custom_id="music:v1:" + action)
        self.bot = bot
        self.action = action

    async def callback(self, interaction: Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.action == "queue":
            tracks = self.bot.players.snapshot(interaction.guild_id)
            await reply(interaction, page_of([describe(t) for t in tracks], 1, "当前队列"))
        else:
            await reply(interaction, "这是旧版播放卡片，请用 /now 打开当前歌曲。")


class Controls(discord.ui.View):
    def __init__(self, bot: MusicClient, *, timeout: float | None = None):
        super().__init__(timeout=timeout)
        for action, label, style in [
            ("pause", "暂停", discord.ButtonStyle.secondary),
            ("resume", "继续", discord.ButtonStyle.success),
            ("skip", "下一首", discord.ButtonStyle.primary),
            ("queue", "队列", discord.ButtonStyle.secondary),
            ("stop", "停止", discord.ButtonStyle.danger),
        ]:
            self.add_item(MusicButton(bot, action, label, style))

    async def on_error(self, i: Interaction, error: Exception, item: discord.ui.Item) -> None:
        await handle_error(i, error)


async def enqueue(bot: MusicClient, i: Interaction, tracks: list[Track]) -> str:
    playable = [track for track in tracks if track.playable]
    if not playable:
        raise ValueError(NEEDS_FILE if tracks else "这个歌单还是空的。")
    channel = voice(i)
    perms = channel.permissions_for(channel.guild.me)
    if not (perms.view_channel and perms.connect and perms.speak):
        log.info(
            "Voice check blocked reason=permissions view=%d connect=%d speak=%d",
            perms.view_channel,
            perms.connect,
            perms.speak,
        )
        raise ValueError("机器人需要在当前语音频道拥有查看、连接和说话权限。")
    # Do not retain the interaction or its expiring webhook token for a long queue.
    target = i.channel_id
    guild = i.guild_id

    async def notify(message: str) -> None:
        text = bot.get_partial_messageable(target, guild_id=guild)
        if message.startswith("正在播放"):
            track = bot.players.current(guild)
            card = discord.Embed(description=message, color=0x5378D8)
            if track:
                card.set_footer(
                    text=f"{track.platform}　·　队列共 {len(bot.players.snapshot(guild))} 首"
                )
                if track.url:
                    card.add_field(name="来源", value=f"[打开原链接]({track.url})")
            # The global persistent view handles older cards. Expire each message mapping.
            controls = Controls(bot, timeout=180)
            try:
                await text.send(embed=card, view=controls)
            except discord.Forbidden:
                await text.send(message, view=controls)
        else:
            await text.send(message)

    origin = Origin(target, getattr(i.user, "display_name", None) or "频道成员")
    size = await bot.players.enqueue(channel, playable, notify, origin=origin)
    skipped = len(tracks) - len(playable)
    result = f"已加入 {len(playable)} 首，当前队列共 {size} 首。"
    if skipped:
        result += f"已跳过 {skipped} 首待绑定的歌曲。"
    return result


def install(bot: MusicClient) -> None:
    tree = bot.tree
    lib = bot.library
    lists = ac.Group(name="playlist", description="本服务器的共享混合歌单")
    tree.add_command(lists)

    async def track_page(i: Interaction, tracks: list[Track], page: int, heading: str):
        start = (page - 1) * 10
        visible = tracks[start : start + 10] if page >= 1 else []
        resolved = await bot.ingest.playable(i.guild_id, visible)
        await reply(i, _format_page([describe(t) for t in resolved], len(tracks), page, heading))

    async def track_choices(i: Interaction, current: str):
        if looks_like_link(current):
            return []
        return [
            ac.Choice(name=f"#{t.id} {t.title}〔{t.platform}〕"[:95], value=f"#{t.id}")
            for t in lib.search(i.guild_id, current, 20)
        ]

    async def list_choices(i: Interaction, current: str):
        return [
            ac.Choice(name=f"{name}  ({count})", value=name)
            for name, count in lib.playlists(i.guild_id)
            if current.casefold() in name.casefold()
        ][:25]

    async def play_choices(i: Interaction, current: str):
        # Autocomplete is local. Only a submitted song name leaves the bot.
        local = await track_choices(i, current)
        if not current.strip() or current.strip() in UPLOAD_CHOICE:
            local.insert(0, ac.Choice(name=UPLOAD_CHOICE, value=UPLOAD_CHOICE))
        return local

    @tree.command(name="play", description="粘贴单曲链接、输入歌名搜 Spotify，或选上传本地音频")
    @ac.rename(query="歌名或链接")
    @ac.describe(
        query="直接粘贴链接、输入歌名或 #编号。上传时可填歌名或选择「上传本地音频」",
        audio="上传本地音频",
    )
    @ac.autocomplete(query=play_choices)
    @ac.checks.cooldown(5, 10, key=lambda i: (i.guild_id, i.user.id))
    async def play(
        i: Interaction,
        query: str,
        audio: discord.Attachment | None = None,
    ):
        voice(i)
        started = time.monotonic()
        query = query.strip()
        if audio is not None:
            link = query if looks_like_link(query) else None
            title = None if link or query == UPLOAD_CHOICE else query
            track = await bot.ingest.upload(i.guild_id, audio, title, link)
        elif query == UPLOAD_CHOICE:
            raise ValueError("请在 audio 选项中附上本地音频文件。")
        else:
            try:
                track = await bot.ingest.play_request(i.guild_id, query)
            except SearchUnavailable as exc:
                view = discord.ui.View(timeout=180)
                view.add_item(
                    discord.ui.Button(
                        label="在 Spotify 搜索",
                        url="https://open.spotify.com/search/" + quote(query, safe=""),
                    )
                )
                return await i.edit_original_response(
                    content=str(exc), view=view, allowed_mentions=discord.AllowedMentions.none()
                )
        log.info("Play request lookup_ms=%d", round((time.monotonic() - started) * 1000))
        if not track.playable:
            return await reply(i, f"{describe(track)}\n{NEEDS_FILE}")
        await reply(i, f"{describe(track)}\n" + await enqueue(bot, i, [track]))

    @tree.command(name="upload", description="将有权使用的音频存入本服务器曲库，可同时绑定平台链接")
    @ac.describe(
        audio="上传音频文件",
        link="B站、Spotify、YouTube 或 SoundCloud 的单曲链接",
        title="不填时使用文件名",
    )
    @ac.checks.cooldown(3, 15, key=lambda i: (i.guild_id, i.user.id))
    async def upload(
        i: Interaction, audio: discord.Attachment, link: str | None = None, title: str | None = None
    ):
        track = await bot.ingest.upload(i.guild_id, audio, title, link)
        await reply(i, f"已入库 {describe(track)}。用 /play #{track.id} 点歌。")

    @tree.command(name="bind", description="把已有音频绑定到另一个平台的单曲链接，无需重复上传")
    @ac.autocomplete(query=track_choices)
    @ac.describe(query="已入库的歌名或 #编号", link="用于点歌和歌单的单曲链接")
    async def bind(i: Interaction, query: str, link: str):
        track = lib.resolve(i.guild_id, query)
        if not track.path:
            raise ValueError("请先选择一首已有音频的歌曲。")
        new = lib.register(i.guild_id, track.title, track.path, link)
        await reply(i, f"已绑定 {describe(new)}。此链接在已有歌单中也可以播放了。")

    @tree.command(name="library", description="查看最近入库的歌曲或搜索本服务器曲库")
    @ac.describe(keyword="歌名关键词", page="从 1 开始，每页 10 首")
    async def library(i: Interaction, keyword: str = "", page: int = 1):
        entries = lib.search(i.guild_id, keyword, 500)
        await track_page(i, entries, page, "曲库（最多 500 条）")

    @lists.command(name="create", description="创建本服务器共享歌单，所有成员都能加歌")
    async def create(i: Interaction, name: str):
        lib.create(i.guild_id, name, i.user.id)
        await reply(i, f"已创建「{safe(name)}」。使用 /playlist add 加歌。")

    @lists.command(
        name="add", description="将曲库歌曲或四平台单曲链接加到歌单，未绑定的链接可稍后补音频"
    )
    @ac.autocomplete(name=list_choices, query=track_choices)
    @ac.describe(name="歌单名", query="歌名、#编号或单曲链接")
    @ac.checks.cooldown(10, 15, key=lambda i: (i.guild_id, i.user.id))
    async def add(i: Interaction, name: str, query: str):
        track = await bot.ingest.reference(i.guild_id, query)
        n = lib.add(i.guild_id, name, track.id)
        result = f"已加入「{safe(name)}」第 {n} 首。{describe(track)}"
        await reply(i, result + ("" if track.playable else "\n" + NEEDS_FILE))

    @lists.command(name="show", description="按顺序查看歌单及音频绑定状态")
    @ac.autocomplete(name=list_choices)
    async def show(i: Interaction, name: str, page: int = 1):
        await track_page(i, lib.tracks(i.guild_id, name), page, safe(name)[:100])

    @lists.command(name="list", description="浏览本服务器的共享歌单")
    async def all_lists(i: Interaction, page: int = 1):
        entries = [f"{safe(name)}  ({count} 首)" for name, count in lib.playlists(i.guild_id)]
        await reply(i, page_of(entries, page, "共享歌单"))

    @lists.command(name="play", description="把整张歌单加入队列，跳过还没有绑定音频的条目")
    @ac.autocomplete(name=list_choices)
    @ac.describe(start="从第几首开始，默认第 1 首", count="本次选取的条目数，最多 200 首")
    async def play_list(
        i: Interaction,
        name: str,
        start: ac.Range[int, 1, 1000000] = 1,
        count: ac.Range[int, 1, 200] = 200,
    ):
        tracks = lib.tracks(i.guild_id, name)
        if start > len(tracks) and tracks:
            raise ValueError(f"此歌单只有 {len(tracks)} 首。")
        batch = tracks[start - 1 : start - 1 + count]
        batch = await bot.ingest.playable(i.guild_id, batch)
        message = await enqueue(bot, i, batch)
        if start - 1 + count < len(tracks):
            message += f" 可用 start:{start + count} 继续添加后面的歌曲。"
        await reply(i, message)

    @lists.command(name="remove", description="按序号移除一首歌，仅限歌单创建者或管理者")
    @ac.autocomplete(name=list_choices)
    @ac.describe(position="用 /playlist show 查到的序号，从 1 开始")
    async def remove(i: Interaction, name: str, position: int):
        lib.remove(i.guild_id, name, position, i.user.id, i.permissions.manage_guild)
        await reply(i, f"已从「{safe(name)}」移除第 {position} 首，曲库文件保留。")

    @lists.command(name="delete", description="删除歌单并保留音频文件，仅限歌单创建者或管理者")
    @ac.autocomplete(name=list_choices)
    @ac.describe(confirm="确认删除时再填写一次完整歌单名")
    async def delete(i: Interaction, name: str, confirm: str):
        if name != confirm:
            raise ValueError("确认名称与歌单名不一致，未删除。")
        lib.delete(i.guild_id, name, i.user.id, i.permissions.manage_guild)
        await reply(i, f"已删除歌单「{safe(name)}」，保留曲库文件。")

    @tree.command(name="queue", description="查看播放顺序，第一首为当前歌曲")
    async def queue(i: Interaction, page: int = 1):
        await reply(
            i, page_of([describe(t) for t in bot.players.snapshot(i.guild_id)], page, "当前队列")
        )

    @tree.command(name="now", description="打开当前歌曲的播放卡片，查看进度或控制播放")
    async def now(i: Interaction):
        state = bot.players.playback(i.guild_id)
        if state:
            await i.edit_original_response(
                view=bot.panels.view(i.guild_id, state), allowed_mentions=discord.AllowedMentions.none()
            )
            return
        t = bot.players.current(i.guild_id)
        if not t:
            return await reply(i, "暂无正在播放的歌曲。")
        await reply(i, describe(t) + (f"\n<{t.url}>" if t.url else ""))

    def add_action(action: str, description: str):
        @tree.command(name=action, description=description)
        async def control(i: Interaction):
            await do_control(bot, i, action)

    for action, description in ACTIONS.items():
        add_action(action, description)

    @tree.command(name="soundcheck", description="到当前语音频道播放四声提示音，测试连接与音量")
    @ac.checks.cooldown(1, 15, key=lambda i: i.guild_id)
    async def check(i: Interaction):
        voice(i)
        if bot.players.snapshot(i.guild_id):
            raise ValueError("队列中已有歌曲，请在空闲时试音。")
        await enqueue(bot, i, [await bot.ingest.soundcheck(i.guild_id)])
        await reply(i, "正在准备试音。语音连接就绪后，7 秒内会响四声。")

    @tree.command(name="help", description="查看点歌、上传、控制和混合歌单的使用方法")
    async def help_command(i: Interaction):
        await reply(
            i,
            "**一起听歌**\n加入普通语音频道，用 /soundcheck 试音。\n"
            "选中 /play 后直接粘贴链接或输入歌名。默认搜 Spotify，#编号 直接从本服曲库点歌。\n"
            "上传时第一格填歌名或选「上传本地音频」，再在 audio 附上文件。用 /library 查编号。\n"
            "B站、Spotify、YouTube、SoundCloud 的链接可混合收藏。匹配到曲库音频即可点歌，待绑定的歌曲可用 /upload 或 /bind 补齐。\n"
            "用 /playlist create 建歌单，/playlist add 加歌，/playlist play 播放，/playlist show 查看。\n"
            "用 /now 打开卡片，切换单曲或队列循环。移除只影响本次队列，保留曲库和歌单。\n"
            "用 /queue 查看队列，/pause 暂停，/resume 继续，/skip 切歌，/shuffle 打乱，/stop 停播，/leave 退出。\n"
            f"各服务器独立。停播或暂停满 {bot.settings.idle_seconds} 秒后自动退出。",
        )
