"""A flux-* voice is spoken over Deepgram's /v2/speak socket, behind the same client.

What the transports rely on, held here against a scripted socket (no network):

* each sentence's audio carries that sentence's index, counted by the turns that have ENDED
  (``SpeechMetadata``), not by ``Flushed``, which arrives while audio is still to come;
* a barge-in leaves nothing owed: ``Interrupt`` cancels one turn, so every turn still
  outstanding is interrupted in order;
* when the interrupts cannot finish inside the drain bound, the socket is replaced, because a
  socket still owed audio would play the old reply into the next one.

    cd voice-gateway
    python -m pytest tests/test_tts_flux.py -v
"""
from __future__ import annotations

import asyncio
import json

from vogon.gateway.pipeline import tts_flux
from vogon.gateway.pipeline.tts import TTSClient
from vogon.gateway.pipeline.tts_flux import FluxSpeech


def control(kind: str, **fields) -> str:
    return json.dumps({"type": kind, **fields})


class ScriptedSocket:
    """Plays back server frames; answers each Interrupt with the next scripted reply."""

    def __init__(self, frames=(), interrupt_replies=()):
        self.frames = list(frames)
        self.interrupt_replies = list(interrupt_replies)
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, raw: str) -> None:
        message = json.loads(raw)
        self.sent.append(message)
        if message["type"] == "Interrupt" and self.interrupt_replies:
            self.frames.extend(self.interrupt_replies.pop(0))

    async def recv(self):
        while not self.frames:
            await asyncio.sleep(0.005)
        return self.frames.pop(0)

    async def close(self) -> None:
        self.closed = True


def speech(socket) -> FluxSpeech:
    client = FluxSpeech("flux-alexis-en", "mulaw", 8000, "key", drain_timeout=0.3)
    client._socket = socket
    return client


def test_the_client_hands_a_flux_voice_to_the_v2_socket_and_leaves_other_voices_alone():
    assert isinstance(TTSClient(voice="flux-alexis-en")._flux, FluxSpeech)
    assert TTSClient(voice="aura-2-thalia-en")._flux is None


def test_audio_is_indexed_by_the_turns_that_have_ended_not_by_flushed():
    socket = ScriptedSocket(frames=[
        control("SpeechStarted", speech_id="one"), b"a1", control("Flushed", speech_id="one"), b"a2",
        control("SpeechMetadata", speech_id="one"),
        control("SpeechStarted", speech_id="two"), b"b1", control("Flushed", speech_id="two"),
        control("SpeechMetadata", speech_id="two"),
    ])
    client = speech(socket)

    async def collect():
        return [(segment, chunk, latency is not None)
                async for segment, chunk, latency in client.stream_segments(["One.", "Two."])]

    assert asyncio.run(collect()) == [(0, b"a1", True), (0, b"a2", False), (1, b"b1", False)]
    assert [message["type"] for message in socket.sent] == ["Speak", "Flush", "Speak", "Flush"]
    assert client._outstanding == 0


def test_a_barge_in_interrupts_every_turn_still_owed():
    socket = ScriptedSocket(
        frames=[control("SpeechStarted", speech_id="one"), b"a1"],
        interrupt_replies=[[b"late", control("SpeechInterrupted", audio_played_ms=10)],
                           [control("SpeechInterrupted", audio_played_ms=10)]])
    client = speech(socket)

    async def barge():
        stream = client.stream_segments(["One.", "Two."])
        await stream.__anext__()                       # first audio, then the caller speaks
        await stream.aclose()
        await client.cancel()

    asyncio.run(barge())
    assert [message["type"] for message in socket.sent].count("Interrupt") == 2
    assert client._outstanding == 0 and not socket.closed


def test_an_interrupt_that_found_no_audio_yet_is_sent_again():
    socket = ScriptedSocket(interrupt_replies=[[control("Warning", code="NO_AUDIO_GENERATED")],
                                               [control("SpeechInterrupted", audio_played_ms=0)]])
    client = speech(socket)
    client._outstanding = 1
    asyncio.run(client.cancel())
    assert [message["type"] for message in socket.sent] == ["Interrupt", "Interrupt"]
    assert client._outstanding == 0 and not socket.closed


def test_a_cancel_that_cannot_finish_in_time_replaces_the_socket(monkeypatch):
    silent = ScriptedSocket()                          # never answers the interrupt
    fresh = ScriptedSocket()

    async def connect(url, **kwargs):
        assert "/v2/speak?model=flux-alexis-en&encoding=mulaw&sample_rate=8000" in url
        return fresh

    monkeypatch.setattr(tts_flux.websockets, "connect", connect)
    client = speech(silent)
    client._drain_timeout = 0.05
    client._outstanding = 2
    asyncio.run(client.cancel())
    assert silent.closed and client._socket is fresh and client._outstanding == 0


def test_a_server_error_is_raised_into_the_audio_path():
    client = speech(ScriptedSocket(frames=[control("Error", code="MESSAGE-0000", description="bad")]))

    async def collect():
        return [item async for item in client.stream("Hello.")]

    try:
        asyncio.run(collect())
    except RuntimeError as error:
        assert "MESSAGE-0000" in str(error)
    else:
        raise AssertionError("a fatal server error must not look like an empty reply")
