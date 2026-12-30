"""YouTube and YouTube Music references share a single video ID."""

import re
from urllib.parse import SplitResult

from .base import Provider, Reference, TitleRequest, invalid_url, single


class YouTubeProvider(Provider):
    key = "youtube"
    label = "YouTube"
    hosts = frozenset(
        {"www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
    )

    def parse(self, url: SplitResult, params: dict[str, list[str]]) -> Reference:
        path = url.path.removesuffix("/")
        if url.netloc.lower() == "youtu.be":
            video = path.removeprefix("/")
        elif path == "/watch":
            video = single(params, "v")
        elif match := re.fullmatch(r"/(?:shorts|embed|live)/([^/]+)", path):
            video = match[1]
        else:
            raise invalid_url()
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
            raise invalid_url()
        return Reference(
            self.key,
            self.label,
            video,
            f"https://www.youtube.com/watch?v={video}",
            f"{self.label} · {video}",
        )

    def title_request(self, ref: Reference) -> TitleRequest:
        return TitleRequest(
            "https://www.youtube.com/oembed", {"url": ref.url, "format": "json"}, ("title",)
        )
