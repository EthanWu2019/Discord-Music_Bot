"""Exact-host dispatch. Providers are explicitly registered in code."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from urllib.parse import parse_qs, urlsplit

from .base import Provider, Reference, invalid_url
from .bilibili import BilibiliProvider
from .soundcloud import SoundCloudProvider
from .spotify import SpotifyProvider
from .youtube import YouTubeProvider

log = logging.getLogger(__name__)


class ProviderRegistry:
    def __init__(self, providers: Iterable[Provider]):
        self._keys: dict[str, Provider] = {}
        self._hosts: dict[str, Provider] = {}
        for provider in providers:
            if provider.key in self._keys:
                raise ValueError(f"重复的平台标识 {provider.key}")
            self._keys[provider.key] = provider
            for host in provider.hosts:
                if host.lower() in self._hosts:
                    raise ValueError(f"重复的平台域名 {host}")
                self._hosts[host.lower()] = provider

    def get(self, key: str) -> Provider:
        return self._keys[key]

    def parse(self, url: str) -> Reference:
        if not isinstance(url, str):
            raise invalid_url()
        url = url.strip().removeprefix("<").removesuffix(">")
        if len(url) > 2048 or re.search(r"[\s\x00-\x1f\x7f\\]", url):
            raise invalid_url()
        try:
            parsed = urlsplit(url)
            params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=64)
        except ValueError:
            raise invalid_url() from None
        # Use the full authority, rejecting credentials, ports and lookalike domains.
        provider = self._hosts.get(parsed.netloc.lower())
        if provider is None or parsed.scheme not in {"http", "https"}:
            raise invalid_url()
        try:
            ref = provider.parse(parsed, params)
        except ValueError:
            raise
        except Exception as exc:
            log.warning("Link parsing failed for %s (%s)", provider.key, type(exc).__name__)
            raise invalid_url() from None
        if not isinstance(ref, Reference) or ref.key != provider.key or ref.platform != provider.label:
            raise invalid_url()
        return ref


DEFAULT_PROVIDERS = ProviderRegistry(
    [BilibiliProvider(), SpotifyProvider(), YouTubeProvider(), SoundCloudProvider()]
)


def parse_reference(url: str) -> Reference:
    return DEFAULT_PROVIDERS.parse(url)
