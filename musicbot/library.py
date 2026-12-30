"""Guild-scoped media and playlists. Provider URLs are identifiers, never streams."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


@dataclass(frozen=True)
class Track:
    id: int
    title: str
    platform: str
    url: str | None
    path: Path | None


_BAD_URL = "请提供 B站、Spotify、YouTube 或 SoundCloud 的单曲链接。"
_YOUTUBE = {"www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com"}
_SOUNDCLOUD = {"www.soundcloud.com", "soundcloud.com", "m.soundcloud.com"}


def _single(params: dict[str, list[str]], key: str, default: str = "") -> str:
    values = params.get(key, [default])
    if len(values) != 1:
        raise ValueError(_BAD_URL)
    return values[0]


def normalize_url(url: str) -> tuple[str, str, str]:
    """Return platform, canonical URL and fallback title without making requests."""
    url = url.strip().removeprefix("<").removesuffix(">")
    if len(url) > 2048 or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        raise ValueError(_BAD_URL)
    try:
        parsed = urlsplit(url)
        params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=64)
    except ValueError:
        raise ValueError(_BAD_URL) from None
    # Matching the entire authority also rejects credentials, ports and lookalike hosts.
    host, path = parsed.netloc.lower(), parsed.path.removesuffix("/")
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(_BAD_URL)

    if host in _YOUTUBE or host == "youtu.be":
        if host == "youtu.be":
            video = path.removeprefix("/")
        elif path == "/watch":
            video = _single(params, "v")
        elif m := re.fullmatch(r"/(?:shorts|embed|live)/([^/]+)", path):
            video = m[1]
        else:
            raise ValueError(_BAD_URL)
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
            return "YouTube", f"https://www.youtube.com/watch?v={video}", f"YouTube · {video}"

    if host == "open.spotify.com" and (
        m := re.fullmatch(r"/(?:intl-[a-zA-Z-]+/)?(?:embed/)?track/([A-Za-z0-9]{22})", path)
    ):
        return "Spotify", f"https://open.spotify.com/track/{m[1]}", f"Spotify · {m[1]}"

    if host in {"www.bilibili.com", "m.bilibili.com", "bilibili.com"} and (
        m := re.fullmatch(r"/video/(BV[A-Za-z0-9]{10}|av[1-9][0-9]{0,18})", path)
    ):
        page = _single(params, "p", "1")
        if not re.fullmatch(r"[1-9][0-9]{0,5}", page):
            raise ValueError(_BAD_URL)
        suffix = "" if page == "1" else f"?p={page}"
        return "B站", f"https://www.bilibili.com/video/{m[1]}{suffix}", f"B站 · {m[1]}{suffix}"

    if host in _SOUNDCLOUD:
        m = re.fullmatch(r"/([a-zA-Z0-9_-]{1,100})/([a-zA-Z0-9_-]{1,150})", path)
        if m and m[1].lower() not in {"discover", "charts", "search", "you", "stream", "tags"}:
            if m[2].lower() in {"sets", "reposts", "likes", "popular-tracks", "tracks", "albums"}:
                raise ValueError(_BAD_URL)
            if "secret_token" in params:
                raise ValueError("请使用公开的单曲链接，不要提交私密分享令牌。")
            return "SoundCloud", f"https://soundcloud.com{path.lower()}", m[2].replace("-", " ")

    # A short link stays a distinct key. Never follow a user-controlled redirect.
    if host in {"b23.tv", "on.soundcloud.com"} and re.fullmatch(r"/[A-Za-z0-9_-]{3,80}", path):
        source = "B站" if host == "b23.tv" else "SoundCloud"
        return source, f"https://{host}{path}", f"{source} · {path[1:]}"
    raise ValueError(_BAD_URL)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild INTEGER NOT NULL,
    title TEXT NOT NULL,
    platform TEXT NOT NULL,
    url TEXT,
    filename TEXT,
    UNIQUE (guild, id),
    UNIQUE (guild, url),
    CHECK (url IS NOT NULL OR filename IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS local_files ON tracks(guild, filename) WHERE url IS NULL;
CREATE TABLE IF NOT EXISTS playlists (
    guild INTEGER NOT NULL,
    name_key TEXT NOT NULL,
    name TEXT NOT NULL,
    owner INTEGER NOT NULL,
    PRIMARY KEY (guild, name_key)
);
CREATE TABLE IF NOT EXISTS playlist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild INTEGER NOT NULL,
    name_key TEXT NOT NULL,
    track_id INTEGER NOT NULL,
    FOREIGN KEY (guild, name_key) REFERENCES playlists(guild, name_key) ON DELETE CASCADE,
    FOREIGN KEY (guild, track_id) REFERENCES tracks(guild, id)
);
CREATE INDEX IF NOT EXISTS item_order ON playlist_items(guild, name_key, id);
"""


