"""SoundCloud public track references and unexpanded short links."""

import re
from urllib.parse import SplitResult

from .base import Provider, Reference, TitleRequest, invalid_url


class SoundCloudProvider(Provider):
    key = "soundcloud"
    label = "SoundCloud"
    hosts = frozenset({"www.soundcloud.com", "soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"})

    def parse(self, url: SplitResult, params: dict[str, list[str]]) -> Reference:
        path = url.path.removesuffix("/")
        if "secret_token" in params:
            raise ValueError("请使用公开的单曲链接，不要提交私密分享令牌。")
        if url.netloc.lower() == "on.soundcloud.com":
            if not re.fullmatch(r"/[A-Za-z0-9_-]{3,80}", path):
                raise invalid_url()
            code = path[1:]
            return Reference(
                self.key,
                self.label,
                f"short:{code}",
                f"https://on.soundcloud.com/{code}",
                f"{self.label} · {code}",
            )

        match = re.fullmatch(r"/([a-zA-Z0-9_-]{1,100})/([a-zA-Z0-9_-]{1,150})", path)
        if not match or match[1].lower() in {"discover", "charts", "search", "you", "stream", "tags"}:
            raise invalid_url()
        if match[2].lower() in {"sets", "reposts", "likes", "popular-tracks", "tracks", "albums"}:
            raise invalid_url()
        source_id = path[1:].lower()
        return Reference(
            self.key,
            self.label,
            source_id,
            f"https://soundcloud.com/{source_id}",
            match[2].lower().replace("-", " "),
        )

    def title_request(self, ref: Reference) -> TitleRequest | None:
        if ref.source_id.startswith("short:"):
            return None
        return TitleRequest(
            "https://soundcloud.com/oembed", {"url": ref.url, "format": "json"}, ("title",)
        )
