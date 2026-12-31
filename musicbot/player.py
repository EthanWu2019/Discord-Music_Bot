"""Independent, in-memory voice sessions. All state changes run on the bot loop."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic_ns
from typing import Any
from weakref import WeakValueDictionary

import discord

from .audio import BufferedOpusSource
from .library import Track
from .providers import LibraryFile, PlatformAudio, RemoteAudioError, RemoteAudioTemporary
from .voice import MusicVoiceClient, counters, ready_mark, voice_block, wait_ready

log = logging.getLogger(__name__)
Notify = Callable[[str], Awaitable[None]]
LOOPS = ("off", "one", "all")
LOOP_LABELS = {"off": "关闭", "one": "单曲", "all": "队列"}


@dataclass(frozen=True, slots=True)
class Origin:
    """Only display data survives queuing, never the Discord interaction or its token."""

    channel_id: int
    requester: str


@dataclass(frozen=True, slots=True)
class Playback:
    """One event-loop snapshot, safe to use while Discord writes are pending."""

    token: str
    track: Track
    origin: Origin
    phase: str
    repeat: str
    waiting: int
    has_previous: bool
    elapsed_ms: int
    duration_ms: int | None


def _clock_ms() -> int:
    """Timestamp each boundary once so the durations add up to the total."""
    return monotonic_ns() // 1_000_000


def _safe_reason(error: Exception | None) -> str | None:
    """Use fixed public messages only. A cancelled request needs no notification."""
    if isinstance(error, ValueError) and error.args == ("已取消。",):
        return None
    # Older providers used the base exception for the standard retry hint.
    if isinstance(error, RemoteAudioTemporary) or (
        isinstance(error, RemoteAudioError) and error.args == ("平台暂时无法提供该音频，请稍后重试。",)
    ):
        return "暂时无法播放，已跳过。请稍后重试。"
    return "播放失败，已跳过。"


@dataclass(frozen=True, slots=True, eq=False)
class _Request:
    # Identity (not track ID) distinguishes repeated songs and late audio callbacks.
    track: Track
    notify: Notify
    submitted: int
    joining: int
    queued: int
    retried: bool = False
    origin: Origin | None = None
    # Two intentional entries of the same track are distinct. History and
    # queue loops keep this identity, but never reuse the playback token.
    entry: object = field(default_factory=object)

    def replay(self) -> _Request:
        now = _clock_ms()
        return replace(self, submitted=now, joining=now, queued=now, retried=False)


@dataclass(slots=True)
class _Session:
    guild_id: int
    voice: discord.VoiceClient
    pending: deque[_Request] = field(default_factory=deque)
    now: _Request | None = None
    preparing: asyncio.Task[None] | None = None
    idle: asyncio.Task[None] | None = None
    loading: asyncio.Lock = field(default_factory=asyncio.Lock)
    settling: bool = True
    token: str = ""
    source: BufferedOpusSource | None = None
    paused: bool = False
    repeat: str = "off"
    history: deque[_Request] = field(default_factory=lambda: deque(maxlen=50))


class PlayerManager:
    def __init__(
        self,
        *,
        idle_seconds: float = 1200,
        buffer_seconds: float = 8,
        max_queue: int = 200,
        reconnect_seconds: float = 20,
        prepare_asset: Callable[[int, LibraryFile], Awaitable[Path]] | None = None,
        prepare_stream: Callable[..., Awaitable[Path]] | None = None,
        on_change: Callable[[int, str], None] | None = None,
    ):
        if not all(math.isfinite(v) and v > 0 for v in (idle_seconds, max_queue, reconnect_seconds)):
            raise ValueError("队列长度和超时时间必须为正数。")
        if not 0 <= buffer_seconds <= 120:
            raise ValueError("缓冲时间必须在 0 到 120 秒之间。")
        self.idle_seconds = idle_seconds
        self.buffer_seconds = buffer_seconds
        self.max_queue = max_queue
        self.reconnect_seconds = reconnect_seconds
        self.prepare_asset = prepare_asset
        self.prepare_stream = prepare_stream
        self.on_change = on_change
        self._sessions: dict[int, _Session] = {}
        # A long voice handshake must not block commands in another guild.
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def current(self, guild_id: int) -> Track | None:
        session = self._sessions.get(guild_id)
        return session.now.track if session and session.now else None

    def playback(self, guild_id: int) -> Playback | None:
        s = self._sessions.get(guild_id)
        if not s or not s.now or not s.now.origin:
            return None
        return Playback(
            token=s.token,
            track=s.now.track,
            origin=s.now.origin,
            phase="preparing" if s.source is None else "paused" if s.paused else "playing",
            repeat=s.repeat,
            waiting=len(s.pending),
            has_previous=bool(s.history),
            elapsed_ms=getattr(s.source, "elapsed_ms", 0),
            duration_ms=getattr(s.source, "duration_ms", None),
        )

    def _changed(self, session: _Session, reason: str = "update") -> None:
        # The observer only wakes a separate, per-guild writer. Never await
        # metadata or message edits in the player or while owning a voice lock.
        if self.on_change is not None:
            try:
                self.on_change(session.guild_id, reason)
            except Exception as exc:
                log.warning("Player display unavailable (%s)", type(exc).__name__)

    def snapshot(self, guild_id: int) -> list[Track]:
        session = self._sessions.get(guild_id)
        if not session:
            return []
        head = [session.now.track] if session.now else []
        return head + [item.track for item in session.pending]

    async def enqueue(
        self,
        channel: discord.VoiceChannel,
        tracks: list[Track],
        notify: Notify,
        *,
        origin: Origin | None = None,
    ) -> int:
        submitted = _clock_ms()
        guild_id = channel.guild.id
        if not tracks or any(not track.playable for track in tracks):
            raise ValueError("请先为歌曲绑定可播放的音频文件。")
        for track in tracks:
            if track.path is not None:
                continue
            if track.stream is not None:
                if (
                    self.prepare_stream is None
                    or not isinstance(track.stream, PlatformAudio)
                    or track.stream.guild_id != guild_id
                ):
                    raise ValueError("该平台音频不属于本服务器或未配置抓取。")
                continue
            if (
                self.prepare_asset is None
                or not isinstance(track.asset, LibraryFile)
                or track.asset.guild_id != guild_id
            ):
                raise ValueError("该音频文件不属于本服务器或未配置授权曲库。")
        async with self._lock(guild_id):
            if self._closed:
                raise ValueError("机器人正在关闭。")
            session = self._sessions.get(guild_id)
            if len(self.snapshot(guild_id)) + len(tracks) > self.max_queue:
                raise ValueError(f"每个服务器最多排队 {self.max_queue} 首，包含当前歌曲。请分批添加。")
            if session and session.now and getattr(session.voice.channel, "id", None) != channel.id:
                raise ValueError("机器人正在其他语音频道播放或暂停，请先加入该频道。")
            joining = None
            try:
                if session is None:
                    joining = _clock_ms()
                    voice = await channel.connect(
                        timeout=self.reconnect_seconds,
                        reconnect=True,
                        self_deaf=True,
                        cls=MusicVoiceClient,
                    )
                    session = _Session(guild_id, voice)
                    self._sessions[guild_id] = session
                elif getattr(session.voice.channel, "id", None) != channel.id:
                    joining = _clock_ms()
                    await session.voice.move_to(channel, timeout=self.reconnect_seconds)
                    session.settling = True
            except (discord.DiscordException, OSError, RuntimeError) as exc:
                log.warning("Voice join failed (%s)", type(exc).__name__)
                raise ValueError("无法加入语音频道，请检查连接、说话权限和网络后重试。") from exc
            if self._closed:
                await self._leave(session)
                raise ValueError("机器人正在关闭。")
            # A timed-out move can return with the old channel still selected.
            # Never start the new listener's music in the previous channel.
            if getattr(session.voice.channel, "id", None) != channel.id:
                await self._leave(session)
                raise ValueError("无法确认目标语音频道，请重试。")
            queued = _clock_ms()
            if joining is None:
                joining = queued
            # Only the first item in a batch pays for joining or moving.
            for track in tracks:
                session.pending.append(
                    _Request(track, notify, submitted, joining, queued, origin=origin)
                )
                submitted = joining = queued
            if not session.now:
                self._advance(session)
            else:
                self._changed(session)
            return len(session.pending) + 1

    @staticmethod
    def _cancel_preparation(session: _Session) -> None:
        task, session.preparing = session.preparing, None
        # A failure may advance the queue from inside this very task.
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _advance(self, session: _Session, reason: str = "finished") -> None:
        self._cancel_idle(session)
        self._cancel_preparation(session)
        session.source = None
        session.paused = False
        session.now = session.pending.popleft() if session.pending else None
        if session.now:
            session.token = secrets.token_hex(8)
            self._spawn(self._start(session, session.now))
        else:
            session.history.clear()
            session.repeat = "off"
            session.idle = self._spawn(self._expire(session))
        self._changed(session, reason)

    async def _start(self, session: _Session, item: _Request) -> None:
        if session.now is not item:
            return
        preparing = _clock_ms()
        mark = ready_mark(session.voice) if session.settling else None
        path = item.track.path
        if path is None and item.track.stream is not None:
            # Interrupt a pending network wait on skip/stop, without cancelling
            # the voice handoff or a later request that reuses the same track.
            assert self.prepare_stream is not None
            task = asyncio.current_task()
            session.preparing = task
            try:
                path = await self.prepare_stream(
                    session.guild_id,
                    item.track.stream,
                    cancelled=lambda: session.now is not item,
                )
            except Exception as exc:  # noqa: BLE001 - isolate the fetch to this request
                self._prepare_failed(session, item, exc, preparing)
                return
            finally:
                if session.preparing is task:
                    session.preparing = None
            if session.now is not item:
                return
        elif path is None:
            # Keep slow library work out of the voice prefetch lock. After a skip,
            # the next cached song can start even while the old file is being prepared.
            assert self.prepare_asset is not None and item.track.asset is not None
            try:
                path = await self.prepare_asset(session.guild_id, item.track.asset)
            except Exception as exc:  # noqa: BLE001 - isolate the library callback to this request
                self._prepare_failed(session, item, exc, preparing)
                return
            if session.now is not item:
                return
        # Serialise local prefetch per guild. Skip/stop can supersede a request
        # while its worker thread is blocked, but must never leak its source.
        prepared = _clock_ms()
        async with session.loading:
            if session.now is not item:
                return
            source = None
            handed_off = False
            try:
                prefetching = _clock_ms()
                source = await asyncio.to_thread(BufferedOpusSource, path, self.buffer_seconds)
                if session.now is not item:
                    return
                loop = asyncio.get_running_loop()
                prefetched = _clock_ms()
                try:
                    async with asyncio.timeout(self.reconnect_seconds):
                        await wait_ready(
                            session.voice, lambda: session.now is item, session.settling, mark
                        )
                except TimeoutError:
                    async with self._lock(session.guild_id):
                        if session.now is item:
                            reason = voice_block(session.voice) or "语音连接超时"
                            log.warning("Voice readiness timed out: %s", reason)
                            self._spawn(self._notify(item, f"{reason}。已退出频道，请重试。"))
                            await self._leave(session)
                    return
                if session.now is not item:
                    return
                ready = _clock_ms()
                session.settling = False
                baseline = counters(session.voice)
                if item.track.id == 0:
                    log.info(
                        "Soundcheck ready wait_ms=%d dave=%d",
                        ready - prefetched,
                        baseline.version,
                    )

                def after(error: Exception | None) -> None:
                    # discord.py invokes this callback on its audio sender thread.
                    if not loop.is_closed():
                        if item.track.id == 0:
                            loop.call_soon_threadsafe(self._report_check, session, item, baseline)
                        loop.call_soon_threadsafe(self._finished, session, item, error or source.error)

                session.voice.play(source, after=after)
                handed_off = True  # discord.py now owns cleanup, even on stop()
                session.source = source
                # This ends at the local handoff, before network delivery or playout.
                handed = _clock_ms()
                log.info(
                    "Playback startup admission_ms=%d join_ms=%d queue_ms=%d prepare_ms=%d "
                    "prefetch_wait_ms=%d prefetch_ms=%d ready_ms=%d handoff_ms=%d total_ms=%d retry=%d",
                    item.joining - item.submitted,
                    item.queued - item.joining,
                    preparing - item.queued,
                    prepared - preparing,
                    prefetching - prepared,
                    prefetched - prefetching,
                    ready - prefetched,
                    handed - ready,
                    handed - item.submitted,
                    item.retried,
                )
                if item.origin and self.on_change:
                    self._changed(session)
                else:
                    title = discord.utils.escape_markdown(
                        discord.utils.escape_mentions(item.track.title)
                    )
                    self._spawn(self._notify(item, f"正在播放 **{title}**"))
            except Exception as exc:  # noqa: BLE001 - a bad source must not stall the queue
                self._finished(session, item, exc)
            finally:
                if source is not None and not handed_off:
                    await asyncio.to_thread(source.cleanup)

    def _prepare_failed(
        self, session: _Session, item: _Request, error: Exception, preparing: int
    ) -> None:
        if session.now is item and _safe_reason(error) is not None:
            # Failed attempts have no handoff time. Avoid exception text and URLs.
            log.info(
                "Playback preparation failed join_ms=%d queue_ms=%d prepare_ms=%d",
                item.queued - item.joining,
                preparing - item.queued,
                _clock_ms() - preparing,
            )
        self._finished(session, item, error)

    def _report_check(self, session, item, baseline):
        if session.now is not item:
            return
        end = counters(session.voice)
        sent = end.sent - baseline.sent
        failed = end.failed - baseline.failed
        encrypted = end.encrypted - baseline.encrypted
        log.info(
            "Soundcheck finished udp_sent=%d udp_errors=%d dave_frames=%d", sent, failed, encrypted
        )
        if failed or not sent or (baseline.version and encrypted <= 0):
            self._spawn(self._notify(item, "试音发送异常，请先用 /leave 退出，再重新试音。"))

    def _finished(self, session: _Session, item: _Request, error: Exception | None) -> None:
        if session.now is not item:
            return  # skipped, stopped, disconnected, or already advanced
        reason = _safe_reason(error)
        if reason is None:
            self._advance(session)
            return
        if not session.voice.is_connected() and not item.retried:
            # A transport failure beyond discord.py's own reconnect window can
            # terminate its player without an error. Retry the interrupted item once.
            retry_at = _clock_ms()
            session.pending.appendleft(
                replace(item, retried=True, submitted=retry_at, joining=retry_at, queued=retry_at)
            )
            self._spawn(self._notify(item, "语音连接中断，恢复后将重新播放当前歌曲。"))
        elif error or not session.voice.is_connected():
            log.warning("Playback failed (%s)", type(error).__name__ if error else "disconnected")
            self._spawn(self._notify(item, f"歌曲 #{item.track.id} {reason}"))
            self._advance(session, "failed")
            return
        elif item.track.id != 0:
            self._remember(session, item, natural=True)
        self._advance(session)

    @staticmethod
    def _remember(session: _Session, item: _Request, *, natural: bool) -> None:
        """Only replay healthy, started tracks. Skip always bypasses repeat-one."""
        if session.source is None or item.track.id == 0:
            return
        if natural and session.repeat == "one":
            session.pending.appendleft(item.replay())
            return
        if session.pending:
            session.history.append(item)
        if session.repeat == "all" and (session.pending or natural):
            session.pending.append(item.replay())

    def _previous(self, session: _Session, item: _Request) -> None:
        if not session.history:
            raise ValueError("还没有上一首。")
        previous = session.history[-1]
        # A queue loop may have already rotated this exact entry to the tail.
        rotated = next((x for x in session.pending if x.entry is previous.entry), None)
        if rotated is not None:
            session.pending.remove(rotated)
        elif len(session.pending) + 2 > self.max_queue:
            raise ValueError("队列已满，请先腾出一个位置再播放上一首。")
        session.history.pop()
        session.pending.appendleft(item.replay())
        session.pending.appendleft(previous.replay())
        session.voice.stop()
        self._advance(session)

    @staticmethod
    async def _notify(item: _Request, message: str) -> None:
        try:
            async with asyncio.timeout(5):
                await item.notify(message)
        except Exception as exc:  # noqa: BLE001 - callers supply arbitrary notification callbacks
            log.info("Playback notification failed: %s", type(exc).__name__)

    async def control(
        self, channel: discord.VoiceChannel, action: str, *, expected: str | None = None
    ) -> str:
        guild_id = channel.guild.id
        async with self._lock(guild_id):
            session = self._sessions.get(guild_id)
            if expected is not None and (not session or not session.now or session.token != expected):
                raise ValueError("歌曲已切换或结束，请使用最新的播放卡片。")
            if not session:
                raise ValueError("机器人当前不在语音频道。")
            voice = session.voice
            if getattr(voice.channel, "id", None) != channel.id:
                raise ValueError("请先加入机器人所在的语音频道。")
            if action == "leave":
                await self._leave(session)
                return "已清空队列并退出语音频道。"
            if action == "clear":
                session.pending.clear()
                self._changed(session)
                return "已清空等待队列，当前歌曲不受影响。"
            if action == "shuffle":
                pending = list(session.pending)
                random.shuffle(pending)
                session.pending = deque(pending)
                return f"已打乱等待队列中的 {len(pending)} 首歌曲。"
            if not session.now:
                raise ValueError("当前没有正在播放的歌曲。")
            if action == "loop":
                if not session.now.track.id:
                    raise ValueError("试音不能循环播放。")
                session.repeat = LOOPS[(LOOPS.index(session.repeat) + 1) % len(LOOPS)]
                self._changed(session)
                return f"循环已设为「{LOOP_LABELS[session.repeat]}」。"
            if action == "previous":
                self._previous(session, session.now)
                return "已切回上一首。"
            if action == "pause":
                if not voice.is_playing():
                    raise ValueError("歌曲仍在缓冲或已暂停。")
                voice.pause()
                session.paused = True
                session.idle = self._spawn(self._expire(session))
                self._changed(session)
                return "已暂停播放。"
            if action == "resume":
                if not voice.is_paused():
                    raise ValueError("当前没有暂停的歌曲。")
                voice.resume()
                session.paused = False
                self._cancel_idle(session)
                self._changed(session)
                return "已继续播放。"
            if action in ("skip", "stop", "remove"):
                if action == "stop":
                    session.pending.clear()
                elif action == "skip":
                    self._remember(session, session.now, natural=False)
                else:
                    session.history = deque(
                        (x for x in session.history if x.entry is not session.now.entry),
                        maxlen=session.history.maxlen,
                    )
                voice.stop()
                self._advance(session, action)
                return {
                    "skip": "已跳过当前歌曲。",
                    "remove": "已从队列移除当前歌曲，曲库和歌单保留。",
                    "stop": "已停止播放并清空队列。",
                }[action]
            raise ValueError("未知的播放操作。")

    @staticmethod
    def _cancel_idle(session: _Session) -> None:
        if session.idle is not None and session.idle is not asyncio.current_task():
            session.idle.cancel()
        session.idle = None

    async def _expire(self, session: _Session) -> None:
        await asyncio.sleep(self.idle_seconds)
        async with self._lock(session.guild_id):
            if session.idle is asyncio.current_task():
                await self._leave(session)

    async def _leave(self, session: _Session, *, external: bool = False) -> None:
        self._sessions.pop(session.guild_id, None)
        self._cancel_idle(session)
        self._cancel_preparation(session)
        session.pending.clear()
        session.history.clear()
        session.now = None
        session.source = None
        self._changed(session, "leave")
        session.voice.stop()
        if not external:
            try:
                await session.voice.disconnect(force=True)
            except (discord.DiscordException, OSError, RuntimeError) as exc:
                log.warning("Voice disconnect failed (%s)", type(exc).__name__)

    async def disconnected(self, guild_id: int, *, channel_id: int | None = None) -> None:
        # Capture before waiting. A late leave event must not tear down a new session.
        session = self._sessions.get(guild_id)
        if not session:
            return
        # During a normal gateway reconnect discord.py may briefly send a
        # channel=None event but retain the VoiceClient. On a real kick it
        # removes that client. Observe the public cache without holding a lock.
        guild = getattr(session.voice, "guild", None)
        if guild is not None and guild.voice_client is session.voice:
            try:
                async with asyncio.timeout(self.reconnect_seconds):
                    while guild.voice_client is session.voice:
                        if guild.me and guild.me.voice and guild.me.voice.channel:
                            return
                        await asyncio.sleep(0.1)
            except TimeoutError:
                pass
        async with self._lock(guild_id):
            if session is not self._sessions.get(guild_id):
                return
            if (
                channel_id is not None
                and getattr(session.voice.channel, "id", channel_id) != channel_id
            ):
                return
            await self._leave(
                session, external=guild is None or guild.voice_client is not session.voice
            )

    async def close(self) -> None:
        self._closed = True

        async def close_one(guild_id: int) -> None:
            async with self._lock(guild_id):
                session = self._sessions.get(guild_id)
                if session:
                    await self._leave(session)

        # Include voice handshakes that have not produced a session yet.
        guilds = set(self._locks) | set(self._sessions)
        await asyncio.gather(*(close_one(guild_id) for guild_id in guilds))
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
