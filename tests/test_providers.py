"""Offline contracts for platform references and authorized guild audio lookups."""

import asyncio
import json
from dataclasses import FrozenInstanceError, replace
from unittest.mock import AsyncMock, Mock

import pytest

from musicbot.config import Settings
from musicbot.ingest import Ingest
from musicbot.library import Library
from musicbot.providers import (
    DEFAULT_PROVIDERS,
    AudioRequest,
    LibraryMatch,
    Provider,
    ProviderRegistry,
    parse_reference,
)
from musicbot.providers.youtube import YouTubeProvider

GUILD = 17
OTHER = 23
YT = "https://youtu.be/a_12-bCDEfg?si=sample"
SP = "https://open.spotify.com/intl-fr/track/abcdefghijklmnopqrstuv?si=sample"
BV = "https://m.bilibili.com/video/BV1234abcdEF/?p=2&spm_id_from=123"
SC = "https://m.soundcloud.com/Sample-Artist/Sample-Track?si=sample"


@pytest.fixture
def library(tmp_path):
    lib = Library(tmp_path)
    try:
        yield lib
    finally:
        lib.close()


def register(lib, name="recording", guild=GUILD, url=None):
    folder = lib.root / "audio" / str(guild)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.opus"
    path.touch()
    return lib.register(guild, name, path, url)


def mapping(lib, entries, guild=GUILD):
    path = lib.root / "sources" / f"{guild}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def service(lib, resolver=None):
    registry = DEFAULT_PROVIDERS
    if resolver is not None:

        class Stub(YouTubeProvider):
            async def resolve_audio(self, request, catalog):
                return await resolver(request, catalog)

        registry = ProviderRegistry([Stub(), DEFAULT_PROVIDERS.get("spotify")])
    http = Mock(spec=[])
    return Ingest(
        Settings(lib.root, metadata=False, fetch_platform=False), lib, http, providers=registry
    )


@pytest.mark.parametrize(
    "url,key,label",
    [
        (YT, "youtube", "YouTube"),
        (SP, "spotify", "Spotify"),
        (BV, "bilibili", "B站"),
        (SC, "soundcloud", "SoundCloud"),
    ],
)
def test_reference_is_canonical_stable_and_immutable(url, key, label):
    ref = parse_reference(url)
    assert ref.key == key and ref.platform == label
    assert ref.title and ref.source_id
    assert ref == parse_reference(ref.url)
    assert isinstance(DEFAULT_PROVIDERS.get(key), Provider)
    with pytest.raises(FrozenInstanceError):
        ref.url = "https://example.invalid"


def test_distinct_parts_and_shortlinks_do_not_collide():
    first = parse_reference(BV.replace("p=2", "p=1"))
    second = parse_reference(BV)
    assert first.source_id != second.source_id
    assert parse_reference("https://b23.tv/BV1234abcdEF").source_id != first.source_id
    assert (
        parse_reference("https://on.soundcloud.com/sample-track").source_id
        != parse_reference(SC).source_id
    )


def test_registry_rejects_ambiguous_platforms_and_hosts():
    class AnotherYouTube(YouTubeProvider):
        key = "alternate"
        hosts = frozenset({"YOUTU.BE"})

    with pytest.raises(ValueError):
        ProviderRegistry([YouTubeProvider(), YouTubeProvider()])
    with pytest.raises(ValueError):
        ProviderRegistry([YouTubeProvider(), AnotherYouTube()])


async def test_mixed_playlist_resolves_original_and_canonical_urls_in_place(library):
    files = [register(library, f"local-{n}") for n in range(4)]
    urls = [BV, SP, YT, SC]
    refs = [library.resolve(GUILD, url) for url in urls]
    mapping(library, {url if i % 2 else refs[i].url: files[i].id for i, url in enumerate(urls)})
    library.create(GUILD, "Mix", 100)
    for i in (3, 2, 0, 1, 2):
        library.add(GUILD, "Mix", refs[i].id)
    items = library.tracks(GUILD, "Mix")
    resolved = await service(library).playable(GUILD, items)
    assert resolved == [replace(refs[i], path=files[i].path) for i in (3, 2, 0, 1, 2)]
    assert library.tracks(GUILD, "Mix") == items
    assert all(t.path is None for t in items)


