"""Per-guild indexes and operator-provided media. No redirects or path traversal."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from pathlib import Path
from types import MappingProxyType
from typing import BinaryIO

from ..audio import MAX_INPUT_BYTES
from .base import Catalog, LibraryFile
from .registry import ProviderRegistry

log = logging.getLogger(__name__)
MAX_CATALOG_BYTES = 1024 * 1024
_MEDIA_SUFFIXES = {
    ".aac",
    ".aif",
    ".aiff",
    ".flac",
    ".m4a",
    ".mp3",
    ".mp4",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
}


def _open(root: Path, name: str, *, folder: str | None = None) -> BinaryIO:
    """Pin every directory descriptor before opening the next component."""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open(root / "sources", flags | os.O_DIRECTORY)
    try:
        if folder is None:
            fd = os.open(name, flags | os.O_NONBLOCK, dir_fd=parent)
        else:
            child = os.open(folder, flags | os.O_DIRECTORY, dir_fd=parent)
            try:
                fd = os.open(name, flags | os.O_NONBLOCK, dir_fd=child)
            finally:
                os.close(child)
    finally:
        os.close(parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("只接受普通文件。")
    return os.fdopen(fd, "rb")


def _valid_name(name: str) -> bool:
    return (
        type(name) is str
        and 0 < len(name) <= 255
        and name == name.strip()
        and not name.startswith(".")
        and not re.search(r"[/\\:\x00-\x1f\x7f]", name)
        and Path(name).suffix.lower() in _MEDIA_SUFFIXES
    )


def open_asset(root: Path, guild: int, asset: LibraryFile) -> BinaryIO:
    if (
        type(guild) is not int
        or not 0 < guild < 2**63
        or type(asset) is not LibraryFile
        or type(asset.guild_id) is not int
        or asset.guild_id != guild
        or not _valid_name(asset.name)
    ):
        raise ValueError("无效的服务器曲库文件。")
    try:
        file = _open(root, asset.name, folder=str(guild))
        if not 0 < os.fstat(file.fileno()).st_size <= MAX_INPUT_BYTES:
            file.close()
            raise ValueError("曲库文件为空或超过大小限制。")
        return file
    except OSError as exc:
        raise ValueError("无法打开本服务器的曲库文件。") from exc


def asset_available(root: Path, guild: int, asset: LibraryFile) -> bool:
    try:
        with open_asset(root, guild, asset):
            return True
    except ValueError:
        return False


def _read(root: Path, guild_id: int) -> dict:
    with _open(root, f"{guild_id}.json") as stream:
        raw = stream.read(MAX_CATALOG_BYTES + 1)
    if len(raw) > MAX_CATALOG_BYTES:
        raise ValueError("Catalog file too large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def read_catalog(root: Path, guild_id: int, providers: ProviderRegistry) -> Catalog:
    entries: dict[str, int | LibraryFile] = {}
    if type(guild_id) is not int or not 0 < guild_id < 2**63:
        raise ValueError("无效的服务器编号。")
    try:
        data = _read(root, guild_id)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError, RecursionError) as exc:
        log.warning("Ignoring unavailable source catalog (%s)", type(exc).__name__)
        data = {}
    for url, value in data.items():
        if type(value) is int and 0 < value < 2**63:
            target = value
        elif isinstance(value, dict) and value.keys() == {"file"} and _valid_name(value["file"]):
            target = LibraryFile(guild_id, value["file"])
        else:
            continue
        try:
            ref = providers.parse(url)
        except ValueError:
            continue
        entries[ref.url] = target
    return Catalog(guild_id, MappingProxyType(entries))
