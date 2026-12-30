"""Audio-library matching and link metadata for supported services."""

from .base import (
    AudioMatch,
    AudioRequest,
    Catalog,
    LibraryFile,
    LibraryMatch,
    Provider,
    Reference,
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
    "Provider",
    "ProviderRegistry",
    "Reference",
    "TitleRequest",
    "parse_reference",
]
