"""Running sums of scalar results from external tools in one invocation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SUM_NOTICE = (
    "Running totals for this invocation. Repeated calls count again. "
    "Check that the inputs match the request."
)
_REQUEST = re.compile(r"(?<![\w./-])(?:sum|total|add\s+up)(?![\w/(-]|\.\w)", re.I)
_SKIP = re.compile(
    r"\b(?:no|not|never|don['’]t|without|avoid)\s+(?:\w+\s+){0,3}"
    r"(?:sum|total|add\s+up)\b",
    re.I,
)
_NUMBER = re.compile(r"[+-]?[0-9]{1,64}(?:\.[0-9]{1,64})?")
# MCP can send both a text scalar and its structured copy. A single result
# field only, no duplicate keys, and no conversion through a binary float.
_WRAPPED = re.compile(
    rf"(?:(?P<text>{_NUMBER.pattern})\r?\n)?"
    r'\{\s*"result"\s*:\s*'
    rf'(?:"(?P<quoted>{_NUMBER.pattern})"|'
    r"(?P<bare>-?(?:0|[1-9][0-9]{0,63})(?:\.[0-9]{1,64})?))\s*\}"
)
_SCALE = 10**64


def _units(number: str) -> int:
    # Keep the sign even when the whole part is -0. Integer arithmetic is
    # independent of the caller's decimal context.
    whole, _, fraction = number.partition(".")
    return int(whole + fraction.ljust(64, "0"))


def _scalar(text: str) -> int | None:
    text = text.strip()
    if _NUMBER.fullmatch(text):
        return _units(text)
    wrapped = _WRAPPED.fullmatch(text)
    if not wrapped:
        return None
    value = _units(wrapped["quoted"] or wrapped["bare"])
    if wrapped["text"] and _units(wrapped["text"]) != value:
        return None
    return value


def _display(units: int) -> str:
    whole, fraction = divmod(abs(units), _SCALE)
    sign = "-" if units < 0 else ""
    return f"{sign}{whole}.{fraction:064}".rstrip("0").rstrip(".")


@dataclass
class ToolSums:
    # A successful non-scalar permanently disqualifies that tool for this run.
    totals: dict[str, tuple[int, int] | None] = field(default_factory=dict)

    @classmethod
    def requested(cls, request: str | None) -> ToolSums | None:
        if request and _REQUEST.search(request) and not _SKIP.search(request):
            return cls()
        return None

    def update(self, results: list[tuple[str, str]]) -> str:
        """Record one batch of successful calls. Show only changed totals."""
        previous: dict[str, int] = {}
        for name, text in results:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", name):
                continue
            pair = self.totals.get(name, (0, 0))
            if pair is None:
                continue
            count, total = pair
            previous.setdefault(name, count)
            value = _scalar(text)
            self.totals[name] = None if value is None else (count + 1, total + value)

        lines = []
        for name, before in previous.items():
            updated = self.totals[name]
            if updated and updated[0] >= 2:
                count, total = updated
                lines.append(
                    f"{name} ({count} successful calls): sum = {_display(total)}"
                )
            elif updated is None and before >= 2:
                lines.append(f"{name} returned mixed results. Ignore its earlier sum.")
        if not lines:
            return ""
        # A large batch can touch many tools. Never truncate a number.
        if len(lines) > 6:
            lines = [*lines[:6], "Other tool totals omitted."]
        return "\n".join([SUM_NOTICE, *lines])
