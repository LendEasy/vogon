"""Metering: what a call USES of the paid services the gateway drives, written to the metering log.

    events.py                       the metering event format (CloudEvents 1.0 lines) and the log writer
    metering_event.v2.schema.json   the format as a JSON Schema, for whoever reads the log

One event per metered quantity, in the metering log (settings.metering_log_path, default
{storage_base_path}/metering/metering.jsonl): the session, the customer, the provider, what was
used, the interval it was used over and how much, in its class's unit. The gateway never prices
usage: the application's billing worker prices a call's events after the call ends.

What is metered: speech-to-text seconds streamed, text-to-speech characters sent for synthesis
(retries included), phone legs and media streams in seconds connected, conference participants,
and the gateway's own model calls (the barge judge, the front model's generation and move, the
line detector). These helpers raise on a write failure: the caller logs it and carries on.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path

from vogon.gateway.metering import events
from vogon.gateway.metering.events import LIVE, LLM, STT, TELEPHONY, TTS, MeteringLog
from vogon.gateway.settings import settings

logger = logging.getLogger(__name__)

SOURCE = "voice-gateway"


@dataclass(frozen=True)
class Session:
    """Whom a metered quantity belongs to: the call (session_id, the turn service's call_id too),
    the customer (the tenant = the application's owner_id), and the call's metrics scope."""
    session_id: str
    customer_id: str
    workflow_id: str


def metering_log_path() -> str:
    return settings.metering_log_path or str(Path(settings.storage_base_path) / "metering" / "metering.jsonl")


_logs: dict[str, MeteringLog] = {}
_logs_lock = threading.Lock()


def metering_log() -> MeteringLog:
    """The one metering log of this process (at metering_log_path()), opened on first use."""
    path = metering_log_path()
    with _logs_lock:
        log = _logs.get(path)
        if log is None:
            log = _logs[path] = MeteringLog(path)
        return log


def _usage(session: Session, *, service: str, provider: str, item: str, quantity: float, start: float, end: float,
           task: str = "", tokens: dict | None = None, provider_reported_cost_usd: float | None = None) -> dict:
    event = events.usage_event(
        source=SOURCE, service=service, session_id=session.session_id, customer_id=session.customer_id,
        workflow_id=session.workflow_id, phase=LIVE, provider=provider, item=item, task=task, start=start, end=end,
        quantity=quantity, tokens=tokens, provider_reported_cost_usd=provider_reported_cost_usd)
    metering_log().write(event)
    return event


def meter_stt(session: Session, *, model: str, seconds: float, start: float, end: float,
              provider: str = "deepgram") -> dict:
    """Speech-to-text: the seconds of audio streamed to the provider between ``start`` and ``end``."""
    return _usage(session, service=STT, provider=provider, item=model, quantity=round(seconds, 3), start=start,
                  end=end)


def meter_tts(session: Session, *, voice: str, characters: int, start: float, end: float,
              provider: str = "deepgram") -> dict:
    """Text-to-speech: the characters sent for synthesis with one voice (every request, retries
    included) between ``start`` and ``end``."""
    return _usage(session, service=TTS, provider=provider, item=voice, quantity=int(characters), start=start,
                  end=end)


def meter_telephony(session: Session, *, item: str, seconds: float, start: float, end: float,
                    provider: str = "twilio") -> dict:
    """A phone leg: ``item`` (outbound_minute, media_stream_minute, ...) connected for ``seconds``.
    The quantity is the seconds used; billing applies the provider's rounding."""
    return _usage(session, service=TELEPHONY, provider=provider, item=item, quantity=round(max(0.0, seconds), 3),
                  start=start, end=end)


def meter_llm(session: Session, *, provider: str, model: str, tag: str, calls: int, input_tokens: int,
              cached_tokens: int, output_tokens: int, start: float, end: float,
              provider_reported_cost_usd: float | None = None) -> dict:
    """Model calls the gateway made itself — one call (a Jev decision) or a call's total (the barge
    judge's, the front model's generation, ``calls`` of them) — as one event."""
    return _usage(session, service=LLM, provider=provider, item=model or "unknown", task=tag,
                  quantity=int(input_tokens) + int(output_tokens), start=start, end=end,
                  tokens={"input": int(input_tokens), "cached_input": int(cached_tokens),
                          "output": int(output_tokens)},
                  provider_reported_cost_usd=provider_reported_cost_usd)


def record_decision_call(session: Session, record) -> dict | None:
    """One of the gateway's own decisions calls (vogon.gateway.jev.DecisionTrace: the front model's
    move, the line detector's recording question) on OpenRouter, over its own interval, with the
    cost OpenRouter reported. A call that failed for good returned no usage: no event."""
    if record.error and not (record.input_tokens or record.output_tokens):
        return None
    end = float(record.ts)
    return meter_llm(session, provider="openrouter", model=record.model or "", tag=record.tag, calls=1,
                     input_tokens=int(record.input_tokens or 0), cached_tokens=int(record.cached_tokens or 0),
                     output_tokens=int(record.output_tokens or 0),
                     start=end - max(0.0, float(record.latency_ms or 0.0)) / 1000.0, end=end,
                     provider_reported_cost_usd=record.cost_usd)


def meter_call(session: Session, usage: dict, *, start: float, end: float) -> list[dict]:
    """Write a call's transport usage (BaseTransport.metered_usage): one event each for the STT
    seconds, the TTS characters, the model-call totals (all over the call, ``start`` to ``end``) and
    the media stream (over its own window), whichever the call used."""
    written = []
    if "stt" in usage:
        stt = usage["stt"]
        written.append(meter_stt(session, model=stt["model"], seconds=stt["seconds"], provider=stt["provider"],
                                 start=start, end=end))
    if "tts" in usage:
        tts = usage["tts"]
        written.append(meter_tts(session, voice=tts["voice"], characters=tts["characters"], provider=tts["provider"],
                                 start=start, end=end))
    for model_calls in usage.get("llm", []):
        written.append(meter_llm(session, start=start, end=end, **model_calls))
    if "media_stream" in usage:
        stream = usage["media_stream"]
        written.append(meter_telephony(session, item="media_stream_minute", seconds=stream["seconds"],
                                       start=stream["started_at"], end=stream["ended_at"]))
    return written


__all__ = ["Session", "meter_call", "meter_llm", "meter_stt", "meter_telephony", "meter_tts", "metering_log",
           "record_decision_call"]