async def test_mapping_reloads_and_revocation_is_immediate(library):
    a = register(library, "a")
    b = register(library, "b")
    ref = library.resolve(GUILD, YT)
    ingest = service(library)
    assert await ingest.playable(GUILD, [ref]) == [ref]
    for track in (a, b):
        config = mapping(library, {YT: track.id})
        assert await ingest.playable(GUILD, [ref]) == [replace(ref, path=track.path)]
    config.unlink()
    assert await ingest.playable(GUILD, [ref]) == [ref]
    assert library.resolve(GUILD, YT) == ref


async def test_invalid_catalog_entries_do_not_shadow_valid_siblings(library):
    audio = register(library)
    one = library.resolve(GUILD, YT)
    two = library.resolve(GUILD, BV)
    mapping(library, {"invalid": audio.id, YT: "invalid", BV: audio.id})
    assert await service(library).playable(GUILD, [one, two]) == [
        one,
        replace(two, path=audio.path),
    ]


async def test_lookup_checks_guild_in_both_catalog_and_library(library):
    a = register(library)
    b = register(library, guild=OTHER)
    one = library.resolve(GUILD, YT)
    two = library.resolve(OTHER, YT)
    ingest = service(library)
    mapping(library, {YT: a.id}, OTHER)
    assert await ingest.playable(GUILD, [one]) == [one]
    assert await ingest.playable(OTHER, [two]) == [two]
    mapping(library, {YT: a.id})
    mapping(library, {YT: b.id}, OTHER)
    assert await asyncio.gather(ingest.playable(GUILD, [one]), ingest.playable(OTHER, [two])) == [
        [replace(one, path=a.path)],
        [replace(two, path=b.path)],
    ]


@pytest.mark.parametrize("payload", ["{", "[]", "null", '"not a mapping"', '{"url":'])
async def test_malformed_catalog_does_not_interrupt_local_tracks(library, payload):
    bound = register(library, url=SP)
    ref = library.resolve(GUILD, YT)
    mapping(library, {}).write_text(payload, encoding="utf-8")
    assert await service(library).playable(GUILD, [bound, ref]) == [bound, ref]


@pytest.mark.parametrize("value", [True, False, 0, -1, 2**64, 123456, 1.0, "1", None, {"id": 1}, [1]])
async def test_catalog_requires_a_valid_integer_library_id(library, value):
    local = register(library)
    assert local.id == 1
    ref = library.resolve(GUILD, YT)
    mapping(library, {YT: value})
    assert await service(library).playable(GUILD, [ref, local]) == [ref, local]


@pytest.mark.parametrize("kind", ["catalog", "folder", "missing", "audio_link", "unbound"])
async def test_catalog_and_audio_must_be_regular_and_bound(library, kind):
    audio = register(library)
    ref = library.resolve(GUILD, YT)
    target = library.resolve(GUILD, SP) if kind == "unbound" else audio
    config = mapping(library, {YT: target.id})
    if kind == "catalog":
        source = config.rename(config.with_suffix(".other"))
        config.symlink_to(source)
    elif kind == "folder":
        folder = config.parent
        renamed = folder.rename(folder.with_name("redirect"))
        folder.symlink_to(renamed, target_is_directory=True)
    elif kind == "missing":
        audio.path.unlink()
    elif kind == "audio_link":
        alternate = audio.path.rename(audio.path.with_suffix(".other"))
        audio.path.symlink_to(alternate)
    assert await service(library).playable(GUILD, [ref]) == [ref]


async def test_override_sees_only_one_request_per_reference_and_preserves_explicit_bindings(library):
    audio = register(library)
    bound = register(library, "preferred", url="https://youtu.be/abcdefghijk")
    ref = library.resolve(GUILD, YT)
    resolve = AsyncMock(return_value=LibraryMatch(GUILD, audio.id))
    mapping(library, {bound.url: audio.id})
    fetched = await service(library, resolve).playable(GUILD, [bound, ref, audio, ref])
    matched = replace(ref, path=audio.path)
    assert fetched == [bound, matched, audio, matched]
    resolve.assert_awaited_once()
    request = resolve.await_args.args[0]
    assert isinstance(request, AudioRequest)
    assert request.guild_id == GUILD and request.ref == parse_reference(YT)


