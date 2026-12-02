"""Metering events: one record per metered quantity, in ONE format, appended to ONE file.

A metering event says what was USED, never what it cost: pricing is the billing worker's
(app/billing, after the call ends, from the one rate card there). Every process that measures
usage (the turn service, the post-call worker, both voice gateways) appends to the same log, so
lines from many calls and accounts interleave; the billing worker picks out one call's lines.

FORMAT — CloudEvents 1.0, JSON event format (https://github.com/cloudevents/spec), one event per
line (JSON Lines). It is the envelope usage-metering systems ingest (OpenMeter takes these events
as they are). The envelope:

    specversion      "1.0"
    id               unique per event (a uuid): a consumer de-duplicates on it
    source           the service that measured it ("data-plane", "post-call-worker", "voice-gateway")
    type             the class of usage: "metering.llm" | "metering.stt" | "metering.tts" | "metering.telephony"
                     | "metering.messaging"
    subject          the customer the usage belongs to (OpenMeter's convention for `subject`)
    time             when the usage ended (RFC 3339, UTC)
    datacontenttype  "application/json"
    dataschema       the schema of `data` (METERING_SCHEMA, metering_event.v2.schema.json beside this file)
    data             the measurement (below)

`data`, the same keys for every class (DATA_FIELDS; `null` where a key does not apply):

    session_id       the call (the gateway's and the turn service's call_id: the same id)
    customer_id      the account (the application's owner_id = the gateway's tenant)
    workflow_id      the metrics scope the call ran under
    phase            "live" (during the call) | "post_call" (the worker's jobs after it)
    service          llm | stt | tts | telephony | messaging (the type's last part)
    provider         whose service was used (fireworks, cerebras, openai, openrouter, deepgram, twilio, ...)
    item             what was used: the model, the voice, the phone item (outbound_minute, ...) or the
                     message item (sms_outbound)
    task             what it was for (the model call's tag: summary, review_rank, barge_judge, ...); "" when one thing
    start_time       when the usage began (RFC 3339, UTC)
    end_time         when it ended
    duration_ms      end_time - start_time, in whole milliseconds (computed here, never passed in)
    quantity         how much was used, in `unit` (a phone leg: the seconds connected, before any rounding)
    unit             one of UNITS, the same unit for the same kind of quantity everywhere
    tokens           an llm event's split: {"input", "cached_input", "output"} (cached_input is part of
                     input); null for the other classes. quantity = input + output.
    provider_reported_cost_usd
                     the cost the provider itself reported for this usage (OpenRouter returns one per
                     call), as measured; null when the provider reports none. The billing worker uses
                     it for a provider the rate card prices by its API.

Units (UCUM codes, as OpenTelemetry writes them): seconds of time "s" (audio streamed, phone legs,
media streams, conference participants), "{token}", "{character}", "{segment}" (a text message's
segments, as the provider counts them: what an SMS is billed by). Durations are milliseconds.

ONE FILE. Every process appends to the same file (MeteringLog): each event is a single os.write of
one complete line on a descriptor opened O_APPEND, which the kernel serializes on a local file
system, so lines from the turn service, the worker and the gateway never interleave. The path is
the service's METERING_LOG_PATH (default {storage_base}/metering/metering.jsonl).

THIS FILE IS SHARED. It imports nothing from either service: the voice gateway ships an identical
copy (vogon/gateway/metering/events.py), the Rust gateway a port (vogon-rust crates/metering), and
tests/test_rate_cards.py fails when the Python copies differ.
"""
from __future__ import annotations

import json
import math
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

SPEC_VERSION = "1.0"
DATA_CONTENT_TYPE = "application/json"
METERING_SCHEMA = "metering_event.v2.schema.json"
SCHEMA_FILE = Path(__file__).resolve().parent / "metering_event.v2.schema.json"

LLM, STT, TTS, TELEPHONY, MESSAGING = "llm", "stt", "tts", "telephony", "messaging"
SERVICES = (LLM, STT, TTS, TELEPHONY, MESSAGING)
TYPE_PREFIX = "metering."

LIVE, POST_CALL = "live", "post_call"
PHASES = (LIVE, POST_CALL)

SECONDS, TOKENS, CHARACTERS, SEGMENTS = "s", "{token}", "{character}", "{segment}"
UNITS = (SECONDS, TOKENS, CHARACTERS, SEGMENTS)
# the one unit each class measures in
UNIT_OF = {LLM: TOKENS, STT: SECONDS, TTS: CHARACTERS, TELEPHONY: SECONDS, MESSAGING: SEGMENTS}

DATA_FIELDS = ("session_id", "customer_id", "workflow_id", "phase", "service", "provider", "item", "task",
               "start_time", "end_time", "duration_ms", "quantity", "unit", "tokens", "provider_reported_cost_usd")


class MeteringEventError(ValueError):
    """An event that does not meet the format: a bug in the code that measured it."""


