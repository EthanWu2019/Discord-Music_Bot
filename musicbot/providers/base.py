"""Public provider contract. Library IDs are scoped to one Discord guild."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import SplitResult

if TYPE_CHECKING:
    from .remote import RemoteAudio


@dataclass(frozen=True, slots=True)
class Reference:
    key: str
    platform: str
    source_id: str
    url: str
    title: str


@dataclass(frozen=True, slots=True)
class TitleRequest:
    endpoint: str
    params: dict[str, str]
    fields: tuple[str, ...] = ("title",)


@dataclass(frozen=True, slots=True)
class AudioRequest:
    guild_id: int
    ref: Reference


@dataclass(frozen=True, slots=True)
class LibraryMatch:
    """Return the ID of a track already imported into this guild."""

    guild_id: int
    track_id: int


@dataclass(frozen=True, slots=True)
class LibraryFile:
    """One file in the operator-provided library for this guild. No paths or URIs."""

    guild_id: int
    name: str


class RemoteAudioError(ValueError):
    """The platform offered no playable public audio for this reference.

    This is a lasting answer. A temporary failure must not raise this, so the bot
    does not remember a track as unavailable because the network hiccuped.
    """


class RemoteAudioTemporary(RemoteAudioError):
    """The platform could not answer right now. The track may work later."""


@dataclass(frozen=True, slots=True)
class PlatformAudio:
    """A reference whose public audio can be fetched on demand for one guild."""

    guild_id: int
    reference: Reference
    # True when a previous attempt found no public audio for this reference.
    unavailable: bool = False


AudioMatch = LibraryMatch | LibraryFile | PlatformAudio


@dataclass(frozen=True, slots=True)
class Catalog:
    """Read-only per-request snapshot. Keys are normalized platform URLs."""

    guild_id: int
    entries: Mapping[str, int | LibraryFile]

    def lookup(self, request: AudioRequest) -> AudioMatch | None:
        if request.guild_id != self.guild_id:
            return None
        target = self.entries.get(request.ref.url)
        if isinstance(target, LibraryFile):
            return target if target.guild_id == self.guild_id else None
        return LibraryMatch(self.guild_id, target) if target is not None else None


class Provider(ABC):
    key: str
    label: str
    hosts: frozenset[str]

    @abstractmethod
    def parse(self, url: SplitResult, params: dict[str, list[str]]) -> Reference:
        """Offline, deterministic and idempotent. Reject invalid links with ValueError."""

    @abstractmethod
    def title_request(self, ref: Reference) -> TitleRequest | None:
        """Describe an optional public JSON metadata lookup."""

    async def resolve_audio(self, request: AudioRequest, catalog: Catalog) -> AudioMatch | None:
        """Map a reference to an authorized library record, or return None.

        The authorized library always wins. Only when this guild holds no audio for
        the reference, and the platform offers public audio for it, the reference is
        resolved to a platform fetch instead.
        """
        found = catalog.lookup(request)
        if found is not None:
            return found
        if self.can_fetch_for(request.ref, request.guild_id):
            return PlatformAudio(request.guild_id, request.ref)
        return None

    def can_fetch(self, ref: Reference) -> bool:
        """Whether this platform can serve public audio for this reference."""
        return False

    def can_fetch_for(self, ref: Reference, guild_id: int) -> bool:
        """Whether this platform can serve public audio for this guild.

        What one guild learned about a track says nothing about another, so a platform
        that remembers per guild answers here.
        """
        if not self.can_fetch(ref):
            return False
        return True

    def remember(self, ref: Reference, available: bool) -> None:
        """Record what a previous attempt found, so the status stays honest.

        Only a confirmed answer may be remembered. A temporary failure must not mark a
        track as unavailable.
        """
        return None

    def remember_for(self, ref: Reference, available: bool, guild_id: int) -> None:
        """Record what a previous attempt found for this guild."""
        self.remember(ref, available)

    async def fetch_audio(
        self,
        ref: Reference,
        destination: Path,
        *,
        cancelled: Callable[[], bool] | None = None,
        client=None,
    ) -> "RemoteAudio | None":
        """Download public audio for this reference into destination.

        Return None when the platform offers no public audio for the reference. The
        destination is a private directory owned by the caller. A platform that needs
        network access of its own receives the shared HTTP client here.
        """
        return None


def invalid_url() -> ValueError:
    return ValueError("请提供 B站、Spotify、YouTube 或 SoundCloud 的单曲链接。")


def single(params: dict[str, list[str]], key: str, default: str = "") -> str:
    values = params.get(key, [default])
    if len(values) != 1:
        raise invalid_url()
    return values[0]
