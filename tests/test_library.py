from pathlib import Path

import pytest

from musicbot.library import Library, normalize_url

YT = "https://www.youtube.com/watch?v=a_12-bCDEfg"
SP = "https://open.spotify.com/track/abcdefghijklmnopqrstuv"
BV = "https://www.bilibili.com/video/BV1234abcdEF"
SC = "https://soundcloud.com/test-artist/test-title"


@pytest.fixture
def lib(tmp_path):
    library = Library(tmp_path)
    yield library
    library.close()


def audio(lib: Library, guild: int, filename: str = "test.opus") -> Path:
    folder = lib.root / "audio" / str(guild)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / filename
    path.touch()
    return path


@pytest.mark.parametrize(
    "url,platform,canonical",
    [
        ("https://youtu.be/a_12-bCDEfg?si=abc", "YouTube", YT),
        ("https://music.youtube.com/watch?list=test&v=a_12-bCDEfg&t=60", "YouTube", YT),
        ("<https://www.youtube.com/shorts/a_12-bCDEfg>", "YouTube", YT),
        ("https://m.youtube.com/watch?v=a_12-bCDEfg#abc", "YouTube", YT),
        ("http://open.spotify.com/intl-zh/track/abcdefghijklmnopqrstuv?si=xyz", "Spotify", SP),
        ("https://m.bilibili.com/video/BV1234abcdEF/?p=1&spm_id_from=123", "B站", BV),
        (BV + "/?p=2&spm_id_from=654", "B站", BV + "?p=2"),
        ("http://bilibili.com/video/av1234", "B站", "https://www.bilibili.com/video/av1234"),
        ("http://b23.tv/abcd?share_source=test", "B站", "https://b23.tv/abcd"),
        ("https://m.soundcloud.com/Test-Artist/test-title?si=abc", "SoundCloud", SC),
        ("https://on.soundcloud.com/abc?si=xyz", "SoundCloud", "https://on.soundcloud.com/abc"),
    ],
)
def test_normalization_is_offline_and_idempotent(url, platform, canonical):
    assert normalize_url(url)[:2] == (platform, canonical)
    assert normalize_url(canonical)[:2] == (platform, canonical)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com.evil.test/watch?v=a_12-bCDEfg",
        "https://youtube.com@evil.test/watch?v=a_12-bCDEfg",
        "https://user@youtube.com/watch?v=a_12-bCDEfg",
        "https://youtube.com:443/watch?v=a_12-bCDEfg",
        "https://you\ntube.com/watch?v=a_12-bCDEfg",
        "file:///tmp/example.opus",
        "ftp://youtu.be/a_12-bCDEfg",
        "https://youtu.be/not-a-song-id",
        "https://youtu.be/a_12-bCDEfg/abc",
        "https://www.youtube.com/playlist?list=abc",
        YT + "&v=secondvideo",
        "https://open.spotify.com/playlist/abcdefghijklmnopqrstuv",
        "https://bilibili.com/video/BV123",
        BV + "?p=0",
        "https://soundcloud.com/test-artist/sets",
        "https://soundcloud.com/search/sounds",
        SC + "?secret_token=example",
        "https://[invalid",
    ],
)
def test_reject_invalid_link(lib, url):
    with pytest.raises(ValueError):
        lib.resolve(1, url)
    assert not lib.search(1, "")


def test_mixed_playlist_and_late_binding_persist(lib):
    lib.create(1, "Night   Mix", owner=100)
    refs = [lib.resolve(1, source) for source in (YT, SP, BV, SC)]
    for position, track in enumerate(refs, start=1):
        assert track.path is None
        assert lib.add(1, "night Mix", track.id) == position
    assert lib.playlists(1) == [("Night Mix", 4)]
    assert lib.tracks(1, "NIGHT MIX") == refs
    yt = refs[0]
    assert lib.set_reference_title(1, yt.id, "Sample Title").title == "Sample Title"
    path = audio(lib, 1)
    linked = lib.register(1, "My upload", path, "https://youtu.be/a_12-bCDEfg")
    assert (linked.id, linked.path, linked.url) == (yt.id, path, YT)
    assert lib.set_reference_title(1, yt.id, "Late title") == linked
    assert lib.resolve(1, YT) == linked
    assert lib.resolve(1, f"#{yt.id}") == linked
    lib.close()
    reopened = Library(lib.root)
    try:
        assert reopened.tracks(1, "Night Mix") == [linked, *refs[1:]]
    finally:
        reopened.close()


