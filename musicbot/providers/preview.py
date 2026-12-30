"""Spotify public preview audio.

Spotify does not publish a public audio stream for a track. It does publish a short
preview clip on its own embed page, and that clip is what a player may use. Nothing
here decrypts, unlocks or reconstructs a full track: the preview is fetched exactly as
the embed player fetches it, and tracks without a preview simply have no audio.

The three outcomes are kept apart. A page without a preview is a lasting answer, a
platform that cannot answer right now is a temporary failure, and a request that was
cancelled is neither.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import aiohttp

from .base import Reference, RemoteAudioTemporary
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
# The message the user sees when the platform cannot answer right now.
TEMPORARY = "平台暂时无法提供该音频，请稍后重试。"


def _aborted(cancelled) -> bool:
    return cancelled is not None and cancelled()


async def fetch(
    client: aiohttp.ClientSession,
    reference: Reference,
    destination: Path,
    *,
    cancelled=None,
) -> RemoteAudio | None:
    """Return the public preview clip for one track.

    Returns None when the track has no public preview. Raises
    ``RemoteAudioTemporary`` when the platform could not answer right now, so a
    temporary problem is never remembered as a lasting one.
    """
    if _aborted(cancelled):
        raise RemoteAudioTemporary("已取消。")
    embed = EMBED_TEMPLATE.format(track=reference.source_id)
    try:
        async with asyncio.timeout(PAGE_SECONDS):
            async with client.get(
                embed,
                allow_redirects=False,
                headers={"Accept": "text/html"},
            ) as response:
                if response.status != 200:
                    # The platform did not answer. This may pass.
                    raise RemoteAudioTemporary(TEMPORARY)
                body = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    body.extend(chunk)
                    if _aborted(cancelled):
                        raise RemoteAudioTemporary("已取消。")
                    if len(body) > MAX_PAGE_BYTES:
                        raise RemoteAudioTemporary(TEMPORARY)
    except TimeoutError:
        raise RemoteAudioTemporary(TEMPORARY) from None
    except aiohttp.ClientError as exc:
        raise RemoteAudioTemporary(TEMPORARY) from exc
    # Cancellation may arrive during the final read or context exit, without
    # giving the loop another chunk. Incomplete responses are inconclusive.
    if _aborted(cancelled):
        raise RemoteAudioTemporary("已取消。")
    match = PREVIEW_PATTERN.search(body.decode("utf-8", "replace"))
    if match is None:
        # Generic error pages (even with HTTP 200) and truncated bodies
        # cannot establish anything about the requested track.
        if reference.source_id.encode() not in body or b"</html>" not in body.lower():
            raise RemoteAudioTemporary(TEMPORARY)
        return None
    preview = match.group(0)
    target = destination / "preview.mp3"
    try:
        async with asyncio.timeout(PREVIEW_SECONDS):
            async with client.get(preview, allow_redirects=False) as response:
                if response.status != 200:
                    raise RemoteAudioTemporary(TEMPORARY)
                written = 0
                with target.open("wb") as out:
                    async for chunk in response.content.iter_chunked(65536):
                        written += len(chunk)
                        if _aborted(cancelled):
                            raise RemoteAudioTemporary("已取消。")
                        if written > MAX_PREVIEW_BYTES:
                            raise RemoteAudioTemporary(TEMPORARY)
                        out.write(chunk)
    except RemoteAudioTemporary:
        target.unlink(missing_ok=True)
        raise
    except TimeoutError:
        target.unlink(missing_ok=True)
        raise RemoteAudioTemporary(TEMPORARY) from None
    except aiohttp.ClientError as exc:
        target.unlink(missing_ok=True)
        raise RemoteAudioTemporary(TEMPORARY) from exc
    if not 0 < target.stat().st_size <= MAX_PREVIEW_BYTES:
        target.unlink(missing_ok=True)
        raise RemoteAudioTemporary(TEMPORARY)
    if _aborted(cancelled):
        target.unlink(missing_ok=True)
        raise RemoteAudioTemporary("已取消。")
    # The clip has no usable title of its own. Keep the reference title.
    return RemoteAudio(reference, target, reference.title)
