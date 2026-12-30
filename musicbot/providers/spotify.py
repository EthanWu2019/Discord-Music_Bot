"""Spotify single-track references, including localized and embed URLs."""

import re
import time
from pathlib import Path
from urllib.parse import SplitResult

from .base import Provider, Reference, RemoteAudioTemporary, TitleRequest, invalid_url
from .preview import TEMPORARY
from .preview import fetch as fetch_preview
from .remote import RemoteAudio

# A track that was found to have no preview is remembered for a while. The record is
# scoped to the guild that asked, so one guild cannot silence a track for another.
UNAVAILABLE_SECONDS = 3600
# Bound the number of remembered tracks.
MAX_REMEMBERED = 512


class SpotifyProvider(Provider):
    key = "spotify"
    label = "Spotify"
    hosts = frozenset({"open.spotify.com"})

    def __init__(self):
        # (guild id, track id) -> the time the track was found to have no preview.
        self._without_preview: dict[tuple[int, str], float] = {}

    def parse(self, url: SplitResult, params: dict[str, list[str]]) -> Reference:
        match = re.fullmatch(
            r"/(?:intl-[a-zA-Z-]+/)?(?:embed/)?track/([A-Za-z0-9]{22})", url.path.removesuffix("/")
        )
        if not match:
            raise invalid_url()
        track = match.group(1)
        return Reference(
            self.key,
            self.label,
            track,
            f"https://open.spotify.com/track/{track}",
            f"{self.label} · {track}",
        )

    def title_request(self, ref: Reference) -> TitleRequest:
        return TitleRequest(
            "https://open.spotify.com/oembed", {"url": ref.url, "format": "json"}, ("title",)
        )

    def can_fetch(self, ref: Reference) -> bool:
        # A track that was found to have no preview stays unavailable. Repeating the
        # request would fetch the same public embed page again for the same result.
        return not self._unavailable(0, ref.source_id)

    def can_fetch_for(self, ref: Reference, guild_id: int) -> bool:
        # The record is per guild, so one guild cannot silence a track for another.
        if not self.can_fetch(ref):
            return False
        return not self._unavailable(guild_id, ref.source_id)

    def remember(self, ref: Reference, available: bool) -> None:
        self.remember_for(ref, available, 0)

    def remember_for(self, ref: Reference, available: bool, guild_id: int) -> None:
        key = (guild_id, ref.source_id)
        if available:
            self._without_preview.pop(key, None)
            return
        # Only a confirmed answer is remembered, and only for this guild.
        self._without_preview[key] = time.monotonic()
        if len(self._without_preview) > MAX_REMEMBERED:
            oldest = min(self._without_preview, key=lambda k: self._without_preview[k])
            self._without_preview.pop(oldest, None)

    def _unavailable(self, guild_id: int, source_id: str) -> bool:
        key = (guild_id, source_id)
        stamp = self._without_preview.get(key)
        if stamp is None:
            return False
        if time.monotonic() - stamp >= UNAVAILABLE_SECONDS:
            self._without_preview.pop(key, None)
            return False
        return True

    async def fetch_audio(
        self, ref: Reference, destination: Path, *, cancelled=None, client=None
    ) -> RemoteAudio | None:
        # Spotify publishes a short preview clip, never a full public track stream.
        if client is None:
            raise RemoteAudioTemporary(TEMPORARY)
        return await fetch_preview(client, ref, destination, cancelled=cancelled)
