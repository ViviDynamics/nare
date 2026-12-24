"""Degenerate output: a reply whose tail is one span repeated.

A model that loops writes the same span until it reaches its output cap. This
rule recognises that while the reply still streams, so a transport can stop
reading, and on a reply that has finished, so a transport can report it. The
loop then corrects the turn instead of waiting for the cap.

Short spans that repeat with only their digits changing are caught too,
because a loop that counts upward is the same failure.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

# Short loops need at least eight copies even at the longest period.
REPEAT_SPAN = 2048
MAX_PERIOD = 256
# A model can also repeat a whole passage. Require eight complete copies
# and compare them verbatim, so distinct numbered sections stay distinct.
MAX_PASSAGE = 4096
MIN_COPIES = 8
# The same test over the text with each run of digits folded to one digit, and
# over twice the span, catches a loop that only counts.
COUNTING_SPAN = 2 * REPEAT_SPAN
_DIGITS = re.compile(r"[0-9]+")
# A stream is checked again only after this many new characters, not per delta.
CHECK_CHARS = 256
# Keep enough tail for every check when trimming the stream buffer.
_KEEP = max(2 * COUNTING_SPAN, MIN_COPIES * MAX_PASSAGE)


def degenerate(text: str) -> bool:
    """True for repeated passages, interrupted short loops and counting loops."""
    if len(text) <= REPEAT_SPAN:
        return False
    if _periodic(text, REPEAT_SPAN, MAX_PERIOD):
        return True
    if _periodic(text, MAX_PASSAGE, MAX_PASSAGE):
        return True
    # An occasional different line can break every exact match. Require the
    # current tail to be a short loop itself, and non-overlapping copies of
    # its last 128 characters to cover at least 14/16 of the last 2,048.
    if _periodic(text, 256, 32) and text.count(text[-128:], -REPEAT_SPAN) >= 14:
        return True
    # A phrase may change separators before settling into a fixed cycle.
    # Require eight exact copies at the end and the same fragment throughout
    # the window. Repeated headers in otherwise distinct records aren't enough.
    if _periodic(text, 512, 96):
        tail = text[-REPEAT_SPAN:]
        # Sample across a cycle so a chunk boundary inside a separator
        # doesn't hide the phrase. Each count uses disjoint matches.
        for start in range(-128, -32, 16):
            phrase = tail[start : start + 32]
            if all(
                tail.count(phrase, i, i + 512) >= 5 for i in range(0, REPEAT_SPAN, 512)
            ):
                return True
    counting = _DIGITS.sub("0", text[-2 * COUNTING_SPAN :])
    return _periodic(counting, COUNTING_SPAN, MAX_PERIOD)


def _periodic(text: str, span: int, limit: int) -> bool:
    # Find the nearest earlier copy of the suffix, allowing overlap. The
    # suffix covers at least one full period, so its offset gives the cycle
    # length without trying thousands of shifts in Python.
    if len(text) <= span:
        return False
    start = text.rfind(text[-span:], -span - limit, -1)
    if start == -1:
        return False
    period = len(text) - span - start
    # Each match covers its span plus the first copy, one period earlier.
    required = (MIN_COPIES - 1) * period
    if span >= required:
        return True
    return (
        len(text) >= required + period
        and text[-required:] == text[-required - period : -period]
    )


class RepetitionWatch:
    """Checks one stream of text as its fragments arrive.

    feed returns True at a check where the tail has degenerated. The watch
    keeps only the tail the rule reads, so a long reply costs no more memory
    than a short one. A transport keeps one watch per stream it reads (reply
    text and reasoning are separate streams).
    """

    def __init__(self) -> None:
        self._tail = ""
        self._seen = 0
        self._checked = 0

    def feed(self, fragment: str) -> bool:
        if not fragment:
            return False
        self._tail += fragment
        if len(self._tail) > 2 * _KEEP:
            self._tail = self._tail[-_KEEP:]
        self._seen += len(fragment)
        if self._seen - self._checked < CHECK_CHARS:
            return False
        self._checked = self._seen
        return degenerate(self._tail)


def looping(content: Iterable[dict[str, Any]]) -> bool:
    """True when a finished reply's text or reasoning blocks are degenerate."""
    for block in content:
        kind = block.get("type")
        value = block.get("text") if kind == "text" else None
        if kind == "thinking":
            value = block.get("thinking")
        if isinstance(value, str) and degenerate(value):
            return True
    return False
