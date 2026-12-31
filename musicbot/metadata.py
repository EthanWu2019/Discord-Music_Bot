"""Display-only public metadata. Covers are links to trusted image CDNs, never downloads."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp

from .providers import DEFAULT_PROVIDERS, ProviderRegistry

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Details:
    title: str = ""
    artist: str = ""
    cover: str | None = None


def _text(value: object) -> str:
    return " ".join(value.replace("\x00", "").split())[:160] if isinstance(value, str) else ""


def cover_url(key: str, candidate: object) -> str | None:
    """Keep only static image paths, without tracking, credentials, ports or redirects."""
    if not isinstance(candidate, str) or len(candidate) > 1024:
        return None
    if re.search(r"[\s\x00-\x1f\x7f\\<>]", candidate):
        return None
    try:
        url = urlsplit(candidate)
    except ValueError:
        return None
    host, path = url.netloc.lower(), url.path
    if url.scheme not in ("https", "http") or not re.fullmatch(r"/[-a-zA-Z0-9_./]+", path):
        return None
    if ".." in path or "//" in path:
        return None
    hosts = {
        "bilibili": r"i[0-9]\.hdslb\.com",
        "youtube": r"(?:i\.ytimg|img\.youtube)\.com",
        "soundcloud": r"i[0-9]\.sndcdn\.com",
        "spotify": r"(?:i\.scdn\.co|image-cdn-[a-z]+\.spotifycdn\.com)",
    }
    if key not in hosts or not re.fullmatch(hosts[key], host):
        return None
    if key == "spotify":
        if not re.fullmatch(r"/image/[a-zA-Z0-9_-]+", path):
            return None
    elif not path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".avif")):
        return None
    return f"https://{host}{path}"


async def fetch_details(
    http: aiohttp.ClientSession, url: str, *, providers: ProviderRegistry = DEFAULT_PROVIDERS
) -> Details:
    """Use one bounded, non-redirecting provider JSON response for all three fields."""
    try:
        ref = providers.parse(url)
        spec = providers.get(ref.key).title_request(ref)
        if spec is None:
            return Details()
        async with (
            asyncio.timeout(3.5),
            http.get(
                spec.endpoint,
                params=spec.params,
                allow_redirects=False,
                headers={"Accept": "application/json"},
            ) as response,
        ):
            if response.status != 200 or response.content_type != "application/json":
                return Details()
            body = bytearray()
            async for chunk in response.content.iter_chunked(8192):
                body.extend(chunk)
                if len(body) > 65536:
                    return Details()
            data = json.loads(body)
            title = data
            for field in spec.fields:
                title = title[field]
            if ref.key == "bilibili":
                data = data["data"]
                owner = data.get("owner")
                author = owner.get("name") if isinstance(owner, dict) else None
                thumbnail = data.get("pic")
            else:
                author = data.get("author_name")
                thumbnail = data.get("thumbnail_url")
            return Details(_text(title), _text(author), cover_url(ref.key, thumbnail))
    except Exception as exc:
        log.debug("Optional display lookup failed (%s)", type(exc).__name__)
        return Details()


class DisplayCache:
    """Share a lookup between link admission and the live panel without a schema change."""

    def __init__(self, http: aiohttp.ClientSession, providers: ProviderRegistry, enabled: bool):
        self.http = http
        self.providers = providers
        self.enabled = enabled
        self._items: OrderedDict[tuple[int, str], tuple[float, Details]] = OrderedDict()

    def store(self, guild: int, url: str, info: Details) -> None:
        if not self.enabled:
            return
        key = (guild, url)
        ttl = 1800 if info.title or info.cover or info.artist else 30
        self._items[key] = (time.monotonic() + ttl, info)
        self._items.move_to_end(key)
        if len(self._items) > 512:
            self._items.popitem(last=False)

    async def get(self, guild: int, url: str | None) -> Details:
        if not url or not self.enabled:
            return Details()
        hit = self._items.get((guild, url))
        if hit and hit[0] > time.monotonic():
            return hit[1]
        info = await fetch_details(self.http, url, providers=self.providers)
        self.store(guild, url, info)
        return info
