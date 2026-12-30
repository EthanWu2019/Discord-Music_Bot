"""Audio-library matching and link metadata for supported services."""

from .base import (
    AudioMatch,
    AudioRequest,
    Catalog,
    LibraryFile,
    LibraryMatch,
    PlatformAudio,
    Provider,
    Reference,
    RemoteAudioError,
    RemoteAudioTemporary,
    TitleRequest,
)
from .registry import DEFAULT_PROVIDERS, ProviderRegistry, parse_reference

__all__ = [
    "DEFAULT_PROVIDERS",
    "AudioMatch",
    "AudioRequest",
    "Catalog",
    "LibraryFile",
    "LibraryMatch",
    "PlatformAudio",
    "Provider",
    "ProviderRegistry",
    "Reference",
    "RemoteAudioError",
    "RemoteAudioTemporary",
    "TitleRequest",
    "parse_reference",
]
