"""Spotify metadata contracts with a local, chunked HTTP stand-in."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import aiohttp
import pytest

from musicbot import spotify_search
from musicbot.config import Settings
from musicbot.spotify_search import SearchUnavailable, Song, SpotifySearch

ID = "aB" * 11
TRACK = {"id": ID, "name": "  Test\n Song ", "artists": [{"name": " A "}, {"name": "B"}]}
EMPTY = {"tracks": {"items": []}}


@asynccontextmanager
async def response(body=None, *, status=200, mime="application/json", retry="2"):
    async def chunks(size):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        for start in range(0, len(data), size):
            yield data[start : start + size]

    await asyncio.sleep(0)  # Let concurrent callers compete for token refresh.
    yield SimpleNamespace(
        status=status,
        content_type=mime,
        content=SimpleNamespace(iter_chunked=chunks),
        headers={"Retry-After": retry, "Location": "https://example.invalid/private"},
    )


def token(value="mock-bearer"):
    return response({"access_token": value, "expires_in": 3600})


@pytest.fixture
def http():
    return SimpleNamespace(
        post=Mock(side_effect=lambda *a, **kw: token()),
        get=Mock(side_effect=lambda *a, **kw: response(EMPTY)),
    )


@pytest.fixture
def search(tmp_path, http):
    settings = Settings(
        tmp_path, spotify_client_id="test-app", spotify_client_secret="test-secret", spotify_market="CA"
    )
    return SpotifySearch(settings, http)


def test_private_settings(tmp_path):
    file = tmp_path / "fake.env"
    file.write_text("SPOTIFY_CLIENT_ID=test-app\nSPOTIFY_CLIENT_SECRET=unused\nSPOTIFY_MARKET=ca\n")
    with patch.dict(
        os.environ, {"MUSIC_ENV_FILE": str(file), "SPOTIFY_CLIENT_SECRET": "test-secret"}, clear=True
    ):
        settings = Settings.load()
        assert settings.spotify_market == "CA"
        assert settings.spotify_client_secret == "test-secret"
        assert "test-app" not in repr(settings) and "test-secret" not in repr(settings)
        assert "SPOTIFY_CLIENT_SECRET" not in os.environ
        os.environ["SPOTIFY_MARKET"] = "bad"
        with pytest.raises(ValueError, match="SPOTIFY_MARKET"):
            Settings.load()


async def test_missing_credentials_do_not_make_requests(tmp_path, http):
    search = SpotifySearch(Settings(tmp_path, spotify_client_id="test-app"), http)
    assert not search.configured
    with pytest.raises(SearchUnavailable, match="配置"):
        await search.first("demo")
    http.post.assert_not_called()
    http.get.assert_not_called()


async def test_first_valid_track_uses_only_its_id_and_metadata(search, http):
    invalid = [{"id": "../other"}, {"type": "album"}, {"is_local": True}, {"is_playable": False}]
    items = [TRACK | fields for fields in invalid] + [
        TRACK | {"external_urls": {"spotify": "untrusted"}}
    ]
    http.get.side_effect = [response({"tracks": {"items": items}})]
    query = "示例 & artist"
    assert await search.first(query) == Song(f"https://open.spotify.com/track/{ID}", "Test Song — A, B")
    http.post.assert_called_once_with(
        "https://accounts.spotify.com/api/token",
        headers={"Authorization": aiohttp.encode_basic_auth("test-app", "test-secret")},
        data={"grant_type": "client_credentials"},
        allow_redirects=False,
    )
    http.get.assert_called_once_with(
        "https://api.spotify.com/v1/search",
        params={"q": query, "type": "track", "market": "CA", "limit": "5"},
        headers={"Authorization": "Bearer mock-bearer"},
        allow_redirects=False,
    )


async def test_concurrent_queries_share_one_token_until_refresh(search, http, monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr(spotify_search, "time", SimpleNamespace(monotonic=clock))
    for count in (1, 2):
        assert await asyncio.gather(*(search.first(str(i)) for i in range(5))) == [None] * 5
        assert http.post.call_count == count
        clock.return_value += 3601
    assert http.get.call_count == 10


@pytest.mark.parametrize("second_status", [200, 401])
async def test_unauthorized_refreshes_only_once(search, http, second_status):
    http.post.side_effect = [token("first"), token("second")]
    http.get.side_effect = [response(status=401), response(EMPTY, status=second_status)]
    if second_status == 401:
        with pytest.raises(SearchUnavailable):
            await search.first("test")
    else:
        assert await search.first("test") is None
    assert http.post.call_count == 2
    assert [c.kwargs["headers"]["Authorization"] for c in http.get.call_args_list] == [
        "Bearer first",
        "Bearer second",
    ]


@pytest.mark.parametrize("endpoint", ["post", "get"])
async def test_rate_limit_suppresses_requests_until_expiry(search, http, monkeypatch, endpoint):
    clock = Mock(return_value=20)
    monkeypatch.setattr(spotify_search, "time", SimpleNamespace(monotonic=clock))
    getattr(http, endpoint).side_effect = [
        response(status=429),
        token() if endpoint == "post" else response(EMPTY),
    ]
    for _ in range(2):
        with pytest.raises(SearchUnavailable, match="请求过多"):
            await search.first("test")
    assert getattr(http, endpoint).call_count == 1
    clock.return_value += 2
    assert await search.first("test") is None


@pytest.mark.parametrize(
    ("endpoint", "failure"),
    [
        ("post", response(status=302)),
        ("post", response({"access_token": "internal", "expires_in": True})),
        ("post", response(b" " * 16384 + b"{}")),
        ("get", response(status=307)),
        ("get", response(EMPTY, mime="text/html")),
        ("get", response(b" " * 262144 + json.dumps(EMPTY).encode())),
        ("get", response(b"{internal")),
        ("get", response({"tracks": {"items": "internal"}})),
        ("get", aiohttp.ClientError("internal")),
        ("get", TimeoutError("internal")),
    ],
)
async def test_failures_never_forward_private_details(search, http, endpoint, failure, caplog):
    getattr(http, endpoint).side_effect = [failure]
    with pytest.raises(SearchUnavailable, match="暂时不可用") as exc:
        await search.first("private query")
    assert http.post.call_count == 1 and http.get.call_count == int(endpoint == "get")
    for value in ("internal", "test-secret", "mock-bearer", "private query", "example.invalid"):
        assert value not in str(exc.value) + caplog.text
