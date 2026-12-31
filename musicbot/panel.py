"""Native Discord Components V2 playback card, independent of the voice transport."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping

import discord
from discord import ui

from .metadata import Details
from .player import LOOP_LABELS, Playback
from .providers import parse_reference

log = logging.getLogger(__name__)
Icons = Mapping[str, int]
MINT = 0x82F1E4
PHASE = {
    "playing": "正在播放",
    "paused": "已暂停",
    "preparing": "正在准备",
    "finished": "播放完毕",
    "skip": "已跳过",
    "stop": "已停止",
    "remove": "已移除",
    "leave": "已离开频道",
    "failed": "播放失败",
    "moved": "播放已转移",
}
ACTIVE = {"playing", "paused", "preparing"}


def label(value: str, limit: int = 100) -> str:
    """Untrusted names are single-line labels, never Markdown, pings or links."""
    text = " ".join(re.sub(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", value).split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    text = text.translate(str.maketrans({"<": "‹", ">": "›", "[": "［", "]": "］", "@": "＠"}))
    return discord.utils.escape_markdown(text.replace("://", "∶//"), ignore_links=False)


def stamp(seconds: int) -> str:
    minutes, sec = divmod(max(0, seconds), 60)
    hour, minute = divmod(minutes, 60)
    return (f"{hour}:" if hour else "") + f"{minute:02d}:{sec:02d}"


def _icon(icons: Icons, key: str, fallback: str) -> str:
    return f"<:np_{key}:{icons[key]}>" if key in icons else fallback


def progress(state: Playback, icons: Icons) -> str:
    duration = state.duration_ms
    second = state.elapsed_ms // 1000
    total = max(1, (duration + 500) // 1000) if duration else 0
    ratio = min(1.0, max(0, state.elapsed_ms) / duration) if duration else 0
    if state.phase == "finished" and duration:
        second, ratio = total, 1.0
    width = 10 if total >= 3600 else 12
    if {"head0", "head1", "head2", "fill", "rail", "start", "end"} <= icons.keys():
        pivot, step = divmod(round(ratio * (width * 3 - 1)), 3)
        bar = []
        for i in range(width):
            if i == pivot:
                key = f"head{step}"
            elif i < pivot:
                key = "fill" if i else "start"
            else:
                key = "rail" if i < width - 1 else "end"
            bar.append(_icon(icons, key, ""))
        line = "".join(bar)
    else:
        index = round(ratio * 16)
        line = "━" * index + "●" + "─" * (16 - index)
    return f"{stamp(min(second, total) if total else second)}  {line}  {stamp(total) if total else '--:--'}"


class PanelButton(
    ui.DynamicItem[ui.Button],
    template=r"^music:2:(?P<token>[a-f0-9]{16}|demo-[0-9a-f]{8}):"
    r"(?P<action>loop|previous|pause|resume|skip|queue|refresh|remove)$",
):
    """Use the playback instance, not the database track, as the button target."""

    def __init__(self, item: ui.Button, token: str, action: str):
        super().__init__(item)
        self.token = token
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item, match["token"], match["action"])

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.client.panels.click(interaction, self.token, self.action)
        except Exception as exc:
            # DynamicItem exceptions do not reach View.on_error. Don't log raw HTTP bodies.
            if isinstance(exc, ValueError):
                message = str(exc)
            else:
                log.warning("Player button failed (%s)", type(exc).__name__)
                message = "这次操作未完成，请用 /now 查看当前播放。"
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(message, ephemeral=True)
                else:
                    await interaction.response.send_message(message, ephemeral=True)
            except discord.HTTPException:
                log.info("Player button response unavailable")


def _controls(state: Playback, icons: Icons) -> tuple[ui.ActionRow, ui.ActionRow]:
    def button(action: str, text: str, icon: str, fallback: str, *, disabled=False):
        return PanelButton(
            ui.Button(
                label=text,
                emoji=_icon(icons, icon, fallback),
                style=discord.ButtonStyle.secondary,
                custom_id=f"music:2:{state.token}:{action}",
                disabled=disabled,
            ),
            state.token,
            action,
        )

    loop = button(
        "loop",
        "循环 · " + LOOP_LABELS[state.repeat],
        state.repeat,
        "🔂" if state.repeat == "one" else "🔁",
        disabled=not state.track.id,
    )
    prev = button("previous", "上一首", "back", "⏮️", disabled=not state.has_previous)
    toggle = (
        button("resume", "继续", "play", "▶️")
        if state.phase == "paused"
        else button("pause", "暂停", "pause", "⏸️", disabled=state.phase == "preparing")
    )
    skip = button("skip", "下一首", "next", "⏭️")
    return (
        ui.ActionRow(loop, prev, toggle, skip),
        ui.ActionRow(
            button("queue", "队列", "queue", "📋"),
            button("refresh", "刷新", "refresh", "🔄"),
            button("remove", "移除", "remove", "✖️"),
        ),
    )


def render(state: Playback, details: Details, icons: Icons) -> ui.LayoutView:
    track = state.track
    active = state.phase in ACTIVE
    title, url = track.title, None
    if track.url:
        try:
            ref = parse_reference(track.url)
            url = ref.url
            if (
                details.title
                and not track.path
                and (title == ref.title or title == f"{details.title} — {details.artist}")
            ):
                title = details.title
        except ValueError:
            pass
    title = label(title) or "未命名曲目"
    title_line = f"## [{title}](<{url}>)" if url else f"## {title}"
    platform = {"B站": "Bilibili", "本地": "本地音频"}.get(track.platform, track.platform)
    if track.stream and platform == "Spotify":
        platform += " 试听"
    meta = f"**循环** {LOOP_LABELS[state.repeat]}  ·  **音源** {label(platform, 24)}"
    header = [title_line]
    if details.artist:
        header.append("来自 " + label(details.artist, 60))
    header.append(meta)
    cover = details.cover
    if not cover and "record" in icons:
        cover = f"https://cdn.discordapp.com/emojis/{icons['record']}.png?size=128"
    color = {"paused": 0xF9C581, "preparing": 0x9DAFFF}.get(state.phase, MINT)
    container = ui.Container(accent_color=color if active else 0x778398)
    if cover:
        thumb = ui.Thumbnail(cover, description="唱片封面" if not details.cover else title[:100])
        container.add_item(ui.Section(*header, accessory=thumb))
    else:
        container.add_item(ui.TextDisplay("\n\n".join(header)))
    if state.phase == "preparing":
        container.add_item(ui.TextDisplay("正在准备音频…"))
    else:
        container.add_item(ui.TextDisplay(progress(state, icons)))
    footer = [PHASE[state.phase], f"由 {label(state.origin.requester, 32)} 点播"]
    if state.waiting and active:
        footer.append(f"待播 {state.waiting} 首")
    if state.token.startswith("demo-"):
        footer.insert(0, "静音示例")
    container.add_item(ui.TextDisplay("-# " + "  ·  ".join(footer)))
    if active:
        for row in _controls(state, icons):
            container.add_item(row)
    view = ui.LayoutView(timeout=None)
    view.add_item(container)
    return view
