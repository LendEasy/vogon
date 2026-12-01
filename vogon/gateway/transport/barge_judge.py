"""The gateway-owned barge judge — one small, self-contained LLM client.

Decision D1 (voice-gateway-phase1-standalone.md §8): the semantic barge
verdict stays ON the gateway's latency path, as the gateway's own client —
this module talks to Cerebras directly and imports nothing from the
reasoning side (app.llm / app.pipeline are gone from the gateway tree).

Synchronous BY DESIGN: the transport runs it in an executor under the
explicit ``semantic_barge_llm_timeout_ms`` cap — this call gates an audio
cut and is never allowed to block unboundedly. Every failure returns to the
caller as an exception; the caller's fallback is ABSORB (when unsure, keep
speaking).
"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable

from cerebras.cloud.sdk import Cerebras

from vogon.gateway.settings import settings

logger = logging.getLogger(__name__)

_client = None


def _cerebras():
    global _client
    if _client is None:
        _client = Cerebras(api_key=settings.cerebras_api_key,
                           timeout=max(.05, settings.semantic_barge_llm_timeout_ms / 1000),
                           max_retries=0)
    return _client


class JudgeUsage:
    """What the judge spent over one call (tokens and calls), added from the executor threads it
    runs in and read by the transport at close (metered_usage → vogon/gateway/metering). A call
    cut off by the client timeout reports no usage, so it is not counted."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls = 0
        self.input_tokens = 0
        self.cached_tokens = 0
        self.output_tokens = 0

    def add(self, input_tokens: int, cached_tokens: int, output_tokens: int) -> None:
        with self._lock:
            self.calls += 1
            self.input_tokens += input_tokens
            self.cached_tokens += cached_tokens
            self.output_tokens += output_tokens


def judge_json(system: str, user: str, *, max_tokens: int = 256,
               on_usage: Callable[[int, int, int], None] | None = None) -> dict:
    """One JSON-mode completion; returns the parsed object. Raises on any
    failure — the caller owns the fallback. ``on_usage(input, cached, output)``
    receives the response's token counts, before the answer is parsed."""
    resp = _cerebras().chat.completions.create(
        model=settings.cerebras_model,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}],
        max_tokens=max_tokens,
        temperature=0,
        response_format={"type": "json_object"},
    )
    if on_usage is not None:
        usage = getattr(resp, "usage", None)
        details = getattr(usage, "prompt_tokens_details", None)
        on_usage(int(getattr(usage, "prompt_tokens", 0) or 0), int(getattr(details, "cached_tokens", 0) or 0),
                 int(getattr(usage, "completion_tokens", 0) or 0))
    return json.loads(resp.choices[0].message.content)
