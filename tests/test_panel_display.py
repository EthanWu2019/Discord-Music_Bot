"""Discord-native layout, metadata validation and button round trips, all offline."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.http import handle_message_parameters

from musicbot.library import Track
from musicbot.metadata import Details, DisplayCache, cover_url, fetch_details
from musicbot.panel import MINT, PanelButton, progress, render, stamp
from musicbot.player import Origin, Playback
from musicbot.preview import Preview
from musicbot.providers import DEFAULT_PROVIDERS

URL = "https://www.bilibili.com/video/BV1234567890"
PIC = "https://i2.hdslb.com/bfs/archive/fake.jpg"
STATE = Playback(
    "1234567890abcdef",
    Track(1, "音乐会", "B站", URL, None),
    Origin(111, "听众"),
    "playing",
    "off",
    2,
    True,
    73000,
    208000,
)
ICONS = {
    p.stem[3:]: 10**17 + i
    for i, p in enumerate((Path(__file__).resolve().parents[1] / "assets/panel").glob("np_*.png"))
}


class Response:
    content_type = "application/json"
    status = 200

    def __init__(self, value):
        self.content = self
        self.value = value

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def iter_chunked(self, _):
        yield json.dumps(self.value).encode()


@pytest.mark.parametrize(
    "key, candidate, expected",
    [
        ("bilibili", PIC, PIC),
        ("bilibili", "http://i2.hdslb.com/bfs/archive/fake.jpg?t=123", PIC),
        ("youtube", "https://i.ytimg.com/vi/123/hq.jpg", "https://i.ytimg.com/vi/123/hq.jpg"),
        ("soundcloud", "https://i1.sndcdn.com/a.jpg", "https://i1.sndcdn.com/a.jpg"),
        ("spotify", "https://i.scdn.co/image/123", "https://i.scdn.co/image/123"),
        (
            "spotify",
            "https://image-cdn-fa.spotifycdn.com/image/a",
            "https://image-cdn-fa.spotifycdn.com/image/a",
        ),
        ("bilibili", PIC + "/private", None),
        ("bilibili", PIC.replace("com", "com.attacker.example"), None),
        ("bilibili", PIC.replace("com", "com:443"), None),
        ("bilibili", PIC.replace("i2", "x@i2"), None),
        ("bilibili", PIC.replace("fake", "a/../b"), None),
        ("bilibili", "https://localhost/file.jpg", None),
        ("bilibili", "https://[bad/url", None),
        ("bilibili", "file:///tmp/file.jpg", None),
        ("bilibili", "data:image/png;base64,123", None),
        ("bilibili", "https://i2.hdslb.com/x\n.jpg", None),
        ("spotify", PIC, None),
        ("spotify", {}, None),
        ("spotify", "https://i.scdn.co/audio/token", None),
    ],
)
def test_image_links_are_strict_and_provider_specific(key, candidate, expected):
    assert cover_url(key, candidate) == expected


async def test_display_cache_reuses_admission_metadata_and_respects_privacy_switch():
    data = {"data": {"owner": {"name": "Artist"}, "pic": PIC, "title": "Title"}}
    http = NS(get=Mock(return_value=Response(data)))
    cache = DisplayCache(http, DEFAULT_PROVIDERS, True)
    for guild in (1, 1, 2):
        assert await cache.get(guild, URL) == Details("Title", "Artist", PIC)
    assert http.get.call_count == 2
    disabled = DisplayCache(http, DEFAULT_PROVIDERS, False)
    assert await disabled.get(1, URL) == Details()
    assert await cache.get(1, None) == Details()
    assert http.get.call_count == 2
    for i in range(520):
        cache.store(1, str(i), Details(str(i)))
    assert len(cache._items) == 512


async def test_oembed_author_and_image_are_extracted_without_fetching_html_or_thumbnail():
    url = "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"
    data = {"title": "Title", "author_name": "Author", "thumbnail_url": url, "html": "<iframe>"}
    http = NS(get=Mock(return_value=Response(data)))
    result = await fetch_details(http, "https://youtu.be/abcdefghijk")
    assert result == Details("Title", "Author", url)
    assert http.get.call_count == 1
    assert http.get.call_args.kwargs["allow_redirects"] is False


async def test_native_card_buttons_progress_and_no_pings_on_the_wire():
    view = render(STATE, Details(artist="Artist", cover=PIC), ICONS)
    assert len(ICONS) == 18
    with handle_message_parameters(
        view=view, allowed_mentions=discord.AllowedMentions.none()
    ) as params:
        p = params.payload
        assert p["flags"] & (1 << 15)
        assert p["allowed_mentions"]["parse"] == []
        assert "content" not in p and "embeds" not in p
        (container,) = p["components"]
    assert container["type"] == 17 and container["accent_color"] == MINT
    header, bar, byline, first, second = container["components"]
    assert header["accessory"]["media"]["url"] == PIC
    assert URL in header["components"][0]["content"]
    assert "Artist" in header["components"][1]["content"]
    assert "Bilibili" in header["components"][2]["content"]
    assert "听众" in byline["content"]
    assert "01:13" in bar["content"] and "03:28" in bar["content"]
    assert "np_head" in bar["content"] and "np_fill" in bar["content"]
    buttons = first["components"] + second["components"]
    assert [b["label"] for b in buttons] == [
        "循环 · 关闭",
        "上一首",
        "暂停",
        "下一首",
        "队列",
        "刷新",
        "移除",
    ]
    assert len({b["custom_id"] for b in buttons}) == 7
    assert all(b["emoji"]["id"] in ICONS.values() for b in buttons)
    assert view.total_children_count <= 40


async def test_safe_fallback_without_images_or_custom_icons():
    track = Track(1, "@everyone ](https://bad) <@1234>\n# header", "本地", None, None)
    state = replace(STATE, origin=Origin(1, "@here"), track=track, has_previous=False)
    view = render(state, Details(), {})
    raw = json.dumps(view.to_components(), ensure_ascii=False)
    for unsafe in ("@everyone", "@here", "<@1234>", "https://bad", "np_head", "http:"):
        assert unsafe not in raw
    assert "●" in raw
    buttons = {x.action: x.item for x in view.walk_children() if isinstance(x, PanelButton)}
    assert buttons["previous"].disabled
    assert not buttons["pause"].disabled


@pytest.mark.parametrize(
    "phase,expected", [("preparing", "正在准备"), ("paused", "继续"), ("remove", "已移除")]
)
async def test_state_specific_cards(phase, expected):
    view = render(replace(STATE, phase=phase), Details(), ICONS)
    assert expected in json.dumps(view.to_components(), ensure_ascii=False)
    buttons = {x.action: x.item for x in view.walk_children() if isinstance(x, PanelButton)}
    if phase == "preparing":
        assert buttons["pause"].disabled and not buttons["skip"].disabled
    if phase == "remove":
        assert not buttons


def test_time_format_and_actual_source_duration():
    assert stamp(3614) == "1:00:14"
    assert progress(replace(STATE, duration_ms=None), {}).endswith("--:--")
    assert progress(replace(STATE, elapsed_ms=90000, duration_ms=30000), {}).startswith("00:30")
    assert progress(replace(STATE, phase="finished"), {}).startswith("03:28")


async def test_real_discord_viewstore_delivers_nested_buttons_once_even_after_edit():
    async with discord.Client(intents=discord.Intents.none()) as bot:
        bot.add_dynamic_items(PanelButton)
        state = bot._connection
        bot.panels = NS(click=AsyncMock())
        channel = bot.get_partial_messageable(111)
        iterator = [Preview().view(ICONS), render(STATE, Details(), ICONS)]
        for view in iterator:
            data = {
                "id": "100",
                "channel_id": "111",
                "type": 0,
                "flags": 32768,
                "author": {
                    "id": "2",
                    "username": "Bot",
                    "discriminator": "0",
                    "avatar": None,
                    "bot": True,
                },
                "content": "",
                "attachments": [],
                "embeds": [],
                "edited_timestamp": None,
                "mention_everyone": False,
                "pinned": False,
                "tts": False,
                "components": view.to_components(),
            }
            msg = discord.Message(state=state, channel=channel, data=data)
            state.store_view(view, msg.id)
            for child in view.walk_children():
                if not isinstance(child, PanelButton):
                    continue
                cid = child.custom_id
                interaction = NS(client=bot, message=msg, data={"component_type": 2, "custom_id": cid})
                state._view_store.dispatch_view(2, cid, interaction)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                bot.panels.click.assert_awaited_once_with(interaction, child.token, child.action)
                bot.panels.click.reset_mock()


async def test_412_can_use_existing_display_fields_without_retrieving_any_more_content(tmp_path):
    from musicbot.providers.remote import RemoteAudio

    response = Response({})
    response.status = 412
    http = NS(get=Mock(return_value=response))
    cache = DisplayCache(http, DEFAULT_PROVIDERS, True)
    assert await cache.get(1, URL) == Details()
    ref = DEFAULT_PROVIDERS.parse(URL)
    cache.supplement(1, RemoteAudio(ref, tmp_path / "unused", "Song", "UP", PIC + "?private=no"))
    assert await cache.get(1, URL) == Details("Song", "UP", PIC)
    assert cache.cached(2, URL) is None
    assert http.get.call_count == 1
    disabled = DisplayCache(http, DEFAULT_PROVIDERS, False)
    disabled.supplement(1, RemoteAudio(ref, tmp_path / "unused", "Song", "UP", PIC))
    assert not disabled._items


async def test_late_empty_lookup_preserves_album_art_and_rejects_bad_hosts(tmp_path, monkeypatch):
    from musicbot import metadata
    from musicbot.providers.remote import RemoteAudio

    ref = DEFAULT_PROVIDERS.parse(URL)
    cache = DisplayCache(None, DEFAULT_PROVIDERS, True)

    async def late(*a, **kw):
        cache.supplement(1, RemoteAudio(ref, tmp_path / "unused", "Song", "UP", PIC))
        return Details()

    monkeypatch.setattr(metadata, "fetch_details", late)
    assert (await cache.get(1, URL)) == Details("Song", "UP", PIC)
    cache.supplement(2, RemoteAudio(ref, tmp_path / "unused", "Song", "UP", "https://localhost/p.jpg"))
    assert cache.cached(2, URL) == Details("Song", "UP")
