"""Rate cards: load the provider price list (rate_cards.yaml) and price one metered quantity.

This module imports nothing from either service, so the turn service and the voice gateway carry
the same file (data-plane/app/metering/rate_card.py and voice-gateway/vogon/gateway/metering/
rate_card.py; tests/test_rate_cards.py fails when they differ). Each service passes its own path.

A price is returned with how it was arrived at (``pricing``) and the card's ``version``; both go on
every cost row. Nothing is ever priced at a default rate: a model or voice with no entry is
``unpriced`` (cost 0) and the caller logs it as an error.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

RATE_CARD = "rate_card"
ESTIMATE = "rate_card_estimate"
API = "api"
DEDICATED = "dedicated"
SELF_HOSTED = "self_hosted"
UNPRICED = "unpriced"

_BASIS = {"list": RATE_CARD, "estimate": ESTIMATE, "api": API, "dedicated": DEDICATED, "self_hosted": SELF_HOSTED}
_PRICED_BASES = (RATE_CARD, ESTIMATE)


class RateCardError(ValueError):
    """The file is malformed: a missing version, an entry with neither id nor prefix, a priced entry
    without its rates. Raised at load, so a bad card stops the service instead of mispricing calls."""


@dataclass(frozen=True)
class Price:
    cost_usd: float
    pricing: str          # RATE_CARD | ESTIMATE | API | DEDICATED | SELF_HOSTED | UNPRICED
    version: str          # the card's version, stamped on the row
    entry: str = ""       # the id or prefix that matched ("" when none did)

    @property
    def unpriced(self) -> bool:
        return self.pricing == UNPRICED


_MATCHERS = ("id", "prefix", "contains")


@dataclass(frozen=True)
class _Entry:
    match: str            # id | prefix | contains
    pattern: str
    pricing: str
    rates: dict[str, float]

    def matches(self, name: str) -> bool:
        if self.match == "id":
            return name == self.pattern
        if self.match == "prefix":
            return name.startswith(self.pattern)
        return self.pattern in name

    @property
    def key(self) -> str:
        return {"id": self.pattern, "prefix": f"{self.pattern}*", "contains": f"*{self.pattern}*"}[self.match]


_REQUIRED_RATES = {
    "llm": ("input_per_1m", "cached_input_per_1m", "output_per_1m"),
    "speech_to_text": ("per_minute",),
    "text_to_speech": ("per_1k_characters",),
}


class RateCard:
    def __init__(self, data: dict[str, Any], *, path: str = ""):
        self.path = path
        version = data.get("version")
        if not version:
            raise RateCardError(f"{path}: the rate card has no version")
        self.version = str(version)
        self._sections: dict[str, dict[str, list[_Entry]]] = {}
        for section, required in _REQUIRED_RATES.items():
            self._sections[section] = {
                provider: [self._entry(section, provider, raw, required) for raw in (body or {}).get("models") or []]
                for provider, body in (data.get(section) or {}).items()}
        self._telephony: dict[str, dict[str, Any]] = {}
        for provider, body in (data.get("telephony") or {}).items():
            increment = int((body or {}).get("billing_increment_seconds") or 0)
            if increment <= 0:
                raise RateCardError(f"{path}: telephony.{provider} needs billing_increment_seconds")
            items = {}
            for item, raw in ((body or {}).get("items") or {}).items():
                if "per_minute" not in (raw or {}):
                    raise RateCardError(f"{path}: telephony.{provider}.{item} has no per_minute")
                items[item] = float(raw["per_minute"])
            self._telephony[provider] = {"increment": increment, "items": items}

    def _entry(self, section: str, provider: str, raw: dict, required: tuple[str, ...]) -> _Entry:
        where = f"{self.path}: {section}.{provider}"
        named = [matcher for matcher in _MATCHERS if matcher in raw]
        if len(named) != 1:
            raise RateCardError(f"{where}: each entry names exactly one of id, prefix or contains ({raw})")
        basis = str(raw.get("basis") or "list")
        if basis not in _BASIS:
            raise RateCardError(f"{where}: unknown basis {basis!r} (one of {sorted(_BASIS)})")
        pricing = _BASIS[basis]
        rates: dict[str, float] = {}
        if pricing in _PRICED_BASES:
            missing = [rate for rate in required if rate not in raw]
            if missing:
                raise RateCardError(f"{where}: entry {raw[named[0]]!r} is missing {missing}")
            rates = {rate: float(raw[rate]) for rate in required}
        return _Entry(match=named[0], pattern=str(raw[named[0]]), pricing=pricing, rates=rates)

    def _find(self, section: str, provider: str, name: str) -> _Entry | None:
        return next((entry for entry in self._sections[section].get(provider, []) if entry.matches(name)), None)

    def _unpriced(self) -> Price:
        return Price(0.0, UNPRICED, self.version)

    # ── pricing ──────────────────────────────────────────────────────────────────────────────

    def tokens(self, provider: str, model: str, *, input_tokens: int, cached_tokens: int = 0,
               output_tokens: int = 0, reported_cost: float | None = None) -> Price:
        """A model call. ``input_tokens`` is the whole prompt, cached tokens included; the cached
        part is priced at the cached rate, the rest at the input rate, the completion (reasoning
        included) at the output rate. An ``api`` entry takes ``reported_cost`` as it stands."""
        entry = self._find("llm", provider, model)
        if entry is None:
            return self._unpriced()
        if entry.pricing == API:
            if reported_cost is None:
                return self._unpriced()
            return Price(float(reported_cost), API, self.version, entry.key)
        if entry.pricing not in _PRICED_BASES:
            return Price(0.0, entry.pricing, self.version, entry.key)
        cached = max(0, min(int(cached_tokens), int(input_tokens)))
        fresh = int(input_tokens) - cached
        cost = (fresh * entry.rates["input_per_1m"] + cached * entry.rates["cached_input_per_1m"]
                + int(output_tokens) * entry.rates["output_per_1m"]) / 1_000_000
        return Price(cost, entry.pricing, self.version, entry.key)

    def audio_seconds(self, provider: str, model: str, seconds: float) -> Price:
        """Speech-to-text: the seconds of audio streamed to the provider."""
        entry = self._find("speech_to_text", provider, model)
        if entry is None:
            return self._unpriced()
        if entry.pricing not in _PRICED_BASES:
            return Price(0.0, entry.pricing, self.version, entry.key)
        return Price(max(0.0, seconds) / 60.0 * entry.rates["per_minute"], entry.pricing, self.version, entry.key)

    def characters(self, provider: str, voice: str, characters: int) -> Price:
        """Text-to-speech: the characters sent for synthesis (every request, a retry included)."""
        entry = self._find("text_to_speech", provider, voice)
        if entry is None:
            return self._unpriced()
        if entry.pricing not in _PRICED_BASES:
            return Price(0.0, entry.pricing, self.version, entry.key)
        return Price(max(0, int(characters)) / 1000.0 * entry.rates["per_1k_characters"], entry.pricing,
                     self.version, entry.key)

    def billed_minutes(self, provider: str, seconds: float) -> float:
        """The minutes a telephony leg is billed for: rounded UP to the provider's increment (a
        60-second increment bills 61 seconds as 2 minutes); a leg of 0 seconds bills nothing."""
        body = self._telephony.get(provider)
        if body is None or seconds <= 0:
            return 0.0
        increment = body["increment"]
        return math.ceil(seconds / increment) * increment / 60.0

    def telephony(self, provider: str, item: str, seconds: float) -> Price:
        """A telephony leg: ``item`` (outbound_minute, media_stream_minute, ...) for ``seconds``
        connected, billed in whole increments."""
        body = self._telephony.get(provider)
        if body is None or item not in body["items"]:
            return self._unpriced()
        minutes = self.billed_minutes(provider, seconds)
        return Price(minutes * body["items"][item], RATE_CARD, self.version, f"{provider}.{item}")


def load(path: str | Path) -> RateCard:
    """Read and validate a rate card file. Raises RateCardError (or OSError) on a bad or missing file."""
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise RateCardError(f"{path}: the rate card must be a mapping")
    return RateCard(data, path=str(path))