@pytest.mark.parametrize(
    "mode", ["guild", "foreign", "raw_path", "raw_url", "boolean", "missing", "timeout", "error"]
)
async def test_untrusted_provider_results_do_not_escape_the_authorized_library_or_break_batch(
    library, mode
):
    local = register(library)
    other = register(library, guild=OTHER)
    youtube = library.resolve(GUILD, YT)
    spotify = library.resolve(GUILD, SP)
    mapping(library, {SP: local.id})

    async def resolve(request, catalog):
        if mode == "timeout":
            raise TimeoutError
        if mode == "error":
            raise RuntimeError("provider failed")
        return {
            "guild": lambda: LibraryMatch(OTHER, local.id),
            "foreign": lambda: LibraryMatch(GUILD, other.id),
            "raw_path": lambda: local.path,
            "raw_url": lambda: "https://example.invalid/sample",
            "boolean": lambda: LibraryMatch(GUILD, True),
            "missing": lambda: None,
        }[mode]()

    assert await service(library, resolve).playable(GUILD, [youtube, spotify, local]) == [
        youtube,
        replace(spotify, path=local.path),
        local,
    ]


async def test_cancelling_batch_propagates_to_provider(library):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def resolve(request, catalog):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    ref = library.resolve(GUILD, YT)
    task = asyncio.create_task(service(library, resolve).playable(GUILD, [ref]))
    async with asyncio.timeout(2):
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await stopped.wait()


async def test_lookup_deadline_cancels_slow_provider_and_keeps_fast_matches(library, monkeypatch):
    monkeypatch.setattr("musicbot.resolution.LOOKUP_SECONDS", 0.05)
    cancelled = asyncio.Event()

    async def resolve(request, catalog):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    audio = register(library)
    slow = library.resolve(GUILD, YT)
    fast = library.resolve(GUILD, SP)
    mapping(library, {SP: audio.id})
    async with asyncio.timeout(2):
        result = await service(library, resolve).playable(GUILD, [slow, fast, audio])
    assert cancelled.is_set()
    assert result == [slow, replace(fast, path=audio.path), audio]


async def test_explicit_binding_during_lookup_wins_over_late_match(library):
    audio = register(library)
    ref = library.resolve(GUILD, YT)
    started, release = asyncio.Event(), asyncio.Event()

    async def resolve(request, catalog):
        started.set()
        await release.wait()
        return LibraryMatch(GUILD, audio.id)

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(service(library, resolve).playable(GUILD, [ref, ref]))
        await started.wait()
        bound = register(library, "preferred", url=YT)
        release.set()
    assert pending.result() == [bound, bound]


async def test_foreign_bound_track_cannot_supply_audio_even_with_a_local_mapping(library):
    foreign = register(library, guild=OTHER, url=YT)
    local = register(library)
    mapping(library, {YT: local.id})
    tracks = await service(library).playable(GUILD, [foreign, local])
    assert tracks == [replace(foreign, path=None), local]


async def test_reusing_a_playable_result_rechecks_mapping_and_revocation(library):
    first = register(library, "first")
    second = register(library, "second")
    ref = library.resolve(GUILD, YT)
    ingest = service(library)
    mapping(library, {YT: first.id})
    previous = await ingest.playable(GUILD, [ref])
    assert previous == [replace(ref, path=first.path)]
    config = mapping(library, {YT: second.id})
    updated = await ingest.playable(GUILD, previous)
    assert updated == [replace(ref, path=second.path)]
    config.unlink()
    assert await ingest.playable(GUILD, updated) == [ref]


async def test_broken_metadata_provider_does_not_block_authorized_match(library):
    class BrokenTitle(YouTubeProvider):
        def title_request(self, ref):
            raise RuntimeError("metadata unavailable")

    track = register(library)
    mapping(library, {YT: track.id})
    ingest = Ingest(
        Settings(library.root, fetch_platform=False),
        library,
        Mock(spec=[]),
        providers=ProviderRegistry([BrokenTitle()]),
    )
    assert (await ingest.reference(GUILD, YT)).path == track.path


async def test_broken_link_parser_does_not_break_other_catalog_rows(library):
    class BrokenParser(YouTubeProvider):
        def parse(self, url, params):
            raise RuntimeError("unsupported format")

    audio = register(library)
    mapping(library, {YT: audio.id, SP: audio.id})
    refs = [library.resolve(GUILD, url) for url in (YT, SP)]
    providers = ProviderRegistry([BrokenParser(), DEFAULT_PROVIDERS.get("spotify")])
    ingest = Ingest(
        Settings(library.root, fetch_platform=False), library, Mock(spec=[]), providers=providers
    )
    assert await ingest.playable(GUILD, refs) == [refs[0], replace(refs[1], path=audio.path)]
