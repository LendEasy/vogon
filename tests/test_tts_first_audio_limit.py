"""A speech service that sends no audio is not waited on: the socket is replaced and the line spoken.

Live call voice-eval-f1a71aa2, 2026-11-24. One filler's text was sent on the open speech socket
and its first audio came back 3,923 ms later (every other of about 480 lines that day: 83-504 ms).
Nothing bounded that wait, so the caller heard nothing for 4.5 s while the answer, ready after
1.4 s, queued behind the filler. These tests hold the limit (`tts_first_audio_timeout_ms`): the
first attempt gives up with nothing sent, the existing recovery reconnects and speaks the whole
line with no apology, and the retry itself is never cut short.

    cd voice-gateway
    python -m pytest tests/test_tts_first_audio_limit.py -v
"""
from __future__ import annotations

import asyncio

import pytest
from transport_fixtures import bare_twilio_transport

from vogon.gateway.settings import settings
from vogon.gateway.transport import twilio_transport

TEXT = "Let me look into that for you."
AUDIO = b"\xff" * 160                       # one 20 ms mulaw frame


class SpeechService:
    """Stands in for the speech client: each stream waits ``first_audio_after`` seconds (per
    attempt, in order) before its audio, and reconnect counts the sockets opened."""

    def __init__(self, first_audio_after: list[float]):
        self.first_audio_after = list(first_audio_after)
        self.spoken: list[list[str]] = []
        self.reconnects = 0
        self.is_open = True

    async def stream_segments(self, segments):
        self.spoken.append(list(segments))
        await asyncio.sleep(self.first_audio_after.pop(0))
        for position, _ in enumerate(segments):
            yield position, AUDIO, (1.0 if position == 0 else None)

    async def reconnect(self) -> bool:
        self.reconnects += 1
        return True

    async def cancel(self) -> None:
        return None


def speak(first_audio_after: list[float], limit_ms: int, monkeypatch):
    monkeypatch.setattr(settings, "tts_first_audio_timeout_ms", limit_ms)
    monkeypatch.setattr(settings, "tts_pacing_mode", "sentence")
    service = SpeechService(first_audio_after)
    transport = bare_twilio_transport(_stream_sid="S1", _tts=service, _tts_encoding="mulaw")
    frames: list[bytes] = []

    async def send_media_frame(frame):
        frames.append(frame)

    async def send_mark(name):
        return None

    transport._send_media_frame = send_media_frame
    transport._send_mark = send_mark
    report = asyncio.run(transport._send_response(TEXT, "front-6"))
    return service, frames, report


def test_no_first_audio_within_the_limit_replaces_the_socket_and_speaks_the_line(monkeypatch):
    service, frames, report = speak([0.5, 0.0], limit_ms=50, monkeypatch=monkeypatch)
    assert service.reconnects == 1
    # the whole line again, and no apology: the caller heard nothing of the first attempt
    assert service.spoken == [[TEXT], [TEXT]]
    assert report.status == "complete" and len(frames) == 1


def test_first_audio_inside_the_limit_is_one_attempt(monkeypatch):
    service, frames, report = speak([0.0], limit_ms=500, monkeypatch=monkeypatch)
    assert service.reconnects == 0 and service.spoken == [[TEXT]]
    assert report.status == "complete" and len(frames) == 1


def test_the_retry_is_not_cut_short(monkeypatch):
    """A slow retry is still spoken: giving up twice would leave the line unsaid."""
    service, frames, report = speak([0.3, 0.3], limit_ms=50, monkeypatch=monkeypatch)
    assert service.reconnects == 1 and service.spoken == [[TEXT], [TEXT]]
    assert report.status == "complete" and len(frames) == 1


def test_zero_turns_the_limit_off(monkeypatch):
    service, frames, report = speak([0.3], limit_ms=0, monkeypatch=monkeypatch)
    assert service.reconnects == 0 and service.spoken == [[TEXT]]
    assert report.status == "complete"


def test_the_limit_is_cleared_after_the_line(monkeypatch):
    monkeypatch.setattr(settings, "tts_first_audio_timeout_ms", 50)
    transport = bare_twilio_transport(_stream_sid="S1")

    async def stream_once(text, audio_id):
        assert transport._first_audio_limit_sec == pytest.approx(0.05)
        return 3, False, 1, 1, text

    transport._stream_once = stream_once
    asyncio.run(transport._send_response(TEXT, "front-6"))
    assert transport._first_audio_limit_sec is None
    assert twilio_transport.settings is settings
