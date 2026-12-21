"""Makes voice work with discord.py 2.7.1 and davey 0.2 or newer. Without this, the bot plays but nobody hears it.

Discord calls are end-to-end encrypted. Since davey 0.2, a new key is only used after prepare_transition() and
execute_transition(), which discord.py 2.7.1 never calls, so listeners get audio they can't decrypt and drop it.

Based on https://github.com/Rapptz/discord.py/pull/10548. Delete this file once a discord.py release includes that.
"""
import struct

import discord
from discord import opus
from discord.gateway import DiscordVoiceWebSocket
from discord.voice_state import VoiceConnectionState

try:
    import davey
except ImportError:  # The rest of the bot works without it
    davey = None

original_message = DiscordVoiceWebSocket.received_message
original_binary = DiscordVoiceWebSocket.received_binary_message
original_execute = VoiceConnectionState._execute_transition
original_send = discord.VoiceClient.send_audio_packet


async def received_message(self, msg):
    session = self._connection.dave_session
    if session and msg["op"] == self.DAVE_PREPARE_TRANSITION:
        session.prepare_transition(msg["d"]["transition_id"], msg["d"]["protocol_version"])
    await original_message(self, msg)


async def received_binary_message(self, msg):
    state, op = self._connection, msg[2]
    session = state.dave_session
    if not session or op not in (self.MLS_ANNOUNCE_COMMIT_TRANSITION, self.MLS_WELCOME):
        await original_binary(self, msg)
        return

    self.seq_ack, transition_id = struct.unpack_from(">HxH", msg)
    try:
        if op == self.MLS_WELCOME:
            session.process_welcome(msg[5:])
        elif not session.process_commit(msg[5:]):
            return  # Not meant for us
        session.prepare_transition(transition_id, session.protocol_version)  # ID 0 takes effect right away
    except Exception as error:
        print(f"⚠️ Voice encryption failed, trying again: {error!r}")
        await state._recover_from_invalid_commit(transition_id)
        return
    if transition_id:
        state.dave_pending_transitions[transition_id] = state.dave_protocol_version
        await self.send_transition_ready(transition_id)


async def execute_transition(self, transition_id):
    if self.dave_session and transition_id and transition_id in self.dave_pending_transitions:
        if not self.dave_session.execute_transition(transition_id):
            self.dave_pending_transitions.pop(transition_id)
            print(f"⚠️ Voice encryption key change {transition_id} did not work")
            return
    await original_execute(self, transition_id)


def send_audio_packet(self, data, *, encode=True):
    state = self._connection
    if state.can_encrypt and not state.dave_session.can_encrypt:  # The key arrives in a moment, so skip this packet
        self.checked_add("sequence", 1, 65535)
        self.checked_add("timestamp", opus.Encoder.SAMPLES_PER_FRAME, 4294967295)
        return
    original_send(self, data, encode=encode)


def apply():
    if discord.__version__ != "2.7.1" or not hasattr(getattr(davey, "DaveSession", None), "prepare_transition"):
        return
    DiscordVoiceWebSocket.received_message = received_message
    DiscordVoiceWebSocket.received_binary_message = received_binary_message
    VoiceConnectionState._execute_transition = execute_transition
    discord.VoiceClient.send_audio_packet = send_audio_packet
