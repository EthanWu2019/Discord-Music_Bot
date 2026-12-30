"""Bilibili video references, including individual parts and opaque share links."""

import re
from pathlib import Path
from urllib.parse import SplitResult

from .base import Provider, Reference, TitleRequest, invalid_url, single
from .remote import RemoteAudio, download


class BilibiliProvider(Provider):
    key = "bilibili"
    label = "B站"
    hosts = frozenset({"www.bilibili.com", "m.bilibili.com", "bilibili.com", "b23.tv"})

    def parse(self, url: SplitResult, params: dict[str, list[str]]) -> Reference:
        path = url.path.removesuffix("/")
        if url.netloc.lower() == "b23.tv":
            if not re.fullmatch(r"/[A-Za-z0-9_-]{3,80}", path):
                raise invalid_url()
            code = path[1:]
            return Reference(
                self.key,
                self.label,
                f"short:{code}",
                f"https://b23.tv/{code}",
                f"{self.label} · {code}",
            )

        match = re.fullmatch(r"/video/(BV[A-Za-z0-9]{10}|av[1-9][0-9]{0,18})", path)
        page = single(params, "p", "1")
        if not match or not re.fullmatch(r"[1-9][0-9]{0,5}", page):
            raise invalid_url()
        source_id = match[1] if page == "1" else f"{match[1]}?p={page}"
        return Reference(
            self.key,
            self.label,
            source_id,
            f"https://www.bilibili.com/video/{source_id}",
            f"{self.label} · {source_id}",
        )

    def title_request(self, ref: Reference) -> TitleRequest | None:
        if ref.source_id.startswith("short:"):
            return None
        video = ref.source_id.partition("?")[0]
        params = {"bvid": video} if video.startswith("BV") else {"aid": video[2:]}
        return TitleRequest("https://api.bilibili.com/x/web-interface/view", params, ("data", "title"))

    def can_fetch(self, ref: Reference) -> bool:
        # A short share link hides its target behind a redirect, which is never followed.
        return not ref.source_id.startswith("short:")

    async def fetch_audio(
        self, ref: Reference, destination: Path, *, cancelled=None, client=None
    ) -> RemoteAudio | None:
        # source_id already carries the part marker, so the canonical URL keeps ?p=.
        return await download(ref, ref.url, destination, cancelled=cancelled)
