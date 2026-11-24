"""The front line the TURN SERVICE composes (front_engine "turn"): the gateway asks no model. The
line arrives with the reply to the early end-of-turn signal (``offer``), is held until the hold
opens, is checked like every front line, and is nothing if the caller carried on speaking."""
from __future__ import annotations

import asyncio
import time

import pytest

from vogon.gateway import settings as gw_settings
from vogon.gateway.transport.front_source import FrontConfig, FrontModelSource, build_front_source


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setattr(gw_settings.settings, "front_min_gap_sec", 0.0)
    monkeypatch.setattr(gw_settings.settings, "front_engine", "turn")
    config = FrontConfig("", {"hold": ["One moment."]}, ["payment"])
    made = FrontModelSource(config, agent_name="Maya", lender_name="")

    async def never(_):
        raise AssertionError("the gateway asked a model: the turn service composes on this engine")
    monkeypatch.setattr(FrontModelSource, "_generate", lambda self, utterance: never(utterance))
    return made


def test_the_offered_line_plays_the_moment_the_hold_opens(source):
    async def scenario():
        source.prime("What's my rate?")                      # the early signal
        source.offer("What's my rate?", "Let me pull that up for you.")
        source.prime("What's my rate?")                      # the final: the same words, nothing restarts
        started = time.monotonic()
        return await source.hold_line(2.5, 2.5), time.monotonic() - started

    (text, audio_id), waited = asyncio.run(scenario())
    assert (text, audio_id) == ("Let me pull that up for you.", "front-1")
    assert waited < 0.1


def test_a_line_for_words_the_caller_went_on_from_never_plays(source):
    async def scenario():
        source.prime("I can't")
        source.prime("I can't pay today, I lost my job")       # the caller carried on: new words
        source.offer("I can't", "Let me take a look.")         # the reply to the first early signal, late
        return await source.hold_line(0.05, 0.05)

    text, _ = asyncio.run(scenario())
    assert text == "One moment.", "only the timed last resort is left; the stale line is dropped"


def test_no_line_offered_is_silence_until_the_last_resort(source):
    async def scenario():
        source.prime("Yes.")
        source.offer("Yes.", None)
        started = time.monotonic()
        return await source.hold_line(0.3, 0.3), time.monotonic() - started

    (text, _), waited = asyncio.run(scenario())
    assert text == "One moment." and 0.25 <= waited < 0.6


def test_a_final_with_no_early_signal_waits_for_the_last_resort_and_asks_no_model(source):
    async def scenario():
        source.prime("Yes.")                                 # the final primes; nothing will be offered
        started = time.monotonic()
        return await source.hold_line(0.3, 0.3), time.monotonic() - started

    (text, _), waited = asyncio.run(scenario())
    assert text == "One moment." and 0.25 <= waited < 0.6


def test_the_offered_line_is_checked_like_any_front_line(source):
    async def scenario():
        source.prime("I can pay today.")
        source.offer("I can pay today.", "Let me pull up that payment for you.")
        return await source.hold_line(0.05, 0.05)

    assert asyncio.run(scenario()) == ("", ""), "a line the guard refuses is silence, never swapped for a beat"
    assert source.metrics.get("front_guard_content") == 1


def test_a_resumed_caller_cancels_the_line(source):
    async def scenario():
        source.prime("What's my")
        source.offer("What's my", "Let me take a look.")
        source.cancel()                                      # UtteranceResumed
        source.prime("What's my rate on this?")
        return await source.hold_line(0.05, 0.05)

    assert asyncio.run(scenario())[0] == "One moment."


def test_the_source_is_built_without_a_model_key_or_a_prompt(monkeypatch, tmp_path):
    path = tmp_path / "front.yaml"
    path.write_text("must_not_say: [payment]\nbeats:\n  hold: ['One moment.']\n", encoding="utf-8")
    monkeypatch.setattr(gw_settings.settings, "front_engine", "turn")
    monkeypatch.setattr(gw_settings.settings, "front_model_enabled", True)
    monkeypatch.setattr(gw_settings.settings, "cerebras_api_key", "")
    monkeypatch.setattr(gw_settings.settings, "front_config_path", str(path))
    assert build_front_source(agent_name="Maya", lender_name="") is not None


def test_a_hold_ended_while_it_waits_for_a_line_admits_nothing(source, monkeypatch):
    """The answer arrived before any line did (a final with no early signal): the hold is ended while
    hold_line is still waiting. Nothing may be admitted, or the spacing rule counts a line nobody heard
    and withholds the next turn's."""
    monkeypatch.setattr(gw_settings.settings, "front_min_gap_sec", 6.0)

    async def scenario():
        source.prime("Yes.")
        waiting = asyncio.ensure_future(source.hold_line(2.5, 2.5))
        await asyncio.sleep(0.05)
        waiting.cancel()                                     # what the hold does when the answer arrives
        with pytest.raises(asyncio.CancelledError):
            await waiting
        source.prime("What's my rate?")
        source.offer("What's my rate?", "Let me pull that up for you.")
        return await source.hold_line(2.5, 2.5)

    assert asyncio.run(scenario()) == ("Let me pull that up for you.", "front-1")
