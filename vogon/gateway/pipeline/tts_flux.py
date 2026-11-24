"""Deepgram Flux text-to-speech — the /v2/speak streaming socket.

The second speech model family beside Aura (``tts.py``, /v1/speak). ``TTSClient`` owns one of
these when the call's voice is a ``flux-*`` model and forwards every call to it, so the
transports see one client whichever family speaks.

What differs from /v1/speak, and how each difference is absorbed here:

* A flush ends a TURN, and the turn's audio ends at ``SpeechMetadata`` (``Flushed`` arrives
  earlier, with audio still to come). One sentence is sent as one turn, so the segment a frame
  belongs to is the count of turns that have ended.
* There is no ``Clear``. ``Interrupt`` cancels only the ACTIVE turn; sentences queued behind it
  would still be synthesised. ``cancel`` therefore interrupts turn after turn until none is
  outstanding, and when that cannot finish inside the drain bound it replaces the socket: a
  socket still owed audio would play the old reply into the next one.
* Audio is raw frames in the requested encoding (no container parameter exists on the socket).
* The session closes after 60 s without a client message; the websockets client's own pings
  (every 20 s by default) are that message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator

import websockets

logger = logging.getLogger(__name__)

FLUX_PREFIX = "flux-"
_SPEAK_URL = "wss://api.deepgram.com/v2/speak"
_TURN_ENDED = ("SpeechMetadata", "SpeechInterrupted")
# How long an interrupt that found no audio yet waits before it is sent again.
_INTERRUPT_RETRY_SECONDS = 0.02


def is_flux_voice(voice: str) -> bool:
    return voice.startswith(FLUX_PREFIX)


class FluxSpeech:
    def __init__(self, voice: str, encoding: str, sample_rate: int, api_key: str, drain_timeout: float):
        self._voice = voice
        self._encoding = encoding
        self._sample_rate = sample_rate
        self._api_key = api_key
        self._drain_timeout = drain_timeout
        self._socket = None
        # turns sent (text + flush) whose end the server has not yet announced
        self._outstanding = 0

    @property
    def is_open(self) -> bool:
        return self._socket is not None

    async def open(self) -> None:
        url = f"{_SPEAK_URL}?model={self._voice}&encoding={self._encoding}&sample_rate={self._sample_rate}"
        # max_queue=None: synthesis outruns the paced playout, and a bounded receive queue
        # stops the client answering keepalive pings (the /v1 socket's defect, tts.py).
        self._socket = await websockets.connect(
            url, additional_headers={"Authorization": f"Token {self._api_key}"}, max_queue=None)
        self._outstanding = 0
        logger.info("TTS WebSocket opened | voice=%s encoding=%s sample_rate=%d",
                    self._voice, self._encoding, self._sample_rate)

    async def close(self) -> None:
        socket, self._socket = self._socket, None
        self._outstanding = 0
        if socket is None:
            return
        try:
            await socket.close()
        except Exception as exc:                                # noqa: BLE001
            logger.debug("TTS WebSocket close error (ignored): %s", exc)

    async def _send(self, message: dict) -> None:
        await self._socket.send(json.dumps(message))

    def _control(self, raw: str) -> str:
        """The type of one JSON frame, with the turn count kept and trouble logged or raised."""
        message = json.loads(raw)
        kind = message.get("type", "")
        if kind in _TURN_ENDED:
            self._outstanding = max(0, self._outstanding - 1)
        elif kind == "Warning":
            logger.warning("TTS warning | code=%s %s", message.get("code"), message.get("description"))
        elif kind == "Error":
            raise RuntimeError(f"Flux TTS error {message.get('code')}: {message.get('description')}")
        return kind

    async def cancel(self) -> None:
        """Stop everything still owed on a barge-in, so the next reply starts on a clean socket."""
        if self._socket is None or self._outstanding == 0:
            return
        try:
            await asyncio.wait_for(self._interrupt_all(), timeout=self._drain_timeout)
            return
        except asyncio.TimeoutError:
            logger.warning("TTS cancel: %d turn(s) still owed after %.0fms, replacing the socket",
                           self._outstanding, self._drain_timeout * 1000)
        except Exception as exc:                                # noqa: BLE001
            logger.warning("TTS cancel error: %s, replacing the socket", exc)
        await self.close()
        try:
            await self.open()
        except Exception as exc:                                # noqa: BLE001
            logger.error("TTS WebSocket reopen after cancel FAILED: %s", exc)
            self._socket = None

    async def _interrupt_all(self) -> None:
        while self._outstanding:
            await self._send({"type": "Interrupt"})
            owed = self._outstanding
            while self._outstanding == owed:
                message = await self._socket.recv()
                if isinstance(message, bytes):
                    continue                                    # audio of a cancelled turn
                if self._control(message) == "Warning":
                    # no audio yet for this turn, or an interrupt still in flight: ask again
                    await asyncio.sleep(_INTERRUPT_RETRY_SECONDS)
                    break

    async def stream_segments(self, segments: list[str]) -> AsyncGenerator[tuple[int, bytes, float | None], None]:
        """Every segment sent up front as its own turn; yields (segment, audio, first-chunk ms)."""
        if self._socket is None:
            raise RuntimeError("TTSClient.open() must be called before stream_segments()")
        if not segments:
            return
        started = time.monotonic()
        for segment in segments:
            await self._send({"type": "Speak", "text": segment})
            await self._send({"type": "Flush"})
            self._outstanding += 1
        ended = 0
        first_chunk_seen = False
        while ended < len(segments):
            message = await self._socket.recv()
            if isinstance(message, bytes):
                if not message:
                    continue
                latency = None
                if not first_chunk_seen:
                    first_chunk_seen = True
                    latency = (time.monotonic() - started) * 1000
                yield ended, message, latency
            elif self._control(message) in _TURN_ENDED:
                ended += 1
        logger.info("TTS segments complete | segments=%d total_ms=%.0f",
                    len(segments), (time.monotonic() - started) * 1000)

    async def stream(self, text: str) -> AsyncGenerator[tuple[bytes, float | None], None]:
        async for _, chunk, latency in self.stream_segments([text]):
            yield chunk, latency