def _rfc3339(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


def usage_event(*, source: str, service: str, session_id: str, customer_id: str, workflow_id: str, phase: str,
                provider: str, item: str, start: float, end: float, quantity: float, task: str = "",
                tokens: dict | None = None, provider_reported_cost_usd: float | None = None,
                event_id: str | None = None) -> dict:
    """One metering event. ``start`` / ``end`` are wall-clock epoch seconds (time.time()). The unit
    is the class's (UNIT_OF): a caller cannot pick another. Raises MeteringEventError when the event
    would not meet the format."""
    if service not in SERVICES:
        raise MeteringEventError(f"unknown metered service {service!r} (one of {SERVICES})")
    event = {
        "specversion": SPEC_VERSION,
        "id": event_id or uuid.uuid4().hex,
        "source": source,
        "type": TYPE_PREFIX + service,
        "subject": customer_id,
        "time": _rfc3339(end),
        "datacontenttype": DATA_CONTENT_TYPE,
        "dataschema": METERING_SCHEMA,
        "data": {
            "session_id": session_id,
            "customer_id": customer_id,
            "workflow_id": workflow_id,
            "phase": phase,
            "service": service,
            "provider": provider,
            "item": item,
            "task": task,
            "start_time": _rfc3339(start),
            "end_time": _rfc3339(end),
            "duration_ms": int(round((end - start) * 1000)),
            "quantity": quantity,
            "unit": UNIT_OF[service],
            "tokens": tokens,
            "provider_reported_cost_usd": (None if provider_reported_cost_usd is None
                                           else float(provider_reported_cost_usd)),
        },
    }
    validate(event)
    return event


def validate(event: dict) -> None:
    """Raise MeteringEventError unless ``event`` meets the format above (the same rules as
    metering_event.v2.schema.json, checked without a schema library at write time)."""
    for key in ("specversion", "id", "source", "type", "subject", "time", "datacontenttype", "dataschema", "data"):
        if key not in event:
            raise MeteringEventError(f"metering event without {key!r}")
    data = event["data"]
    missing = [key for key in DATA_FIELDS if key not in data]
    if missing:
        raise MeteringEventError(f"metering event data without {missing}")
    if event["specversion"] != SPEC_VERSION or not event["id"] or not event["source"]:
        raise MeteringEventError("metering event envelope incomplete (specversion / id / source)")
    if data["service"] not in SERVICES or event["type"] != TYPE_PREFIX + data["service"]:
        raise MeteringEventError(f"metering event type {event['type']!r} does not match service {data['service']!r}")
    if data["phase"] not in PHASES:
        raise MeteringEventError(f"metering event phase {data['phase']!r} (one of {PHASES})")
    if data["unit"] != UNIT_OF[data["service"]]:
        raise MeteringEventError(f"{data['service']} is measured in {UNIT_OF[data['service']]!r}, not {data['unit']!r}")
    if not data["session_id"]:
        raise MeteringEventError("metering event without a session")
    if not data["provider"] or not data["item"]:
        raise MeteringEventError("metering event without a provider or an item")
    if event["subject"] != data["customer_id"]:
        raise MeteringEventError("metering event subject is not its customer")
    for key in ("quantity", "duration_ms"):
        value = data[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
            raise MeteringEventError(f"metering event {key} must be a finite number >= 0, got {value!r}")
    if data["end_time"] < data["start_time"]:
        raise MeteringEventError("metering event ends before it starts")
    if (data["tokens"] is None) != (data["service"] != LLM):
        raise MeteringEventError("tokens is the llm events' split, and only theirs")
    if data["tokens"] is not None:
        split = data["tokens"]
        if set(split) != {"input", "cached_input", "output"}:
            raise MeteringEventError(f"tokens split must be input / cached_input / output, got {sorted(split)}")
        if data["quantity"] != split["input"] + split["output"]:
            raise MeteringEventError("an llm event's quantity is its input + output tokens")
    reported = data["provider_reported_cost_usd"]
    if reported is not None and (not isinstance(reported, (int, float)) or isinstance(reported, bool)
                                 or not math.isfinite(reported) or reported < 0):
        raise MeteringEventError(f"provider_reported_cost_usd must be null or a finite number >= 0, got {reported!r}")


class MeteringLog:
    """The one metering file. ``write`` appends one event as one complete line in a single
    os.write on an O_APPEND descriptor (no buffered partial writes), so writers in other threads
    and processes never interleave inside a line. A failed or short write raises."""

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._fd: int | None = None

    def _descriptor(self) -> int:
        if self._fd is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
        return self._fd

    def write(self, event: dict) -> None:
        validate(event)
        line = (json.dumps(event, separators=(",", ":"), sort_keys=False) + "\n").encode("utf-8")
        with self._lock:
            written = os.write(self._descriptor(), line)
        if written != len(line):
            raise OSError(f"metering log {self.path}: short write ({written} of {len(line)} bytes)")

    def close(self) -> None:
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None


def read(path: str | os.PathLike) -> list[dict]:
    """Every event in a metering file, in the order written (for tests and reports)."""
    target = Path(path)
    if not target.exists():
        return []
    with target.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]
