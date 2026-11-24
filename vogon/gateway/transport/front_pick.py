"""What the gateway may say while the desk works, chosen from one read of the
caller's line: silence, or a look-up line (front_pick.pick).

The tiers a domain artifact may still carry (beat, courtesy, repeat) are loaded
and linted as before but no rule here picks them: the read is trusted with
three facts about the caller's line and no longer with a prediction of the
desk's answer. See ``pick`` for the decision and its evidence.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

SILENCE, BEAT, LOOKUP, COURTESY, REPEAT = "silence", "beat", "lookup", "courtesy", "repeat"
# The silences the hold's timed beat may not cover (front_source.hold_line): the desk
# acknowledges distress in its own words, and nothing is owed across a goodbye.
DISTRESS_SILENCE = "rider:distress_defers_to_desk"
CLOSING_SILENCE = "rider:closing"
NO_BEAT_SILENCES = frozenset({DISTRESS_SILENCE, CLOSING_SILENCE})

# Below this confidence on the desk move, say nothing: mispredicting the move
# is exactly how a contradiction happens, so an unsure read must not speak.
DEFAULT_MOVE_FLOOR = 0.45

@dataclass(frozen=True)
class Pick:
    tier: str = SILENCE
    text: str = ""
    reason: str = ""




# A look-up line plays only on a confident yes to the one question the read is
# trusted with. Below this the timed neutral line covers the wait instead.
LOOKUP_BAR = 0.8


def pick(read, tiers: dict, rotate, *, has_spoken: bool = True,
         move_floor: float = DEFAULT_MOVE_FLOOR) -> Pick:
    """What the read earns: silence, or a look-up line. Nothing else.

    The read is no longer asked to predict how the desk's answer will open
    (decision 2026-11-24). That guess produced "Let me find that for you."
    after "No, I'm not paying today." and "Sorry about that." after "Hello?",
    and the short line it fed played in front of answers that were already on
    their way. What is left are three facts about the CALLER's line:

      closing       nothing is owed across a goodbye           -> silence, no timed line
      distress      the desk acknowledges it in its own words  -> silence, no timed line
      needs_lookup  the caller asked for something the agent has to go and find
                                                               -> a look-up line, at once

    Everything else picks nothing, and the hold's neutral line plays only if
    the answer is still not back at its deadline.

    ``rotate(key, pool)`` is supplied by the caller so spacing and
    non-repetition stay in one place (the source's own ledger). ``has_spoken``
    and ``move_floor`` are accepted for the callers that still pass them.
    """
    if read.rider("closing"):
        return Pick(SILENCE, "", CLOSING_SILENCE)
    if read.rider("distress"):
        return Pick(SILENCE, "", DISTRESS_SILENCE)
    if read.rider("needs_lookup", LOOKUP_BAR):
        pool = tiers.get("lookup") or []
        if pool:
            return Pick(LOOKUP, rotate("lookup", pool), "rider:needs_lookup")
    return Pick(SILENCE, "", "no_line")
