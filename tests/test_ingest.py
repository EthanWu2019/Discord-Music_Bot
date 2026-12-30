"""Offline Discord attachment, metadata, and real local ingest integration tests."""

import io
import json
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import aiohttp
import pytest

from musicbot import ingest
from musicbot.audio import MAX_INPUT_BYTES, BufferedOpusSource
from musicbot.config import Settings
from musicbot.ingest import Ingest, fetch_attachment, metadata_title
from musicbot.library import Library

CDN = "https://cdn.discordapp.com/attachments/101/202/test.wav?ex=sample"
YT = "https://youtu.be/abcdefghijk?si=sample"
SC = "https://soundcloud.com/artist/recording"


class Response:
    """Expose the streaming API only. Reading the whole response must not be required."""

    def __init__(self, *chunks, status=200, content_type="application/json"):
        self.status, self.content_type = status, content_type
        self.content = self
        self.chunks = chunks
        self.block_size = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def iter_chunked(self, size):
        self.block_size = size
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            for start in range(0, len(chunk), size):
                yield chunk[start : start + size]


def session(*responses):
    return SimpleNamespace(get=Mock(side_effect=list(responses)))


def attachment(size, url=CDN):
    return SimpleNamespace(id=202, size=size, url=url, filename="test.wav")


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest.shutil, "disk_usage", lambda _: SimpleNamespace(free=10 * 1024**3))
    lib = Library(tmp_path)
    try:
        yield lib
    finally:
        lib.close()


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid/test.wav",
        CDN.replace("https:", "http:"),
        CDN.replace(".com/", ".com.example.invalid/"),
        CDN.replace(".com/", ".com@example.invalid/"),
        CDN.replace("202/", "203/"),
        CDN.replace("/attachments/", "/not-attachments/"),
        CDN.replace("test.wav", "test/data.wav"),
    ],
)
async def test_reject_forged_attachments_without_network(tmp_path, url):
    http = session()
    with pytest.raises(ValueError):
        await fetch_attachment(http, attachment(3, url), tmp_path / "out")
    http.get.assert_not_called()
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("size", [-1, 0, MAX_INPUT_BYTES + 1])
async def test_invalid_declared_size_never_starts_download(tmp_path, size):
    http = session()
    with pytest.raises(ValueError):
        await fetch_attachment(http, attachment(size), tmp_path / "out")
    http.get.assert_not_called()


async def test_chunked_retry_starts_from_zero(tmp_path, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(ingest.asyncio, "sleep", sleep)
    dest = tmp_path / "out"
    url = CDN.replace("/attachments/", "/ephemeral-attachments/")
    payload = b"y" * 100_000 + b"abc"
    success = Response(payload[:50_000], payload[50_000:])
    http = session(Response(status=429), Response(b"first", aiohttp.ClientPayloadError()), success)
    await fetch_attachment(http, attachment(len(payload), url), dest)
    assert dest.read_bytes() == payload
    assert http.get.call_args_list == [call(url, allow_redirects=False)] * 3
    assert sleep.await_args_list == [call(1), call(2)]
    assert success.block_size == 65536


async def test_partial_download_and_gateway_failure_have_bounded_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest.asyncio, "sleep", AsyncMock())
    http = session(Response(b"x"), Response(status=503), Response(b"xy"))
    with pytest.raises(ValueError, match="重试"):
        await fetch_attachment(http, attachment(3), tmp_path / "out")
    assert http.get.call_count == 3


@pytest.mark.parametrize("status", [301, 302, 307, 403, 404])
async def test_no_redirect_or_retry_on_permanent_failure(tmp_path, status):
    response = Response(b"abc", status=status)
    http = session(response)
    with pytest.raises(ValueError):
        await fetch_attachment(http, attachment(3), tmp_path / "out")
    http.get.assert_called_once_with(CDN, allow_redirects=False)
    assert response.block_size is None


async def test_oversized_stream_fails_before_writing_extra_chunk(tmp_path):
    dest = tmp_path / "out"
    http = session(Response(b"ab", b"cd"))
    with pytest.raises(ValueError, match="大小"):
        await fetch_attachment(http, attachment(3), dest)
    assert dest.read_bytes() == b"ab"


