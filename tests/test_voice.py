"""Protocol lifecycle regression tests using only a mock session, no credentials."""

import asyncio
import struct
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from discord.voice_state import ConnectionFlowState

from musicbot.voice import CountedConnection, MusicGateway


def gateway():
    gateway = MusicGateway(Mock(), asyncio.get_running_loop())
    gateway.send_transition_ready = AsyncMock()
    state = object.__new__(CountedConnection)
    state.voice_client = NS(user=NS(id=1), channel=NS(voice_states={2: object()}))
    state.dave_session = Mock(protocol_version=1)
    state.dave_protocol_version = 1
    state.dave_downgraded = False
    state.dave_pending_transitions = {}
    state.participants = set()
    state._recover_from_invalid_commit = AsyncMock()
    gateway._connection = state
    return gateway, state


async def test_incoming_voice_gateway_is_returned_to_handshake(monkeypatch):
    factory = AsyncMock(return_value=object())
    monkeypatch.setattr(MusicGateway, "from_connection_state", factory)
    state = NS(participants={1}, dave_pending_transitions={3: 1}, ws=None, hook=None)
    assert await CountedConnection._connect_websocket(state, False) is factory.return_value
    assert state.state == ConnectionFlowState.websocket_connected
    assert not state.participants and not state.dave_pending_transitions


async def test_initial_join_activates_without_waiting_for_second_event():
    ws, state = gateway()
    await ws.received_message({"op": ws.CLIENTS_CONNECT, "d": {"user_ids": ["3"]}})
    await ws.received_binary_message(struct.pack(">HBH", 7, ws.MLS_WELCOME, 0) + b"mock")
    assert ws.seq_ack == 7
    assert set(state.dave_session.process_welcome.call_args.args[1]) == {1, 2, 3}
    state.dave_session.prepare_transition.assert_called_once_with(0, 1)
    ws.send_transition_ready.assert_not_called()
    assert not state.dave_pending_transitions


async def test_member_change_prepares_and_then_executes_once():
    ws, state = gateway()
    state.participants = {2, 3}
    await ws.received_message({"op": ws.CLIENT_DISCONNECT, "d": {"user_id": "3"}})
    assert state.participants == {2}
    await ws.received_binary_message(
        struct.pack(">HBH", 8, ws.MLS_ANNOUNCE_COMMIT_TRANSITION, 19) + b"mock"
    )
    state.dave_session.prepare_transition.assert_called_once_with(19, 1)
    ws.send_transition_ready.assert_awaited_once_with(19)
    state.dave_session.execute_transition.assert_not_called()
    await ws.received_message({"op": ws.DAVE_EXECUTE_TRANSITION, "d": {"transition_id": 19}})
    state.dave_session.execute_transition.assert_called_once_with(19)
    assert not state.dave_pending_transitions


async def test_rejected_update_never_acknowledges():
    ws, state = gateway()
    state.dave_session.process_commit.return_value = False
    await ws.received_binary_message(
        struct.pack(">HBH", 9, ws.MLS_ANNOUNCE_COMMIT_TRANSITION, 20) + b"mock"
    )
    state.dave_session.prepare_transition.assert_not_called()
    state.dave_session.process_welcome.side_effect = ValueError
    await ws.received_binary_message(struct.pack(">HBH", 10, ws.MLS_WELCOME, 21) + b"mock")
    state._recover_from_invalid_commit.assert_awaited_once_with(21)
    ws.send_transition_ready.assert_not_called()


def test_counts_only_local_successful_udp_writes():
    state = object.__new__(CountedConnection)
    state.socket = Mock()
    state.send_packet(b"test")
    state.socket.sendall.side_effect = OSError
    with pytest.raises(OSError):
        state.send_packet(b"other")
    assert (state.sent, state.failed) == (1, 1)


def test_sender_pauses_during_session_reset(monkeypatch):
    from discord import VoiceClient

    from musicbot.voice import MusicVoiceClient

    send = Mock()
    monkeypatch.setattr(VoiceClient, "send_audio_packet", send)
    session = NS(ready=True, can_encrypt=False)
    voice = NS(_connection=NS(dave_protocol_version=1, dave_session=session))
    MusicVoiceClient.send_audio_packet(voice, b"mock", encode=False)
    send.assert_not_called()
    # Use an uninitialised client only to exercise the delegated send call.
    client = object.__new__(MusicVoiceClient)
    client._connection = voice._connection
    session.can_encrypt = True
    MusicVoiceClient.send_audio_packet(client, b"mock", encode=False)
    send.assert_called_once_with(b"mock", encode=False)
