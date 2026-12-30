"""Offline tests for guild-scoped, operator-supplied audio files."""

import json
import wave
from dataclasses import replace
from unittest.mock import Mock

import pytest

from musicbot.audio import BufferedOpusSource
from musicbot.config import Settings
from musicbot.ingest import Ingest
from musicbot.library import Library
from musicbot.providers import LibraryFile, ProviderRegistry
from musicbot.providers.youtube import YouTubeProvider

GUILD = 17
OTHER = 23
URL = "https://youtu.be/a_12-bCDEfg?si=sample"
NAME = "演示.wav"


@pytest.fixture
def ingest(tmp_path):
    lib = Library(tmp_path)
    try:
        yield Ingest(Settings(lib.root, metadata=False, fetch_platform=False), lib, Mock(spec=[]))
    finally:
        lib.close()


def silence(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", ""))
        stream.writeframes(bytes(9600))
    return path


def configure(ingest, name=NAME):
    catalog = ingest.lib.root / "sources" / f"{GUILD}.json"
    catalog.write_text(json.dumps({URL: {"file": name}}), encoding="utf-8")
    return ingest.lib.resolve(GUILD, URL)


async def test_file_is_prepared_on_demand_and_deleted_source_invalidates_cached_audio(ingest):
    root = ingest.lib.root
    source = silence(root / "sources" / str(GUILD) / NAME)
    ref = configure(ingest)
    (track,) = await ingest.playable(GUILD, [ref])
    assert track == replace(ref, asset=LibraryFile(GUILD, NAME))
    assert track.playable and track.path is None and not ref.playable
    assert not list(root.rglob("*.opus"))
    assert ingest.lib.track(GUILD, ref.id) == ref
    (foreign,) = await ingest.playable(OTHER, [track])
    assert not foreign.playable and foreign.asset is None

    cached = await ingest.prepare_asset(GUILD, track.asset)
    assert cached.suffix == ".opus"
    reader = BufferedOpusSource(cached)
    try:
        assert reader.read() and reader.error is None
    finally:
        reader.cleanup()
    source.unlink()
    assert cached.is_file()
    with pytest.raises(ValueError):
        await ingest.prepare_asset(GUILD, track.asset)
    assert await ingest.playable(GUILD, [track]) == [ref]


@pytest.mark.parametrize(
    "kind",
    ["absolute", "nested", "backslash", "hidden", "symlink", "folder_link", "directory", "empty"],
)
async def test_unsafe_catalog_files_are_rejected_at_lookup_and_preparation(ingest, kind):
    folder = ingest.lib.root / "sources" / str(GUILD)
    source = silence(folder / NAME)
    name = NAME
    if kind == "absolute":
        name = str(source)
    elif kind in {"nested", "backslash", "hidden"}:
        name = {"nested": "dir/a.wav", "backslash": r"dir\a.wav", "hidden": ".a.wav"}[kind]
        silence(folder / name)
    elif kind == "symlink":
        target = source.rename(folder / "real.wav")
        source.symlink_to(target)
    elif kind == "folder_link":
        target = folder.rename(folder.with_name("other"))
        folder.symlink_to(target, target_is_directory=True)
    elif kind == "directory":
        source.unlink()
        source.mkdir()
    else:
        source.write_bytes(b"")
    ref = configure(ingest, name)
    assert await ingest.playable(GUILD, [ref]) == [ref]
    with pytest.raises(ValueError):
        await ingest.prepare_asset(GUILD, LibraryFile(GUILD, name))


@pytest.mark.parametrize("guild,name", [(OTHER, NAME), (GUILD, f"../{OTHER}/{NAME}")])
async def test_untrusted_provider_cannot_select_another_guilds_file(ingest, guild, name):
    class Stub(YouTubeProvider):
        async def resolve_audio(self, request, catalog):
            return LibraryFile(guild, name)

    for owner in (GUILD, OTHER):
        silence(ingest.lib.root / "sources" / str(owner) / NAME)
    ref = ingest.lib.resolve(GUILD, URL)
    custom = Ingest(ingest.settings, ingest.lib, ingest.http, providers=ProviderRegistry([Stub()]))
    assert await custom.playable(GUILD, [ref]) == [ref]
    with pytest.raises(ValueError):
        await custom.prepare_asset(GUILD, LibraryFile(guild, name))