def test_same_file_aliases_and_no_overwrites(lib):
    first = audio(lib, 1)
    other = audio(lib, 1, "different.opus")
    track = lib.register(1, "My upload", first, SP)
    alias = lib.register(1, "Second alias", first, SC)
    local = lib.register(1, "Local", first)
    assert lib.register(1, "Changed", first) == local
    assert lib.register(1, "Renamed", first, SP) == track
    assert len({track.id, alias.id, local.id}) == 3
    with pytest.raises(ValueError, match="覆盖"):
        lib.register(1, "Can't replace", other, SP)
    assert lib.resolve(1, SP) == track
    assert lib.uses_path(1, first)
    assert not lib.uses_path(1, other)
    assert not lib.uses_path(2, first)
    first.unlink()
    assert lib.resolve(1, SP).path is None
    assert lib.uses_path(1, first)
    with pytest.raises(ValueError, match="覆盖"):
        lib.register(1, "Can't replace", other, SP)


def test_guild_isolation(lib):
    file = audio(lib, 1)
    track = lib.register(1, "Guild one", file, YT)
    lib.create(1, "Songs", 100)
    lib.create(2, "Songs", 200)
    lib.add(1, "Songs", track.id)
    with pytest.raises(ValueError):
        lib.resolve(2, f"#{track.id}")
    with pytest.raises(ValueError):
        lib.set_reference_title(2, track.id, "spoof")
    with pytest.raises(ValueError):
        lib.register(2, "Spoof", file)
    with pytest.raises(ValueError):
        lib.add(2, "Songs", track.id)
    assert not lib.search(2, "")
    assert lib.resolve(2, YT).path is None
    assert lib.tracks(2, "Songs") == []
    lib.delete(2, "Songs", 200)
    assert lib.tracks(1, "Songs") == [track]


def test_playlist_owner_and_administrator(lib):
    lib.create(1, "Mix", 10)
    with pytest.raises(ValueError, match="同名"):
        lib.create(1, "mix", 11)
    a, b = lib.resolve(1, YT), lib.resolve(1, SC)
    for track in (a, b, a):
        lib.add(1, "Mix", track.id)
    for pos in [0, -1, 4, 2**64]:
        with pytest.raises(ValueError):
            lib.remove(1, "Mix", pos, 10)
    with pytest.raises(ValueError, match="管理员"):
        lib.remove(1, "Mix", 1, 11)
    with pytest.raises(ValueError, match="管理员"):
        lib.delete(1, "Mix", 11)
    assert lib.tracks(1, "Mix") == [a, b, a]
    lib.remove(1, "Mix", 1, 10)
    assert lib.tracks(1, "Mix") == [b, a]
    lib.remove(1, "Mix", 2, 11, manage=True)
    assert lib.tracks(1, "Mix") == [b]
    assert lib.add(1, "Mix", a.id) == 2
    lib.delete(1, "Mix", 11, manage=True)
    assert lib.playlists(1) == []
    lib.create(1, "Mix", 10)
    assert lib.tracks(1, "Mix") == []
    assert lib.resolve(1, YT) == a


def test_search_is_literal_and_exact_title_wins(lib):
    a = lib.register(1, "Straße", audio(lib, 1, "one.opus"))
    b = lib.register(1, "Straße 100%_real", audio(lib, 1, "two.opus"))
    assert lib.search(1, "%_") == [b]
    assert lib.search(1, "", limit=1) == [b]
    assert lib.resolve(1, "STRASSE") == a
    assert lib.resolve(1, "real") == b
    for query in ("", "#999", "#0", "#99999999999999999999", "missing", "Stra"):
        with pytest.raises(ValueError):
            lib.resolve(1, query)
    lib.register(1, "Straße", audio(lib, 1, "three.opus"))
    with pytest.raises(ValueError, match="多首"):
        lib.resolve(1, "Straße")


def test_missing_files_outside_paths_and_symlinks(lib):
    file = audio(lib, 1)
    wrong = audio(lib, 1, "not.opus.txt")
    link = file.with_name("link.opus")
    link.symlink_to(file)
    alias_folder = lib.root / "audio" / "2"
    alias_folder.symlink_to(file.parent, target_is_directory=True)
    for path in [wrong, link, file.with_name("missing.opus")]:
        with pytest.raises(ValueError):
            lib.register(1, "Bad file", path)
    with pytest.raises(ValueError):
        lib.register(2, "Wrong server", alias_folder / file.name)
    track = lib.register(1, "Original", file)
    file.unlink()
    file.symlink_to(wrong)
    assert lib.resolve(1, f"#{track.id}").path is None
