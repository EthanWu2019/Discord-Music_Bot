"""Spotify single-track references, including localized and embed URLs."""

import re
from urllib.parse import SplitResult

from .base import Provider, Reference, TitleRequest, invalid_url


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
