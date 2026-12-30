"""Resolve a batch without changing its identity, order, or persistent bindings."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import replace

from .library import Library, Track
from .providers import (
    AudioMatch,
    AudioRequest,
    Catalog,
    LibraryFile,
    LibraryMatch,
    PlatformAudio,
    ProviderRegistry,
    Reference,
)
from .providers.catalog import asset_available, read_catalog

log = logging.getLogger(__name__)
LOOKUP_SECONDS = 3.0


class AudioResolver:
    def __init__(self, library: Library, providers: ProviderRegistry, *, fetch_platform: bool = True):
        self.library = library
        self.providers = providers
        # When disabled, only the authorized library is used and links stay pending.
        self.fetch_platform = fetch_platform
        # A slow service must not consume the slots of the other platforms.
        self.slots: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(8))

    async def _match(self, url: str, catalog: Catalog, deadline: float) -> AudioMatch | None:
        platform = "unknown"
        try:
            ref = self.providers.parse(url)
            platform = ref.key
            provider = self.providers.get(ref.key)
            request = AudioRequest(catalog.guild_id, ref)
            async with asyncio.timeout_at(deadline), self.slots[ref.key]:
                result = await provider.resolve_audio(request, catalog)
                if type(result) is LibraryFile:
                    available = await asyncio.to_thread(
                        asset_available, self.library.root, catalog.guild_id, result
                    )
                    return result if available else None
        except Exception as exc:
            # Do not log URLs, service responses or credentials. Cancellation propagates.
            log.warning("Audio lookup failed for %s (%s)", platform, type(exc).__name__)
            return None
        if (
            type(result) is LibraryMatch
            and type(result.guild_id) is int
            and result.guild_id == catalog.guild_id
            and type(result.track_id) is int
            and 0 < result.track_id < 2**63
        ):
            return result
        if (
            type(result) is PlatformAudio
            and self.fetch_platform
            and type(result.guild_id) is int
            and result.guild_id == catalog.guild_id
            and type(result.reference) is Reference
            and result.reference.key == platform
        ):
            return result
        return None

    async def batch(self, guild: int, tracks: list[Track]) -> list[Track]:
        current: dict[int, Track] = {}
        urls: dict[str, int] = {}
        for track in tracks:
            if track.id in current:
                continue
            try:
                item = self.library.track(guild, track.id)
            except ValueError:
                # A record that does not belong to this guild loses every media
                # reference. It must not keep a playable path, file or stream.
                current[track.id] = replace(track, path=None, asset=None, stream=None)
                continue
            current[item.id] = item
            if item.url and not item.path:
                urls[item.url] = item.id
        if urls:
            catalog = await asyncio.to_thread(read_catalog, self.library.root, guild, self.providers)
            deadline = asyncio.get_running_loop().time() + LOOKUP_SECONDS
            matches = await asyncio.gather(*(self._match(url, catalog, deadline) for url in urls))
            for track_id, match in zip(urls.values(), matches, strict=True):
                # An explicit upload or bind could have finished during the lookup.
                try:
                    item = self.library.track(guild, track_id)
                    current[track_id] = item
                    if item.path or match is None:
                        continue
                    if isinstance(match, LibraryFile):
                        current[track_id] = replace(item, asset=match)
                    elif isinstance(match, PlatformAudio):
                        current[track_id] = replace(item, stream=match)
                    else:
                        target = self.library.track(guild, match.track_id)
                        current[track_id] = replace(item, path=target.path)
                except ValueError:
                    # The record disappeared or belongs to another guild.
                    current[track_id] = replace(item, path=None, asset=None, stream=None)
                    continue
        return [current[t.id] for t in tracks]
