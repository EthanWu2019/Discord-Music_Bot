"""Offline clipboard input checks. No HTTP lookup or audio preparation."""

import pytest

from musicbot.library import Library, normalize_url
from musicbot.providers import parse_reference
from musicbot.providers.registry import looks_like_link

BV = "https://www.bilibili.com/video/BV1ZFStzSEUs"
YT = "https://www.youtube.com/watch?v=a_12-bCDEfg"
SHARE = f"【What do you think？】 {BV}/?share_source=copy_web&vd_source=example"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (SHARE, BV),
        (f"【歌手【现场】】\n<{BV}/?share_source=copy_web&p=2>", BV + "?p=2"),
        (f"【标题】{BV}?p=1", BV),
        ("www.youtube.com/watch?v=a_12-bCDEfg&list=abc&index=2&t=60s", YT),
        ("<youtube.com/watch?list=abc&v=a_12-bCDEfg&start=60#time>", YT),
        ("https://www.youtube.com/watch?index=3&v=a_12-bCDEfg&pp=example", YT),
        ("https://music.youtube.com/watch?v=a_12-bCDEfg&list=abc", YT),
        ("youtu.be/a_12-bCDEfg?si=test", YT),
        ("www.youtube.com/shorts/a_12-bCDEfg?feature=share", YT),
    ],
)
def test_clipboard_input_reuses_the_canonical_reference(text, expected):
    assert looks_like_link(text)
    assert parse_reference(text) == parse_reference(expected)
    assert normalize_url(text) == normalize_url(expected)


def test_shares_address_bar_links_and_playlist_entries_use_the_same_ids(tmp_path):
    library = Library(tmp_path)
    try:
        library.create(17, "mix", 1)
        first = library.resolve(17, SHARE)
        second = library.resolve(17, YT.removeprefix("https://") + "&t=120")
        assert "What do you think" not in first.title
        assert first.url == BV
        for track in (first, second):
            library.add(17, "mix", track.id)
        assert library.tracks(17, "mix") == [
            library.resolve(17, BV),
            library.resolve(17, "https://youtu.be/a_12-bCDEfg?si=sample"),
        ]
        assert len(library.search(17, "")) == 2
    finally:
        library.close()


@pytest.mark.parametrize(
    "text",
    [
        f"标题 {BV}",
        f"【标题】{YT}",
        f"【{YT}】 {BV}",
        f"【标题】 {BV} {YT}",
        f"【标题】 {BV} 附言",
        f"【标题】 {BV}?p=1&p=2",
        f"【标题】 {BV}?next={YT}",
        f"【标题】 {BV.replace('bilibili.com', 'bilibili.com.evil.test')}",
        "www.youtube.com.evil.test/watch?v=a_12-bCDEfg",
        "youtube.com@evil.test/watch?v=a_12-bCDEfg",
        "www.youtube.com:443/watch?v=a_12-bCDEfg",
        "www.youtube.com/playlist?list=abc",
        "www.youtube.com/watch?v=a_12-bCDEfg&v=abcdefghijk",
        "youtu.be/a_12-bCDEfg?v=abcdefghijk",
        "youtube.com/shorts/a_12-bCDEfg?v=abcdefghijk",
        "https://example.invalid/track",
        "https:/www.youtube.com/watch?v=a_12-bCDEfg",
        "ftp://youtu.be/a_12-bCDEfg",
        "<" + YT,
        YT + ">",
    ],
)
def test_bad_or_ambiguous_links_cannot_be_sent_as_song_names(text):
    assert looks_like_link(text)
    with pytest.raises(ValueError):
        parse_reference(text)


@pytest.mark.parametrize(
    "text", ["What do you think？", "【现场】天黑黑", "AC/DC", "Mr. Brightside", "P.Y.T."]
)
def test_song_titles_are_not_links(text):
    assert not looks_like_link(text)