@pytest.mark.parametrize(
    ("url", "endpoint", "params"),
    [
        (
            YT,
            "https://www.youtube.com/oembed",
            {"url": "https://www.youtube.com/watch?v=abcdefghijk", "format": "json"},
        ),
        (SC, "https://soundcloud.com/oembed", {"url": SC, "format": "json"}),
        (
            "https://open.spotify.com/track/" + "a" * 22,
            "https://open.spotify.com/oembed",
            {"url": "https://open.spotify.com/track/" + "a" * 22, "format": "json"},
        ),
        (
            "https://www.bilibili.com/video/BV1234567890",
            "https://api.bilibili.com/x/web-interface/view",
            {"bvid": "BV1234567890"},
        ),
        (
            "https://www.bilibili.com/video/av987",
            "https://api.bilibili.com/x/web-interface/view",
            {"aid": "987"},
        ),
    ],
)
async def test_metadata_uses_fixed_json_endpoints_and_only_title(url, endpoint, params):
    body = {"title": "  test \n title   ", "html": '<iframe src="https://example.invalid/"></iframe>'}
    if "bilibili" in endpoint:
        body = {"data": body}
    raw = json.dumps(body).encode()
    response = Response(raw[:5], raw[5:])
    http = session(response)
    assert await metadata_title(http, url) == "test title"
    http.get.assert_called_once_with(
        endpoint, params=params, allow_redirects=False, headers={"Accept": "application/json"}
    )
    assert response.block_size == 8192


@pytest.mark.parametrize("url", ["https://b23.tv/test123", "https://on.soundcloud.com/test123"])
async def test_short_links_do_not_resolve_redirects(url):
    http = session()
    assert await metadata_title(http, url) is None
    http.get.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        Response(b'{"title":"text"}', content_type="text/html"),
        Response(b'{"title":"redirect"}', status=302),
        Response(b'{"title":"too big"}', b" " * 65536),
        Response(b"{garbage"),
        Response(b'{"title":[]}'),
        Response(b'{"title":"   "}'),
        Response(aiohttp.ServerTimeoutError()),
    ],
)
async def test_invalid_metadata_is_nonfatal(response):
    http = session(response)
    assert await metadata_title(http, SC) is None
    assert http.get.call_args.kwargs["allow_redirects"] is False


def clip(frames):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(frames * 2))
    return stream.getvalue()


async def test_placeholder_binding_and_conflicts_clean_unclaimed_files(tmp_path, library):
    first, alternate = clip(12_000), clip(18_000)
    http = session(
        Response(b'{"title":"Reference"}'),
        Response(first),
        Response(alternate),
        Response(alternate),
        Response(alternate),
    )
    service = Ingest(Settings(root=tmp_path, fetch_platform=False), library, http)
    ref = await service.reference(7, YT)
    assert ref.path is None and ref.title == "Reference"
    library.create(7, "shared", 1)
    library.add(7, "shared", ref.id)
    track = await service.upload(7, attachment(len(first)), "User title", YT)
    assert track.id == ref.id and track.title == "User title" and track.path.is_file()
    assert library.tracks(7, "shared") == [track]
    assert await service.reference(7, YT) == track

    # Conflicting new files must disappear, but an existing alias must survive.
    incoming = attachment(len(alternate))
    with pytest.raises(ValueError, match="绑定"):
        await service.upload(7, incoming, None, YT)
    assert list(track.path.parent.iterdir()) == [track.path]
    alias = await service.upload(7, incoming, None, SC)
    assert alias.title == "test" and alias.path != track.path
    with pytest.raises(ValueError, match="绑定"):
        await service.upload(7, incoming, None, YT)
    assert {p for p in track.path.parent.iterdir()} == {track.path, alias.path}
    assert library.resolve(7, YT) == track and library.resolve(7, SC) == alias
    assert not list(tmp_path.glob("input-*"))
    assert library.search(8, "") == []


async def test_disabled_metadata_and_low_disk_do_not_make_requests(tmp_path, library, monkeypatch):
    http = session()
    service = Ingest(Settings(root=tmp_path, metadata=False, fetch_platform=False), library, http)
    ref = await service.reference(2, YT)
    assert ref.path is None and ref.platform == "YouTube"
    monkeypatch.setattr(ingest.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(ValueError, match="空间"):
        await service.upload(2, attachment(10), None, None)
    http.get.assert_not_called()


async def test_soundcheck_is_short_reusable_and_separate_from_library(tmp_path, library):
    http = session()
    service = Ingest(Settings(root=tmp_path, fetch_platform=False), library, http)
    track = await service.soundcheck(5)
    assert track.id == 0 and track.url is None
    assert track.path.parent == tmp_path.resolve() / "soundcheck" / "audio" / "5"
    assert (await service.soundcheck(5)).path == track.path
    assert library.search(5, "") == []
    source = BufferedOpusSource(track.path, buffer_seconds=8)
    try:
        assert len(list(iter(source.read, b""))) == 351  # 7 s at 50 Hz plus encoder padding
    finally:
        source.cleanup()
    http.get.assert_not_called()
