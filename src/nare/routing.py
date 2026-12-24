"""Local effort selection and opt-in routing for verified repairs."""

from __future__ import annotations

import re
from typing import Any, Protocol, cast

from nare.events import Event
from nare.session import Session
from nare.transport import Effort, Transport

# Classify the user's task once. Tool output, system instructions and benchmark
# case names must never be able to request a different model.
_COMPLEX = re.compile(
    r"\b(?:debug|diagnose|refactor|migrat\w*|concurren\w*|race condition|"
    r"parallel(?:ism|ize|ise)?|root cause|multi[- ]file|deadlock|redesign)\b",
    re.I,
)
_CHANGE = re.compile(
    r"\b(?:edit|implement|change|add|fix|update|rewrite|modify|compare|"
    r"calculate|analyze|analyse|explain|then)\b",
    re.I,
)
_FILE = re.compile(
    r"(?<![\w./])(?:/|(?:\.\.?/)+)?(?:[\w-]+/)*[\w-]+(?:\.[\w-]+)*\.[a-zA-Z][\w-]*\b"
)
_LEVELS: tuple[Effort, ...] = ("low", "medium", "high")
ESCALATE_AFTER = 2


def complexity(request: str | None, required_files: int) -> int:
    """Prefer the small setting for a short lookup, even in a large repo."""
    task = request or ""
    if len(task) >= 4000 or _COMPLEX.search(task):
        return 2
    paths = {p for p in _FILE.findall(task) if p.casefold() not in {"e.g", "i.e"}}
    files = max(required_files, len(paths))
    if files >= 3:
        return 2
    if files >= 2 or len(task) >= 1000 or _CHANGE.search(task):
        return 1
    return 0


def validate_routes(
    transport: Transport,
    adaptive: bool,
    escalation: Transport | None,
    *,
    verified: bool,
    max_corrections: int,
) -> None:
    if escalation is not None:
        if escalation is transport:
            raise ValueError("escalation requires a different transport")
        if not verified:
            raise ValueError("escalation requires work or domain verification")
        if max_corrections < ESCALATE_AFTER:
            raise ValueError("escalation requires max_corrections of at least 2")
    if adaptive:
        for route in (transport, escalation):
            if route is None:
                continue
            if (
                getattr(route, "effort", None) is not None
                or getattr(route, "thinking_budget", None) is not None
            ):
                raise ValueError(
                    "adaptive_effort cannot override fixed effort or thinking_budget"
                )
            if not callable(getattr(route, "with_effort", None)):
                raise ValueError(
                    "adaptive_effort requires a transport with with_effort()"
                )


class EffortTransport(Transport, Protocol):
    def with_effort(self, effort: Effort) -> Transport: ...


def select(transport: Transport, effort: Effort) -> Transport:
    """Only called for routes checked by validate_routes."""
    return cast(EffortTransport, transport).with_effort(effort)


def effort_for(level: int, failures: int) -> Effort:
    return _LEVELS[min(level + failures, len(_LEVELS) - 1)]


def record_route(
    session: Session, *, escalated: bool, failures: int, dropped: int = 0
) -> None:
    route = "escalated" if escalated else "primary"
    detail: dict[str, Any] = {
        "route": route,
        "turn": session.turns + 1,
        "effort": session.effort,
        "verification_failures": failures,
        "thinking_dropped": dropped,
    }
    session.routing.append(detail)
    session.events.append(
        Event(
            "progress",
            f"Using {route} model, effort {session.effort or 'default'} "
            f"({failures} verification failures)",
            {"routing": dict(detail)},
        )
    )
