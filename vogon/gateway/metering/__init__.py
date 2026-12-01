"""Metering: price what the gateway spends on a call from the rate card and record it.

    rate_cards.yaml              the rate card (versioned; rate_card.py loads and prices from it)
    events.py                    the metering event format (CloudEvents 1.0 lines) and the log writer
    metering_event.v1.schema.json  the format as a JSON Schema, for whoever reads the log

Every metered quantity is recorded twice from ONE price, so the two can never disagree:

- one event in the metering log (events.py; settings.metering_log_path, default
  {storage_base_path}/metering/metering.jsonl): the session, the customer, the provider, the
  interval it was used over, the quantity in its class's unit, the cost;
- the metrics rows the dashboard sums (`usage_quantity` / `usage_cost_usd`, and `llm_*` for model calls).

What is metered: speech-to-text seconds streamed, text-to-speech characters sent for synthesis
(retries included), phone legs and media streams in seconds (billed in whole minutes), conference
participants, and the gateway's own model calls (the barge judge, the front model, the line
detector). A quantity the card cannot price is written at cost 0, tagged `unpriced`, and logged as
an error. These helpers raise on a write failure: the caller logs it and carries on.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from vogon.gateway.metering import events
from vogon.gateway.metering.events import LIVE, LLM, STT, TELEPHONY, TTS, UNIT_OF, MeteringLog
from vogon.gateway.metering.rate_card import Price, RateCard, load
from vogon.gateway.metrics.sink import metrics_sink
from vogon.gateway.settings import settings

logger = logging.getLogger(__name__)

PACKAGED_CARD = str(Path(__file__).resolve().parent / "rate_cards.yaml")
SOURCE = "voice-gateway"


@dataclass(frozen=True)
class Session:
    """Whom a metered quantity belongs to: the call (session_id, the turn service's call_id too),
    the customer billed (the tenant = the application's owner_id), and the call's metrics scope."""
    session_id: str
    customer_id: str
    workflow_id: str


@lru_cache(maxsize=4)
def _card(path: str) -> RateCard:
    card = load(path)
    logger.info("rate card %s loaded from %s", card.version, path)
    return card


def rate_card() -> RateCard:
    """The rate card at settings.rate_cards_path (empty: the copy packaged beside this module), read
    once per path. A missing or malformed file raises: the gateway must not price calls at a
    default it made up."""
    return _card(settings.rate_cards_path or PACKAGED_CARD)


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
           price: Price, billed_quantity: float | None = None, task: str = "", tokens: dict | None = None) -> Price:
    if price.unpriced:
        logger.error("unpriced %s usage: no rate card entry for provider=%r item=%r (call %s, card %s)",
                     service, provider, item, session.session_id, price.version)
    metering_log().write(events.usage_event(
        source=SOURCE, service=service, session_id=session.session_id, customer_id=session.customer_id,
        workflow_id=session.workflow_id, phase=LIVE, provider=provider, item=item, task=task, start=start, end=end,
        quantity=quantity, billed_quantity=billed_quantity, price=price, tokens=tokens))
    if service != LLM:
        tags = dict(instance_id=session.session_id, service=service, provider=provider, item=item,
                    unit=UNIT_OF[service], pricing=price.pricing, rate_card=price.version)
        metrics_sink.emit("usage_quantity", session.workflow_id, float(quantity), **tags)
        metrics_sink.emit("usage_cost_usd", session.workflow_id, float(price.cost_usd), **tags)
    return price


def meter_stt(session: Session, *, model: str, seconds: float, start: float, end: float,
              provider: str = "deepgram") -> Price:
    """Speech-to-text: the seconds of audio streamed to the provider between ``start`` and ``end``."""
    return _usage(session, service=STT, provider=provider, item=model, quantity=round(seconds, 3), start=start,
                  end=end, price=rate_card().audio_seconds(provider, model, seconds))


def meter_tts(session: Session, *, voice: str, characters: int, start: float, end: float,
              provider: str = "deepgram") -> Price:
    """Text-to-speech: the characters sent for synthesis with one voice (every request, retries
    included) between ``start`` and ``end``."""
    return _usage(session, service=TTS, provider=provider, item=voice, quantity=int(characters), start=start,
                  end=end, price=rate_card().characters(provider, voice, characters))


def meter_telephony(session: Session, *, item: str, seconds: float, start: float, end: float,
                    provider: str = "twilio") -> Price:
    """A phone leg: ``item`` (outbound_minute, media_stream_minute, ...) connected for ``seconds``.
    The quantity is the seconds used; billed_quantity the seconds the provider bills (rounded up to
    its increment: 215 s used, 240 s billed)."""
    card = rate_card()
    seconds = max(0.0, float(seconds))
    return _usage(session, service=TELEPHONY, provider=provider, item=item, quantity=round(seconds, 3),
                  billed_quantity=round(card.billed_minutes(provider, seconds) * 60.0, 3), start=start, end=end,
                  price=card.telephony(provider, item, seconds))


def meter_llm(session: Session, *, provider: str, model: str, tag: str, calls: int, input_tokens: int,
              cached_tokens: int, output_tokens: int, start: float, end: float,
              reported_cost: float | None = None, latency_ms: float | None = None) -> Price:
    """Model calls the gateway made itself — one call, or a total over the call (the barge judge,
    ``calls`` of them): one metering event, and the token and cost rows of the model-call metrics
    (llm_*), tagged with the call tag. A latency row only for a single call (``latency_ms``)."""
    price = rate_card().tokens(provider, model, input_tokens=input_tokens, cached_tokens=cached_tokens,
                               output_tokens=output_tokens, reported_cost=reported_cost)
    _usage(session, service=LLM, provider=provider, item=model or "unknown", task=tag,
           quantity=int(input_tokens) + int(output_tokens), start=start, end=end, price=price,
           tokens={"input": int(input_tokens), "cached_input": int(cached_tokens), "output": int(output_tokens)})
    tags = dict(agent_id="", call_type=tag, instance_id=session.session_id, pricing=price.pricing,
                rate_card=price.version, model=model, provider=provider, calls=str(calls))
    if latency_ms is not None:
        metrics_sink.emit("llm_latency_ms", session.workflow_id, float(latency_ms), **tags)
    metrics_sink.emit("llm_input_tokens", session.workflow_id, float(input_tokens), **tags)
    metrics_sink.emit("llm_output_tokens", session.workflow_id, float(output_tokens), **tags)
    metrics_sink.emit("llm_cached_tokens", session.workflow_id, float(cached_tokens), **tags)
    metrics_sink.emit("llm_cost_usd", session.workflow_id, price.cost_usd, **tags)
    return price


def record_decision_call(session: Session, record) -> Price:
    """One of the gateway's own decisions calls (vogon.gateway.jev.DecisionTrace: the front model's
    move, the line detector's recording question), on OpenRouter: priced from the card (the API's
    own reported cost) and written as one metering event over the call's own interval. The metrics
    rows are the caller's (the decision metrics carry the same price). A call that failed for good
    returned no usage: priced, no event."""
    provider = "openrouter"
    price = rate_card().tokens(provider, record.model or "", input_tokens=record.input_tokens or 0,
                               cached_tokens=record.cached_tokens or 0, output_tokens=record.output_tokens or 0,
                               reported_cost=record.cost_usd)
    if record.error and not (record.input_tokens or record.output_tokens):
        return price
    end = float(record.ts)
    start = end - max(0.0, float(record.latency_ms or 0.0)) / 1000.0
    input_tokens, output_tokens = int(record.input_tokens or 0), int(record.output_tokens or 0)
    return _usage(session, service=LLM, provider=provider, item=record.model or "unknown", task=record.tag,
                  quantity=input_tokens + output_tokens, start=start, end=end, price=price,
                  tokens={"input": input_tokens, "cached_input": int(record.cached_tokens or 0),
                          "output": output_tokens})


def meter_call(session: Session, usage: dict, *, start: float, end: float) -> list[Price]:
    """Write a call's transport usage (BaseTransport.metered_usage): one event each for the STT
    seconds, the TTS characters, the barge judge's model calls (all over the call, ``start`` to
    ``end``) and the media stream (over its own window), whichever the call used."""
    prices = []
    if "stt" in usage:
        stt = usage["stt"]
        prices.append(meter_stt(session, model=stt["model"], seconds=stt["seconds"], provider=stt["provider"],
                                start=start, end=end))
    if "tts" in usage:
        tts = usage["tts"]
        prices.append(meter_tts(session, voice=tts["voice"], characters=tts["characters"], provider=tts["provider"],
                                start=start, end=end))
    for model_calls in usage.get("llm", []):
        prices.append(meter_llm(session, start=start, end=end, **model_calls))
    if "media_stream" in usage:
        stream = usage["media_stream"]
        prices.append(meter_telephony(session, item="media_stream_minute", seconds=stream["seconds"],
                                      start=stream["started_at"], end=stream["ended_at"]))
    return prices


__all__ = ["Price", "RateCard", "Session", "meter_call", "meter_llm", "meter_stt", "meter_telephony", "meter_tts",
           "metering_log", "rate_card", "record_decision_call"]