def _label(value: str, what: str, limit: int) -> str:
    value = unicodedata.normalize("NFC", " ".join(value.split()))
    if not value or len(value) > limit or "\x00" in value:
        raise ValueError(f"{what}应为 1 至 {limit} 个字符。")
    return value


class Library:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / "library.sqlite3", timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("fold", 1, str.casefold, deterministic=True)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def _write(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def _file(self, guild: int, path: Path) -> Path | None:
        folder = self.root / "audio" / str(guild)
        if (
            path.suffix != ".opus"
            or path.is_symlink()
            or not path.is_file()
            or path.parent.resolve() != folder
        ):
            return None
        return folder / path.name

    def _track(self, row: sqlite3.Row) -> Track:
        path = None
        if row["filename"]:
            guild = row["guild"]
            path = self._file(guild, self.root / "audio" / str(guild) / row["filename"])
        return Track(row["id"], row["title"], row["platform"], row["url"], path)

    def _get(self, guild: int, track_id: int) -> sqlite3.Row:
        if not 0 < track_id < 2**63:
            raise ValueError("本服务器找不到这首歌。")
        row = self.db.execute(
            "SELECT * FROM tracks WHERE guild=? AND id=?", (guild, track_id)
        ).fetchone()
        if row is None:
            raise ValueError("本服务器找不到这首歌。")
        return row

    def uses_path(self, guild: int, path: Path) -> bool:
        """Check all aliases before the upload layer discards an unclaimed file."""
        path = Path(path)
        if path.parent.resolve() != self.root / "audio" / str(guild):
            return False
        return (
            self.db.execute(
                "SELECT 1 FROM tracks WHERE guild=? AND filename=? LIMIT 1",
                (guild, path.name),
            ).fetchone()
            is not None
        )

    def set_reference_title(self, guild: int, track_id: int, title: str) -> Track:
        """A delayed metadata response must not replace a user's upload title."""
        with self._write():
            current = self._get(guild, track_id)
            if current["filename"] is not None:
                return self._track(current)
            self.db.execute(
                "UPDATE tracks SET title=? WHERE guild=? AND id=? AND filename IS NULL",
                (_label(title, "歌名", 160), guild, track_id),
            )
            return self._track(self._get(guild, track_id))

    def register(self, guild: int, title: str, path: Path, url: str | None = None) -> Track:
        title = _label(title, "歌名", 160)
        file = self._file(guild, Path(path))
        if file is None:
            raise ValueError("音频文件不存在或不属于本服务器。")
        platform = "本地"
        if url is not None:
            platform, url, _ = normalize_url(url)
        with self._write():
            if url:
                old = self.db.execute(
                    "SELECT * FROM tracks WHERE guild=? AND url=?", (guild, url)
                ).fetchone()
            else:
                old = self.db.execute(
                    "SELECT * FROM tracks WHERE guild=? AND url IS NULL AND filename=?",
                    (guild, file.name),
                ).fetchone()
            if old and old["filename"]:
                if old["filename"] != file.name:
                    raise ValueError("这个链接已绑定其他音频，不能覆盖。")
                return self._track(old)
            if old:
                # Keep the original ID so every playlist resolves the new file immediately.
                self.db.execute(
                    "UPDATE tracks SET title=?,filename=? WHERE guild=? AND id=?",
                    (title, file.name, guild, old["id"]),
                )
                return self._track(self._get(guild, old["id"]))
            row = self.db.execute(
                "INSERT INTO tracks(guild,title,platform,url,filename) VALUES (?,?,?,?,?) RETURNING *",
                (guild, title, platform, url, file.name),
            ).fetchone()
            return self._track(row)

    def resolve(self, guild: int, query: str) -> Track:
        query = query.strip()
        if re.fullmatch(r"#[0-9]+", query):
            if len(query) > 20:
                raise ValueError("无效的歌曲编号。")
            return self._track(self._get(guild, int(query[1:])))
        if "://" in query:
            platform, url, title = normalize_url(query)
            with self._write():
                self.db.execute(
                    "INSERT INTO tracks(guild,title,platform,url) VALUES (?,?,?,?) "
                    "ON CONFLICT(guild,url) DO NOTHING",
                    (guild, title, platform, url),
                )
                row = self.db.execute(
                    "SELECT * FROM tracks WHERE guild=? AND url=?", (guild, url)
                ).fetchone()
                return self._track(row)
        title = _label(query, "歌名", 160)
        hits = self.search(guild, title, 2)
        if not hits:
            raise ValueError("本服务器没有匹配的歌曲，请先上传音频或提供单曲链接。")
        if len(hits) > 1 and (
            hits[0].title.casefold() != title.casefold() or hits[1].title.casefold() == title.casefold()
        ):
            raise ValueError("匹配到多首歌，请用 #编号 选择。")
        return hits[0]

    def search(self, guild: int, query: str, limit: int = 20) -> list[Track]:
        term = unicodedata.normalize("NFC", query.strip()).casefold()
        rows = self.db.execute(
            "SELECT * FROM tracks WHERE guild=? AND instr(fold(title),?)>0 "
            "ORDER BY (fold(title)=?) DESC, id DESC LIMIT ?",
            (guild, term, term, max(0, limit)),
        )
        return [self._track(row) for row in rows]

    def create(self, guild: int, name: str, owner: int) -> None:
        name = _label(name, "歌单名", 64)
        with self._write():
            cursor = self.db.execute(
                "INSERT INTO playlists(guild,name_key,name,owner) VALUES (?,?,?,?) "
                "ON CONFLICT(guild,name_key) DO NOTHING",
                (guild, name.casefold(), name, owner),
            )
            if not cursor.rowcount:
                raise ValueError("本服务器已有同名歌单。")

    def playlists(self, guild: int) -> list[tuple[str, int]]:
        rows = self.db.execute(
            "SELECT p.name, count(i.id) FROM playlists p "
            "LEFT JOIN playlist_items i USING(guild,name_key) "
            "WHERE p.guild=? GROUP BY p.name_key ORDER BY p.name_key",
            (guild,),
        )
        return [(r[0], r[1]) for r in rows]

    def _key(self, guild: int, name: str, user: int | None = None, manage: bool = False) -> str:
        key = _label(name, "歌单名", 64).casefold()
        row = self.db.execute(
            "SELECT owner FROM playlists WHERE guild=? AND name_key=?", (guild, key)
        ).fetchone()
        if row is None:
            raise ValueError("本服务器找不到这个歌单。")
        if user is not None and user != row["owner"] and not manage:
            raise ValueError("只有歌单创建者或服务器管理员可以移除歌曲或删除歌单。")
        return key

    def add(self, guild: int, name: str, track_id: int) -> int:
        with self._write():
            key = self._key(guild, name)
            self._get(guild, track_id)
            self.db.execute(
                "INSERT INTO playlist_items(guild,name_key,track_id) VALUES (?,?,?)",
                (guild, key, track_id),
            )
            return self.db.execute(
                "SELECT count(*) FROM playlist_items WHERE guild=? AND name_key=?", (guild, key)
            ).fetchone()[0]

    def tracks(self, guild: int, name: str) -> list[Track]:
        key = self._key(guild, name)
        rows = self.db.execute(
            "SELECT t.* FROM playlist_items i JOIN tracks t ON t.guild=i.guild AND t.id=i.track_id "
            "WHERE i.guild=? AND i.name_key=? ORDER BY i.id",
            (guild, key),
        )
        return [self._track(row) for row in rows]

    def remove(self, guild: int, name: str, position: int, user: int, manage: bool = False) -> None:
        if not 0 < position < 2**63:
            raise ValueError("歌曲序号从 1 开始。")
        with self._write():
            key = self._key(guild, name, user, manage)
            cursor = self.db.execute(
                "DELETE FROM playlist_items WHERE id=(SELECT id FROM playlist_items "
                "WHERE guild=? AND name_key=? ORDER BY id LIMIT 1 OFFSET ?)",
                (guild, key, position - 1),
            )
            if not cursor.rowcount:
                raise ValueError("歌单里没有这个序号。")

    def delete(self, guild: int, name: str, user: int, manage: bool = False) -> None:
        with self._write():
            key = self._key(guild, name, user, manage)
            self.db.execute("DELETE FROM playlists WHERE guild=? AND name_key=?", (guild, key))
