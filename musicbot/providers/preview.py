"""Spotify public preview audio.

Spotify does not publish a public audio stream for a track. It does publish a short
preview clip on its own embed page, and that clip is what a player may use. Nothing
here decrypts, unlocks or reconstructs a full track: the preview is fetched exactly as
the embed player fetches it, and tracks without a preview simply have no audio.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import aiohttp

from .base import Reference
from .remote import RemoteAudio

# The embed page is a fixed public document for one track id.
EMBED_TEMPLATE = "https://open.spotify.com/embed/track/{track}"
# Only previews published by Spotify's own CDN are accepted.
PREVIEW_HOST = "p.scdn.co"
PREVIEW_PATTERN = re.compile(r"https://p\.scdn\.co/mp3-preview/[A-Za-z0-9]+")
MAX_PAGE_BYTES = 64 * 1024
MAX_PREVIEW_BYTES = 4 * 1024**2
PAGE_SECONDS = 10
PREVIEW_SECONDS = 30


def _aborted(cancelled) -> bool:
    return cancelled is not None and cancelled()


async def fetch(
    client: aiohttp.ClientSession,
    reference: Reference,
    destination: Path,
    *,
    cancelled=None,
) -> RemoteAudio | None:
    """Return the public preview clip for one track, or None when there is none."""
    if _aborted(cancelled):
        return None
    embed = EMBED_TEMPLATE.format(track=reference.source_id)
    try:
        async with asyncio.timeout(PAGE_SECONDS):
            async with client.get(
                embed,
                allow_redirects=False,
                headers={"Accept": "text/html"},
            ) as response:
                if response.status != 200:
                    return None
                body = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    body.extend(chunk)
                    if len(body) > MAX_PAGE_BYTES:
                        return None
                    if _aborted(cancelled):
                        return None
    except (TimeoutError, aiohttp.ClientError):
        return None
    match = PREVIEW_PATTERN.search(body.decode("utf-8", "replace"))
    if match is None:
        return None
    preview = match.group(0)
    target = destination / "preview.mp3"
    try:
        async with asyncio.timeout(PREVIEW_SECONDS):
            async with client.get(preview, allow_redirects=False) as response:
                if response.status != 200:
                    return None
                written = 0
                with target.open("wb") as out:
                    async for chunk in response.content.iter_chunked(65536):
                        written += len(chunk)
                        if written > MAX_PREVIEW_BYTES:
                            return None
                        if _aborted(cancelled):
                            return None
                        out.write(chunk)
    except (TimeoutError, aiohttp.ClientError):
        target.unlink(missing_ok=True)
        return None
    if not 0 < target.stat().st_size <= MAX_PREVIEW_BYTES:
        target.unlink(missing_ok=True)
        return None
    if _aborted(cancelled):
        target.unlink(missing_ok=True)
        return None
    # The clip has no usable title of its own. Keep the reference title.
    return RemoteAudio(reference, target, reference.title)
