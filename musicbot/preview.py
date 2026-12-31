"""A silent button demonstration. Its state is entirely in the sample message.

There is no voice client, persistence, title lookup or live player operation here.
The sample can only update itself or show a private example queue.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import discord

from .library import Track
from .metadata import Details
from .panel import Icons, render
from .player import LOOPS, Origin, Playback

_SAMPLES = (
    ("雾港的第一班船", "北岸小组", 185),
    ("末班列车驶向海边", "晚风电台", 208),
    ("沿海公路的灯", "蓝调时刻", 253),
    ("雨落在旧唱片上", "回声小铺", 197),
)


@dataclass(frozen=True, slots=True)
class Preview:
    index: int = 1
    paused: bool = False
    loop: int = 0
    mask: int = 15
    second: int = 73

    @classmethod
    def decode(cls, token: str) -> Preview:
        h = token.removeprefix("demo-")
        index, paused, loop, mask = (int(x, 16) for x in h[:4])
        second = int(h[4:], 16)
        if index >= len(_SAMPLES) or paused > 1 or loop >= len(LOOPS) or not mask & (1 << index):
            raise ValueError("这张示例卡片已过期。")
        return cls(index, bool(paused), loop, mask, second)

    def order(self) -> list[int]:
        return [i for i in range(len(_SAMPLES)) if self.mask & (1 << i)]

    def next_state(self, action: str) -> Preview:
        if action == "loop":
            return replace(self, loop=(self.loop + 1) % len(LOOPS))
        if action in ("pause", "resume"):
            return replace(self, paused=action == "pause")
        if action == "refresh":
            advance = 0 if self.paused else 6
            return replace(self, second=(self.second + advance) % _SAMPLES[self.index][2])
        order = self.order()
        step = -1 if action == "previous" else 1
        new_index = order[(order.index(self.index) + step) % len(order)]
        mask = self.mask
        if action == "remove":
            mask &= ~(1 << self.index)
            if not mask:
                return Preview()
        return replace(self, index=new_index, paused=False, second=0, mask=mask)

    def view(self, icons: Icons):
        title, artist, duration = _SAMPLES[self.index]
        token = f"demo-{self.index}{int(self.paused)}{self.loop}{self.mask:x}{self.second:04x}"
        state = Playback(
            token=token,
            track=Track(self.index + 1, title, "本地", None, None),
            origin=Origin(0, "小岛"),
            phase="paused" if self.paused else "playing",
            repeat=LOOPS[self.loop],
            waiting=len(self.order()) - 1,
            has_previous=len(self.order()) > 1,
            elapsed_ms=self.second * 1000,
            duration_ms=duration * 1000,
        )
        return render(state, Details(artist=artist), icons)


async def click_preview(i: discord.Interaction, token: str, action: str, icons: Icons) -> None:
    demo = Preview.decode(token)
    if action == "queue":
        order = demo.order()
        offset = order.index(demo.index)
        titles = [_SAMPLES[n][0] for n in order[offset:] + order[:offset]]
        lines = [f"{pos}. {title}" for pos, title in enumerate(titles, 1)]
        await i.response.send_message("**静音示例队列**\n" + "\n".join(lines), ephemeral=True)
        return
    await i.response.edit_message(
        view=demo.next_state(action).view(icons), allowed_mentions=discord.AllowedMentions.none()
    )
