"""The gateway meters what a call spends, priced from the rate card, into the one metering log.

One event per metered quantity (vogon/gateway/metering/events.py: a CloudEvents 1.0 line), each with
the call, the customer, the provider, the interval it was used over, the quantity in its class's
unit, and its cost — and, from the same price, the metrics rows the dashboard sums:
- speech-to-text: the seconds of audio actually streamed (bytes sent over the encoding's rate);
- text-to-speech: the characters of every synthesis request, a retry included;
- phone: Twilio's own CallDuration on the completed status (seconds, billed in whole minutes); the
  media stream's window from the transport; a transfer's agent leg and conference participants;
- the gateway's own model calls: the barge judge (totalled), the front model and line detector.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from gateway_dependency_kit import MockVoiceTransport
from test_driver_end_call import _run

from vogon.gateway import metering
from vogon.gateway.jev import DecisionTrace
from vogon.gateway.metering import events
from vogon.gateway.metering.rate_card import API, RATE_CARD, UNPRICED
from vogon.gateway.pipeline.stt import STTSession
from vogon.gateway.pipeline.tts import TTSClient
from vogon.gateway.transport import barge_judge
from vogon.gateway_service import routes
from vogon.gateway_service.escalation.voice import LineRenders
from vogon_contract import EscalationOrder, ProcessEventsResponse

SESSION = metering.Session(session_id="call-1", customer_id="acme", workflow_id="acme/collections")
T0 = 1_764_590_000.0          # a wall-clock instant (2025-12-01)


class _Sink:
    def __init__(self):
        self.rows = []

    def emit(self, metric, workflow_id, value, **tags):
        self.rows.append((metric, workflow_id, value, tags))


@pytest.fixture()
def sink(monkeypatch):
    fake = _Sink()
    monkeypatch.setattr(metering, "metrics_sink", fake)
    return fake


def _events(path):
    return events.read(path)


def test_the_gateway_reads_its_packaged_card():
    assert metering.rate_card().version == "2026-12-01"


# ── the event format ────────────────────────────────────────────────────────────────────────

def test_every_event_meets_the_published_schema(sink, metering_log_file):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(events.SCHEMA_FILE.read_text())
    metering.meter_call(SESSION, {
        "stt": {"provider": "deepgram", "model": "flux-general-en", "seconds": 215.0},
        "tts": {"provider": "deepgram", "voice": "aura-2-thalia-en", "characters": 2354},
        "llm": [{"provider": "cerebras", "model": "gpt-oss-120b", "tag": "barge_judge", "calls": 2,
                 "input_tokens": 1400, "cached_tokens": 0, "output_tokens": 240}],
        "media_stream": {"seconds": 215.0, "started_at": T0, "ended_at": T0 + 215.0},
    }, start=T0, end=T0 + 216.0)
    written = _events(metering_log_file)
    assert {e["type"] for e in written} == {"metering.stt", "metering.tts", "metering.llm", "metering.telephony"}
    for event in written:
        jsonschema.validate(event, schema)


def test_an_event_says_whose_usage_it_is_and_when(sink, metering_log_file):
    metering.meter_stt(SESSION, model="flux-general-en", seconds=215.0, start=T0, end=T0 + 216.5)
    (event,) = _events(metering_log_file)
    data = event["data"]
    assert event["specversion"] == "1.0" and event["source"] == "voice-gateway" and event["subject"] == "acme"
    assert (data["session_id"], data["customer_id"], data["workflow_id"]) == ("call-1", "acme", "acme/collections")
    assert (data["phase"], data["service"], data["provider"], data["item"]) == ("live", "stt", "deepgram",
                                                                               "flux-general-en")
    assert data["start_time"] == events._rfc3339(T0) and data["end_time"] == events._rfc3339(T0 + 216.5)
    assert data["start_time"].endswith("Z") and data["end_time"][-5:] == ".500Z"
    assert data["duration_ms"] == 216_500 and event["time"] == data["end_time"]
    assert (data["quantity"], data["unit"], data["billed_quantity"]) == (215.0, "s", 215.0)
    assert data["cost_usd"] == pytest.approx(215 / 60 * 0.0065) and data["rate_card"] == "2026-12-01"


def test_a_malformed_event_is_refused_not_written(metering_log_file):
    price = metering.rate_card().audio_seconds("deepgram", "flux-general-en", 1.0)
    with pytest.raises(events.MeteringEventError):
        events.usage_event(source="voice-gateway", service="stt", session_id="c", customer_id="acme", workflow_id="w",
                           phase="live", provider="deepgram", item="flux-general-en", start=T0, end=T0 - 1,
                           quantity=1.0, price=price)
    with pytest.raises(events.MeteringEventError):
        events.usage_event(source="voice-gateway", service="fax", session_id="c", customer_id="acme", workflow_id="w",
                           phase="live", provider="deepgram", item="x", start=T0, end=T0, quantity=1.0, price=price)
    assert not metering_log_file.exists()


# ── speech-to-text: the audio streamed ──────────────────────────────────────────────────────

def test_stt_counts_the_seconds_of_audio_it_streamed():
    session = STTSession(on_interim=None, on_final=None, encoding="mulaw", sample_rate=8000)
    sent = []

    async def _send(chunk):
        sent.append(chunk)
    session._connection = SimpleNamespace(_send=_send)
    session._connected = True
    for _ in range(100):
        asyncio.run(session.send_audio(b"\xff" * 160))          # 20 ms of 8 kHz mulaw each
    assert session.audio_seconds == pytest.approx(2.0)
    session._connected = False
    asyncio.run(session.send_audio(b"\xff" * 8000))           # not sent: not billed
    assert session.audio_seconds == pytest.approx(2.0)


def test_linear16_audio_is_two_bytes_a_sample():
    session = STTSession(on_interim=None, on_final=None, encoding="linear16", sample_rate=16000)
    session._audio_bytes = 64000
    assert session.audio_seconds == pytest.approx(2.0)


# ── text-to-speech: every request's characters ──────────────────────────────────────────────

def test_tts_counts_the_characters_of_every_request_retries_included():
    client = TTSClient(voice="flux-test-en")

    class _Flux:
        async def stream(self, text):
            yield b"a", 10.0

        async def stream_segments(self, segments):
            yield 0, b"a", 10.0

    client._flux = _Flux()

    async def _speak():
        async for _ in client.stream("Hello there."):          # 12
            pass
        async for _ in client.stream("Hello there."):          # the same line again (a retry): billed again
            pass
        async for _ in client.stream_segments(["One.", "Two!"]):   # 4 + 4
            pass
    asyncio.run(_speak())
    assert client.characters == 32 and client.voice == "flux-test-en"


# ── what the driver writes at call end ──────────────────────────────────────────────────────

def test_a_calls_usage_becomes_priced_events_and_rows(sink, metering_log_file):
    prices = metering.meter_call(SESSION, {
        "stt": {"provider": "deepgram", "model": "flux-general-en", "seconds": 215.0},
        "tts": {"provider": "deepgram", "voice": "aura-2-thalia-en", "characters": 2354},
        "media_stream": {"seconds": 215.0, "started_at": T0 + 1, "ended_at": T0 + 216.0},
    }, start=T0, end=T0 + 216.0)
    assert [round(p.cost_usd, 4) for p in prices] == [0.0233, 0.0706, 0.0176]
    by_service = {e["data"]["service"]: e["data"] for e in _events(metering_log_file)}
    assert by_service["stt"]["quantity"] == 215.0 and by_service["stt"]["unit"] == "s"
    assert by_service["tts"]["quantity"] == 2354 and by_service["tts"]["unit"] == "{character}"
    stream = by_service["telephony"]
    assert (stream["item"], stream["quantity"], stream["billed_quantity"], stream["unit"]) == \
        ("media_stream_minute", 215.0, 240.0, "s")
    assert stream["duration_ms"] == 215_000                        # the stream's own window
    assert by_service["stt"]["duration_ms"] == 216_000             # the call's window
    assert {d["pricing"] for d in by_service.values()} == {RATE_CARD}
    # the dashboard's rows carry the same figures, from the same price
    costs = [(row[3]["service"], row[2]) for row in sink.rows if row[0] == "usage_cost_usd"]
    assert costs == [("stt", prices[0].cost_usd), ("tts", prices[1].cost_usd), ("telephony", prices[2].cost_usd)]


def test_a_voice_with_no_entry_is_written_unpriced_and_logged(sink, metering_log_file, caplog):
    price = metering.meter_tts(SESSION, voice="orpheus-1", characters=100, start=T0, end=T0)
    assert price.pricing == UNPRICED and price.cost_usd == 0.0
    (event,) = _events(metering_log_file)
    assert event["data"]["pricing"] == UNPRICED and "unpriced tts usage" in caplog.text


def test_the_barge_judges_calls_are_metered_as_model_calls(sink, metering_log_file):
    usage = barge_judge.JudgeUsage()
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"verdict": "yield"}'))],
        usage=SimpleNamespace(prompt_tokens=700, completion_tokens=120, prompt_tokens_details=None))
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: response)))
    original = barge_judge._client
    barge_judge._client = fake
    try:
        assert barge_judge.judge_json("s", "u", on_usage=usage.add) == {"verdict": "yield"}
        barge_judge.judge_json("s", "u", on_usage=usage.add)
    finally:
        barge_judge._client = original
    assert (usage.calls, usage.input_tokens, usage.output_tokens) == (2, 1400, 240)
    (price,) = metering.meter_call(SESSION, {"llm": [{
        "provider": "cerebras", "model": "gpt-oss-120b", "tag": "barge_judge", "calls": usage.calls,
        "input_tokens": usage.input_tokens, "cached_tokens": usage.cached_tokens,
        "output_tokens": usage.output_tokens}]}, start=T0, end=T0 + 60)
    assert price.cost_usd == pytest.approx((1400 * 0.35 + 240 * 0.75) / 1e6)
    (event,) = _events(metering_log_file)
    assert event["type"] == "metering.llm" and event["data"]["task"] == "barge_judge"
    assert event["data"]["tokens"] == {"input": 1400, "cached_input": 0, "output": 240}
    assert (event["data"]["quantity"], event["data"]["unit"]) == (1640, "{token}")
    cost_rows = [row for row in sink.rows if row[0] == "llm_cost_usd"]
    assert len(cost_rows) == 1 and cost_rows[0][3]["call_type"] == "barge_judge"
    assert cost_rows[0][3]["rate_card"] == "2026-12-01"


def test_the_gateways_own_decisions_calls_are_metered_at_the_apis_cost(sink, metering_log_file):
    record = DecisionTrace(tag="front_move", system_prompt="{}", messages=[], response="{}",
                           model="typesafe/jev", latency_ms=420.0, input_tokens=900, output_tokens=12,
                           cost_usd=0.00031, ts=T0 + 30)
    price = metering.record_decision_call(SESSION, record)
    assert (price.pricing, price.cost_usd) == (API, pytest.approx(0.00031))
    (event,) = _events(metering_log_file)
    assert (event["data"]["provider"], event["data"]["task"], event["data"]["duration_ms"]) == \
        ("openrouter", "front_move", 420)
    failed = DecisionTrace(tag="front_move", system_prompt="{}", messages=[], response="", model="typesafe/jev",
                           latency_ms=3000.0, error="TimeoutError: ")
    metering.record_decision_call(SESSION, failed)            # no usage returned: no event
    assert len(_events(metering_log_file)) == 1


def test_the_transfer_lines_count_their_characters():

    async def _render(text, voice):
        return b"mp3"

    async def _make():
        order = EscalationOrder(escalation_id="e1", targets=[], hold_message="Please hold.",
                                whisper_text="Caller wants help.", voicemail_script="", callback_message="")
        renders = LineRenders(order, "aura-2-thalia-en", render=_render)
        await asyncio.gather(*renders._tasks.values(), return_exceptions=True)
        return renders
    renders = asyncio.run(_make())
    assert renders.characters == sum(len(text) for text in renders.texts.values()) > 0


# ── the phone legs, from Twilio's callbacks ─────────────────────────────────────────────────

def test_a_completed_call_is_metered_from_twilios_call_duration(sink, metering_log_file, monkeypatch):
    monkeypatch.setattr(routes.time, "time", lambda: T0 + 300)
    rec = SimpleNamespace(tenant="acme", route="collections", call_id="call-9")
    routes._meter_call_leg(rec, {"CallStatus": "completed", "CallDuration": "215", "Direction": "outbound-api"})
    routes._meter_call_leg(rec, {"CallStatus": "completed", "CallDuration": "30", "Direction": "inbound"})
    outbound, inbound = (e["data"] for e in _events(metering_log_file))
    assert (outbound["session_id"], outbound["customer_id"], outbound["workflow_id"]) == \
        ("call-9", "acme", "acme/collections")
    assert (outbound["item"], outbound["quantity"], outbound["billed_quantity"]) == ("outbound_minute", 215.0, 240.0)
    assert outbound["duration_ms"] == 215_000 and outbound["end_time"] == events._rfc3339(T0 + 300)
    assert outbound["cost_usd"] == pytest.approx(4 * 0.014)
    assert (inbound["item"], inbound["billed_quantity"]) == ("inbound_local_minute", 60.0)


def test_a_transfer_meters_the_agent_leg_and_both_conference_participants(sink, metering_log_file, monkeypatch):
    rec = SimpleNamespace(tenant="acme", route="", call_id="call-9")

    class _Store:
        async def get_by_provider_id(self, sid):
            return rec if sid == "CA-caller" else None
    monkeypatch.setattr(routes, "store", lambda: _Store())
    now = T0 + 1000
    monkeypatch.setattr(routes.time, "time", lambda: now)
    state = SimpleNamespace(connected=True, hold_started_utc=now - 150, connected_utc=now - 100)

    async def _get(sid):
        return state
    monkeypatch.setattr(routes, "get_transfer", _get)
    asyncio.run(routes._meter_agent_leg("CA-caller", {"CallStatus": "completed", "CallDuration": "125",
                                                      "CallSid": "CA-agent"}))
    items = [(e["data"]["item"], e["data"]["billed_quantity"], e["data"]["duration_ms"])
             for e in _events(metering_log_file)]
    assert items == [("outbound_minute", 180.0, 125_000), ("conference_participant_minute", 180.0, 150_000),
                     ("conference_participant_minute", 120.0, 100_000)]
    assert {e["subject"] for e in _events(metering_log_file)} == {"acme"}


def test_an_agent_leg_still_ringing_is_not_metered(sink, metering_log_file):
    asyncio.run(routes._meter_agent_leg("CA-caller", {"CallStatus": "ringing"}))
    assert _events(metering_log_file) == []


# ── end to end: a call's teardown writes the events ─────────────────────────────────────────

def test_a_calls_teardown_writes_its_usage_events(sink, metering_log_file, monkeypatch):
    """A whole call through the real driver (the end-call harness): after the transport closes,
    its metered usage is priced and written under the call's id, customer and metrics label."""

    monkeypatch.setattr(MockVoiceTransport, "metered_usage", lambda self: {
        "stt": {"provider": "deepgram", "model": "flux-general-en", "seconds": 61.0},
        "tts": {"provider": "deepgram", "voice": "aura-2-thalia-en", "characters": 500},
        "media_stream": {"seconds": 61.0, "started_at": T0, "ended_at": T0 + 61.0}}, raising=False)
    _run(monkeypatch, ProcessEventsResponse(action="end_call", end_reason="NO_ANSWER"))
    written = {e["data"]["service"]: e for e in _events(metering_log_file)}
    assert set(written) == {"stt", "tts", "telephony"}
    assert {e["data"]["session_id"] for e in written.values()} == {"end-call-1"}
    assert written["telephony"]["data"]["billed_quantity"] == 120.0     # 61 s of media stream bills 2 minutes
    assert written["tts"]["data"]["cost_usd"] == pytest.approx(0.015)
    stt = written["stt"]["data"]
    assert stt["end_time"] >= stt["start_time"] and stt["duration_ms"] >= 0
