"""Spotify Web API metadata search. No user account, audio, or disk token cache."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass

import aiohttp

from .config import Settings
from .metadata import cover_url

_TOKEN = "https://accounts.spotify.com/api/token"
_SEARCH = "https://api.spotify.com/v1/search"
_UNAVAILABLE = "Spotify 搜索暂时不可用，请稍后重试或直接粘贴单曲链接。"
_LIMITED = "Spotify 搜索请求过多，请稍后重试或直接粘贴单曲链接。"


class SearchUnavailable(ValueError):
    """Only fixed, public error messages may be passed to the interaction."""


@dataclass(frozen=True, slots=True)
class Song:
    url: str
    title: str
    cover: str | None = None


async def _json(response: aiohttp.ClientResponse, limit: int) -> dict:
    if response.status != 200 or response.content_type != "application/json":
        raise SearchUnavailable(_UNAVAILABLE)
    data = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        if len(data) + len(chunk) > limit:
            raise SearchUnavailable(_UNAVAILABLE)
        data.extend(chunk)
    value = json.loads(data)
    if not isinstance(value, dict):
        raise SearchUnavailable(_UNAVAILABLE)
    return value


def _top_track(data: dict) -> Song | None:
    items = data["tracks"]["items"]
    if not isinstance(items, list):
        raise SearchUnavailable(_UNAVAILABLE)
    for item in items:
        if not isinstance(item, dict) or item.get("is_local") or item.get("is_playable") is False:
            continue
        ident, name = item.get("id"), item.get("name")
        if not isinstance(ident, str) or not re.fullmatch("[a-zA-Z0-9]{22}", ident):
            continue
        if item.get("type", "track") != "track" or not isinstance(name, str) or not name.strip():
            continue
        artists = [
            a["name"].strip()
            for a in item.get("artists", [])
            if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip()
        ]
        label = f"{name} — {', '.join(artists)}" if artists else name
        label = " ".join(label.replace("\x00", "").split())[:160]
        if label:
            album = item.get("album")
            images = album.get("images") if isinstance(album, dict) else None
            cover = None
            if isinstance(images, list):
                for image in images:
                    if isinstance(image, dict):
                        cover = cover_url("spotify", image.get("url"))
                        if cover:
                            break
            return Song(f"https://open.spotify.com/track/{ident}", label, cover)
    return None


class SpotifySearch:
    def __init__(self, settings: Settings, http: aiohttp.ClientSession):
        self._settings = settings
        self._http = http
        self._refresh = asyncio.Lock()
        self._token = ""
        self._expires = 0.0
        self._retry_at = 0.0

    @property
    def configured(self) -> bool:
        return bool(self._settings.spotify_client_id and self._settings.spotify_client_secret)

    def _rate_limit(self, response: aiohttp.ClientResponse) -> None:
        if response.status == 429:
            delay = response.headers.get("Retry-After", "")
            seconds = int(delay) if re.fullmatch(r"[0-9]{1,6}", delay) else 30
            self._retry_at = time.monotonic() + max(seconds, 1)
            raise SearchUnavailable(_LIMITED)

    async def _access_token(self) -> str:
        async with self._refresh:
            now = time.monotonic()
            if now < self._retry_at:
                raise SearchUnavailable(_LIMITED)
            if self._token and now < self._expires:
                return self._token
            auth = aiohttp.encode_basic_auth(
                self._settings.spotify_client_id, self._settings.spotify_client_secret
            )
            async with self._http.post(
                _TOKEN,
                headers={"Authorization": auth},
                data={"grant_type": "client_credentials"},
                allow_redirects=False,
            ) as response:
                self._rate_limit(response)
                data = await _json(response, 16384)
            token, ttl = data.get("access_token"), data.get("expires_in")
            if not isinstance(token, str) or not token or type(ttl) is not int or ttl <= 0:
                raise SearchUnavailable(_UNAVAILABLE)
            self._token = token
            self._expires = now + max(0, ttl - 60)
            return token

    async def first(self, query: str) -> Song | None:
        """Search once per submitted name. Refresh an expired credential at most once."""
        if not self.configured:
            raise SearchUnavailable("尚未配置 Spotify 搜索，请直接粘贴单曲链接。")
        params = {"q": query, "type": "track", "market": self._settings.spotify_market, "limit": "5"}
        try:
            async with asyncio.timeout(6):
                for attempt in range(2):
                    token = await self._access_token()
                    async with self._http.get(
                        _SEARCH,
                        params=params,
                        headers={"Authorization": f"Bearer {token}"},
                        allow_redirects=False,
                    ) as response:
                        self._rate_limit(response)
                        if response.status == 401 and not attempt:
                            if self._token == token:
                                self._token = ""
                            continue
                        return _top_track(await _json(response, 262144))
        except SearchUnavailable:
            raise
        except (TimeoutError, aiohttp.ClientError, ValueError, TypeError, KeyError, RecursionError):
            raise SearchUnavailable(_UNAVAILABLE) from None
        raise SearchUnavailable(_UNAVAILABLE)
