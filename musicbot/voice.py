"""Readiness and delivery counters for the pinned discord.py voice transport."""

from __future__ import annotations

import asyncio
import logging
import struct
from collections.abc import Callable
from dataclasses import dataclass

import discord
from discord.gateway import DiscordVoiceWebSocket
from discord.voice_state import ConnectionFlowState, VoiceConnectionState

log = logging.getLogger(__name__)


class MusicGateway(DiscordVoiceWebSocket):
    """Bridge discord.py 2.7.1 to davey 0.2's two-phase session API.

    See Rapptz/discord.py#10557 and Snazzah/davey docs/USAGE.md.
    Let the libraries handle all crypto, transport and unrelated gateway messages.
    """

    async def received_message(self, msg: dict) -> None:
        state = self._connection
        op, data = msg["op"], msg["d"]
        if op == self.CLIENTS_CONNECT:
            state.participants.update(map(int, data["user_ids"]))
        elif op == self.CLIENT_DISCONNECT:
            state.participants.discard(int(data["user_id"]))
        elif op == self.DAVE_PREPARE_TRANSITION and state.dave_session:
            state.dave_session.prepare_transition(data["transition_id"], data["protocol_version"])
        await super().received_message(msg)

    async def received_binary_message(self, msg: bytes) -> None:
        if len(msg) < 5 or msg[2] not in (self.MLS_WELCOME, self.MLS_ANNOUNCE_COMMIT_TRANSITION):
            return await super().received_binary_message(msg)
        self.seq_ack, op, transition = struct.unpack_from(">HBH", msg)
        state = self._connection
        session = state.dave_session
        if session is None:
            return
        members = list(
            state.participants | {state.user.id} | set(state.voice_client.channel.voice_states)
        )
        try:
            if op == self.MLS_WELCOME:
                session.process_welcome(msg[5:], members)
            elif not session.process_commit(msg[5:], members):
                return
            # davey activates transition zero immediately. All others must wait
            # for Discord's execute event after our readiness acknowledgement.
            session.prepare_transition(transition, session.protocol_version)
        except Exception as error:
            log.warning(
                "Voice transition rejected (%s), requesting a fresh session", type(error).__name__
            )
            await state._recover_from_invalid_commit(transition)
            return
        if transition:
            state.dave_pending_transitions[transition] = session.protocol_version
            await self.send_transition_ready(transition)


class CountedConnection(VoiceConnectionState):
    """Count successful local UDP writes, not packets received by a listener."""

    def __init__(self, voice_client: discord.VoiceClient):
        super().__init__(voice_client)
        self.participants: set[int] = set()

    async def _connect_websocket(self, resume: bool) -> MusicGateway:
        if not resume:
            self.participants.clear()
            self.dave_pending_transitions.clear()
        ws = await MusicGateway.from_connection_state(
            self, resume=resume, hook=self.hook, seq_ack=getattr(self.ws, "seq_ack", -1)
        )
        self.state = ConnectionFlowState.websocket_connected
        return ws

    async def reinit_dave_session(self) -> None:
        self.dave_pending_transitions.clear()
        await super().reinit_dave_session()

    async def _execute_transition(self, transition_id: int) -> None:
        if transition_id and transition_id in self.dave_pending_transitions and self.dave_session:
            try:
                applied = self.dave_session.execute_transition(transition_id)
            except Exception as error:
                log.warning("Voice session update failed (%s)", type(error).__name__)
                applied = False
            if not applied:
                self.dave_pending_transitions.pop(transition_id, None)
                await self._recover_from_invalid_commit(transition_id)
                return
        await super()._execute_transition(transition_id)

    sent: int = 0
    failed: int = 0

    def send_packet(self, packet: bytes) -> None:
        try:
            super().send_packet(packet)
        except OSError:
            self.failed += 1
            raise
        self.sent += 1


class MusicVoiceClient(discord.VoiceClient):
    def create_connection_state(self) -> CountedConnection:
        return CountedConnection(self)

    def send_audio_packet(self, data: bytes, *, encode: bool = True) -> None:
        # A member change may briefly invalidate readiness during a running song.
        state = self._connection
        session = state.dave_session
        if state.dave_protocol_version and not (session and session.ready and session.can_encrypt):
            return
        super().send_audio_packet(data, encode=encode)


@dataclass(frozen=True, slots=True)
class Counters:
    sent: int
    failed: int
    encrypted: int
    version: int


def counters(voice: discord.VoiceClient) -> Counters:
    state = getattr(voice, "_connection", None)
    session = getattr(state, "dave_session", None)
    encrypted = 0
    if session is not None and getattr(session, "ready", False):
        get_stats = getattr(session, "get_encryption_stats", None)
        if get_stats:
            encrypted = get_stats().successes
    return Counters(
        getattr(state, "sent", 0),
        getattr(state, "failed", 0),
        encrypted,
        getattr(state, "dave_protocol_version", 0),
    )


def voice_block(voice: discord.VoiceClient) -> str | None:
    if not voice.is_connected():
        return "语音连接尚未恢复"
    me = getattr(getattr(voice.channel, "guild", None), "me", None)
    flags = getattr(me, "voice", None)
    if flags and (flags.mute or flags.self_mute or flags.suppress):
        return "机器人被静音或被限制发言，请检查语音频道的静音设置"
    # discord.py can report connected after transport negotiation, before the
    # DAVE session is ready to send. Do not start consuming music in that gap.
    state = getattr(voice, "_connection", None)
    if getattr(state, "dave_protocol_version", 0) > 0:
        dave = state.dave_session
        if not (dave and dave.ready and dave.can_encrypt):
            return "语音加密会话尚未就绪"
    return None


def ready_mark(voice: discord.VoiceClient) -> tuple[object, object, float] | None:
    """Start the join grace period while the player is preparing the first track."""
    if not isinstance(voice, MusicVoiceClient) or voice_block(voice):
        return None
    state = voice._connection
    return state, getattr(state, "dave_session", None), asyncio.get_running_loop().time()


async def wait_ready(
    voice: discord.VoiceClient,
    active: Callable[[], bool],
    settle: bool,
    mark: tuple[object, object, float] | None = None,
) -> None:
    """Caller owns the deadline. Recheck after the first join, move or reconnect."""
    while active():
        if voice_block(voice):
            settle = True
            mark = None
            await asyncio.sleep(0.05)
        elif settle and isinstance(voice, MusicVoiceClient):
            # Credit elapsed preparation only if both readiness checks saw
            # the same transport and voice session. A reconnect starts fresh.
            remaining = 0.4
            state = voice._connection
            if mark and state is mark[0] and getattr(state, "dave_session", None) is mark[1]:
                remaining -= asyncio.get_running_loop().time() - mark[2]
            if remaining > 0:
                await asyncio.sleep(remaining)
            settle = False
        else:
            return
