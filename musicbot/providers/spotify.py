"""Spotify single-track references, including localized and embed URLs."""

import re
from pathlib import Path
from urllib.parse import SplitResult

from .base import Provider, Reference, TitleRequest, invalid_url
from .preview import fetch as fetch_preview
from .remote import RemoteAudio


class SpotifyProvider(Provider):
    key = "spotify"
    label = "Spotify"
    hosts = frozenset({"open.spotify.com"})

    def parse(self, url: SplitResult, params: dict[str, list[str]]) -> Reference:
        match = re.fullmatch(
            r"/(?:intl-[a-zA-Z-]+/)?(?:embed/)?track/([A-Za-z0-9]{22})", url.path.removesuffix("/")
        )
        if not match:
            raise invalid_url()
        track = match[1]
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
        return True

    async def fetch_audio(
        self, ref: Reference, destination: Path, *, cancelled=None, client=None
    ) -> RemoteAudio | None:
        # Spotify publishes a short preview clip, never a full public track stream.
        if client is None:
            return None
        return await fetch_preview(client, ref, destination, cancelled=cancelled)
