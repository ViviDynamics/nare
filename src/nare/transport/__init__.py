"""The transport layer: nare's bottom layer.

Everything vendor-shaped lives below this line — wire format, tool schema
translation, sampling parameters, retry policy, and stop_reason and usage
normalization. Everything above it is the loop, the tools, approval, and events.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from time import time as _now_seconds
from typing import TYPE_CHECKING, Any, Literal, Protocol

import httpx2

from nare.session import Message, Usage

if TYPE_CHECKING:
    from nare.accounting import Prices

# Every environment variable a transport, or a vendor SDK below one, reads a
# credential from. bash runs without them unless the policy opts in: a command
# the model writes is not one of nare's own requests. A transport that reads a
# new credential adds it here; a test fails until it does.
CREDENTIAL_ENV = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        # Vanik AI, production and staging.
        "VANIK_API_KEY",
        "VANIK_STAGING_API_KEY",
        # Claude on Bedrock: the static keys, the session token (and its legacy
        # name), the bearer token, and the variables that point the chain at a
        # token file or a container credential. The files themselves are not
        # env, so they stay readable; see docs/contract.md.
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SECURITY_TOKEN",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    }
)

StopReason = Literal[
    "end_turn",
    "tool_use",
    "max_tokens",
    "stop_sequence",
    "refusal",
    "repetition",
    "schema_violation",
]

# The levels Anthropic documents for output_config.effort. Not every model
# takes every level; one that does not answers with its own error. The openai
# rail passes the value through, and its meaning there is the server's.
Effort = Literal["low", "medium", "high", "xhigh", "max"]
EFFORTS: tuple[Effort, ...] = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


# The clock request timing is read from. Monotonic, so a step of the wall
# clock never makes a request look negative or long. Looked up at each read,
# so a test replaces it here and every rail follows.
clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class Timing:
    """How long one model request took, in seconds from when it was sent.

    `headers_seconds` is to the response headers, `first_token_seconds` to the
    first streamed chunk that carries generated content (text, reasoning or a
    tool call, never a role-only or bookkeeping chunk), and `total_seconds` to
    the last byte of the response. Null is a time the rail or mode cannot
    measure: an unstreamed body has no first token apart from the rest of it.

    It is the attempt that answered: a failed attempt, the backoff before a
    resend, a capacity wait and an admission wait all come before `sent`.
    """

    headers_seconds: float | None = None
    first_token_seconds: float | None = None
    total_seconds: float | None = None

    def wire(self, *, final_usage: bool = True) -> dict[str, float | None]:
        """The `cost` event's `detail.timing`. `generation_seconds` is total
        minus first token, the window the request's `output` tokens were
        decoded in. It is null without both times, and when `final_usage` is
        false: a reply nare stopped for repetition never got its final usage,
        so its output count would not pair with the window."""
        generation = (
            max(self.total_seconds - self.first_token_seconds, 0.0)
            if final_usage
            and self.total_seconds is not None
            and self.first_token_seconds is not None
            else None
        )
        return {
            "headers_seconds": _seconds(self.headers_seconds),
            "first_token_seconds": _seconds(self.first_token_seconds),
            "total_seconds": _seconds(self.total_seconds),
            "generation_seconds": _seconds(generation),
        }


def _seconds(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


GENERATED_ATTR = "_nare_generated"


class RequestClock:
    """Times one request attempt. Made just before the request is sent; each
    mark keeps its first reading, so a rail calls it on every chunk."""

    def __init__(self) -> None:
        self._sent = clock()
        self._headers: float | None = None
        self._first: float | None = None
        self._total: float | None = None

    def headers(self) -> None:
        if self._headers is None:
            self._headers = clock() - self._sent

    def token(self) -> None:
        if self._first is None:
            self._first = clock() - self._sent

    @asynccontextmanager
    async def track_stream(self) -> AsyncGenerator[None, None]:
        """A tool argument can be the first generated token. It never becomes
        a public delta, but a dropped stream still has unreported usage.
        Preserve the original exception so the retry classifier sees it."""
        try:
            yield
        except (Exception, asyncio.CancelledError) as exc:
            if self._first is not None:
                with suppress(AttributeError):
                    setattr(exc, GENERATED_ATTR, True)
            raise

    def done(self) -> None:
        """The last byte arrived (or the rail stopped reading)."""
        if self._total is None:
            self._total = clock() - self._sent

    def timing(self) -> Timing:
        self.done()
        return Timing(self._headers, self._first, self._total)


@dataclass(frozen=True)
class Reply:
    content: list[dict[str, Any]]
    tool_calls: list[ToolCall]
    usage: Usage
    stop_reason: StopReason
    cost: float | None = None
    # Set by a rail that measured the request; None from one that did not
    # (a caller's own transport), which the cost event reports as null.
    timing: Timing | None = None
    # Raw argument lengths in tool-call order, including incomplete JSON.
    argument_chars: list[int] | None = None


@dataclass(frozen=True)
class Delta:
    kind: Literal["progress", "thinking"]
    text: str


# Statuses that say "not now" rather than "not this": rate limited, a gateway
# that lost its upstream or timed out, a service unavailable or overloaded
# (529 is Anthropic's), and an edge proxy whose origin sent no first byte in
# time (524, a CDN's origin timeout, as safe to resend as a 504). 500 is not
# here: behind a proxy it is as often a translation failure that resending
# repeats.
RETRY_STATUSES = frozenset({429, 502, 503, 504, 524, 529})

TransientReason = Literal["timeout", "connection", "stream", "status", "overloaded"]


@dataclass(frozen=True)
class Transient:
    """Why a failed model request is worth resending as it was."""

    reason: TransientReason
    status: int | None = None
    retry_after: float | None = None


class ProviderStatusError(RuntimeError):
    """A provider answered a model request with an HTTP error status."""

    # When set by a structured provider, this replaces substring matching.
    capacity_marker: str | None

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        retry_after: str | None = None,
        code: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_headers = {
            k.lower(): v
            for k, v in (headers or {}).items()
            if k.lower() in ("retry-after", "retry-after-ms", "x-should-retry")
        }
        self.retry_after = retry_after or self.retry_headers.get("retry-after")
        self.code = code


def context_rejection(exc: Exception) -> bool:
    """Only an explicit input refusal. Error text may quote the prompt."""
    if (
        getattr(exc, "status_code", None) not in (400, 422)
        or _retry_hint(exc) == "false"
    ):
        return False
    if isinstance(exc, ProviderStatusError):
        return exc.code in (
            "context_length_exceeded",
            "context_window_exceeded",
            "prompt_too_long",
        )
    # The Messages SDK exposes the error object or its enclosing response.
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        return False
    error = body.get("error", body)
    return (
        isinstance(error, dict)
        and error.get("type") == "invalid_request_error"
        and isinstance(error.get("message"), str)
        and error["message"].startswith("prompt is too long:")
    )


# A capacity refusal: the provider turned the request away before dispatch, so
# no model output and no charge exist. It is admission, not a failed attempt,
# and it is queued on its own rail (loop.CapacityQueue), never spent from the
# request retry budget. A transport can classify its own structured response
# or declare the statuses (429 by default) on which to look for markers.
CAPACITY_STATUS = 429


@dataclass(frozen=True)
class Capacity:
    """A failure the provider raised as a capacity refusal, and its marker."""

    marker: str
    retry_after: float | None = None
    status: int = CAPACITY_STATUS


def capacity_refusal(
    exc: BaseException,
    markers: tuple[str, ...],
    *,
    emitted: bool,
    statuses: tuple[int, ...] | None = (CAPACITY_STATUS,),
) -> Capacity | None:
    """Whether `exc` is a capacity refusal that may be queued.

    `emitted` says the attempt already handed anything to the caller (a stream
    item). Once a response has started it is never queued, whatever it says.
    `statuses` lists the HTTP errors eligible for queueing. With None the
    transport decides by structured marker alone and text is never matched.
    """
    if emitted or not markers:
        return None
    current: BaseException | None = exc
    while current is not None:
        status = getattr(current, "status_code", None)
        if type(status) is int and (statuses is None or status in statuses):
            if (
                not 400 <= status <= 599
                or status in (401, 403)
                or _retry_hint(current) == "false"
                or _quota(current, status)
            ):
                return None
            if statuses is None or hasattr(current, "capacity_marker"):
                marker = getattr(current, "capacity_marker", None)
                if isinstance(marker, str) and marker in markers:
                    return Capacity(marker, _retry_after(current), status)
                return None
            text = str(current)
            for marker in markers:
                if marker in text:
                    return Capacity(marker, _retry_after(current), status)
        current = current.__cause__
    return None


def declared_concurrency(transport: object) -> int | None:
    """The in-flight requests a transport's provider declares for its route, or
    None when it declares none (or the transport has no such hook).

    The hook is `declared_concurrency()` on the transport: synchronous and
    cheap, so a transport that must ask the network caches the answer. The
    adaptive limiter starts at this value and warns when the configured
    ceiling is above it.
    """
    hook = getattr(transport, "declared_concurrency", None)
    if not callable(hook):
        return None
    value: object = hook()
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


class StreamDropped(RuntimeError):
    """A streamed response ended before its completion marker arrived."""

    retry_after: float | None = None
    # A provider can signal a drop after visible output or veto a resend.
    retriable: bool = True


def checked_timeout(value: float | None) -> float | None:
    """A request timeout in seconds: positive and finite, or None."""
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError("request_timeout must be a positive finite number of seconds")
    return float(value)


def _delay_number(value: str) -> float | None:
    try:
        seconds = float(value)
    except ValueError:
        return None
    # The delay must also fit when represented in milliseconds.
    return seconds if math.isfinite(seconds * 1000) and seconds >= 0 else None


def retry_after_seconds(value: str | None) -> float | None:
    """Accept numeric seconds or an HTTP date. A past date asks for no delay."""
    if not value:
        return None
    if (seconds := _delay_number(value)) is not None:
        return seconds
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return max(0.0, date.timestamp() - _now_seconds())
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _header(exc: BaseException, name: str) -> str | None:
    if isinstance(exc, ProviderStatusError):
        return exc.retry_headers.get(name)
    headers = getattr(getattr(exc, "response", None), "headers", None)
    value = headers.get(name) if headers is not None else None
    return value if isinstance(value, str) else None


def _retry_after(exc: BaseException) -> float | None:
    raw = getattr(exc, "retry_after", None)
    return retry_delay(
        raw if isinstance(raw, str) else _header(exc, "retry-after"),
        _header(exc, "retry-after-ms"),
    )


def retry_delay(seconds: str | None, ms: str | None) -> float | None:
    """Prefer a valid millisecond hint, even on an HTTP 200 stream."""
    if ms and (delay := _delay_number(ms)) is not None:
        return delay / 1000
    return retry_after_seconds(seconds)


def _retry_hint(exc: BaseException) -> str:
    return (_header(exc, "x-should-retry") or "").strip().lower()


# A rate bucket may also be called a quota. Require a billing signal, not
# just the word "quota" or a reference to token limits.
_QUOTA_MARKERS = (
    "insufficient quota",
    "exceeded your current quota",
    "insufficient balance",
    "insufficient credits",
    "credit balance is too low",
    "out of credits",
    "budget exceeded",
    "budgetexceedederror",
    "billing hard limit",
    "billing error",
    "quota exhausted",
)


def _quota(exc: BaseException, status: int | None) -> bool:
    if status != 429:
        return status == 402
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        body = body.get("error", body)
    parts = [getattr(exc, "code", None)]
    if isinstance(body, dict):
        parts.extend(body.get(key) for key in ("code", "type", "message"))
    else:
        parts.append(str(exc))
    return quota_message(*parts)


def quota_message(*parts: object) -> bool:
    """Billing signals shared by HTTP errors and in-band stream errors."""
    text = " ".join(p for p in parts if isinstance(p, str)).lower()
    text = text.replace("_", " ").replace("-", " ")
    return any(marker in text for marker in _QUOTA_MARKERS)


def transient(exc: BaseException, *, retry_500: bool = False) -> Transient | None:
    """Follow explicit causes until the first classified provider failure."""
    current: BaseException | None = exc
    while current is not None:
        kind = _kind(current)
        if kind is not None:
            reason, status = kind
            if isinstance(current, StreamDropped):
                if not current.retriable:
                    return None
                return Transient("stream", retry_after=current.retry_after)
            if reason != "status":
                return Transient(reason)
            hint = _retry_hint(current)
            if status in (401, 403) or hint == "false" or _quota(current, status):
                return None
            if (
                hint == "true"
                or status in RETRY_STATUSES
                or (retry_500 and status == 500)
            ):
                return Transient(
                    "status", status=status, retry_after=_retry_after(current)
                )
            return None
        current = current.__cause__
    return None


def _kind(exc: BaseException) -> tuple[TransientReason, int | None] | None:
    """One link of a failure's cause chain, as the retry rule names it: the
    reason and, for an HTTP error status, the status. None names nothing."""
    if isinstance(exc, StreamDropped):
        return ("stream", None)
    if isinstance(exc, httpx2.TimeoutException):
        return ("timeout", None)
    if isinstance(exc, (httpx2.NetworkError, httpx2.RemoteProtocolError)):
        return ("connection", None)
    status = getattr(exc, "status_code", None)
    if (
        isinstance(status, int)
        and not isinstance(status, bool)
        and 400 <= status <= 599
    ):
        return ("status", status)
    return None


# The fields of a provider failure record, in order (`nare contract`).
FAILURE_FIELDS = (
    "reason",
    "status",
    "transient",
    "constrained",
    "attempts",
    "retry_after_ms",
)


def provider_failure(
    exc: BaseException,
    found: Transient | None,
    *,
    constrained: bool,
    attempts: int,
) -> dict[str, Any]:
    """The record of a model request that failed for good, for a caller to
    branch on instead of the error text.

    `found` is what the transport's retry rule made of the failure; when it
    named it transient, that is the record, so the two never disagree. A
    permanent failure is named by the same walk of the cause chain, which also
    names any HTTP error status. A failure nothing names (a malformed or
    incomplete response, an error frame inside a stream) has `reason` and
    `status` null. Only an enum, a status code, booleans and a count: never a
    body, a header or the error text.
    """
    current: BaseException | None = exc
    kind = None
    while current is not None:
        kind = _kind(current)
        if kind is not None:
            break
        current = current.__cause__

    reason: str | None = None
    status: int | None = None
    delay = found.retry_after if found else None
    if found is not None:
        reason, status = found.reason, found.status
    elif kind is not None:
        reason, status = kind
    if current is not None:
        if _quota(current, status):
            reason = "quota"
        if delay is None:
            delay = _retry_after(current)
    return {
        "reason": reason,
        "status": status,
        "transient": found is not None and reason != "quota",
        "constrained": constrained,
        "attempts": attempts,
        **({"retry_after_ms": round(delay * 1000)} if delay is not None else {}),
    }


class StreamingTransport(Protocol):
    streaming: bool

    def stream_turn(
        self, messages: list[Message], tools: list[dict[str, Any]]
    ) -> AsyncGenerator[Delta | Reply, None]: ...


class StructuredTransport(Protocol):
    """A transport that can constrain an answer turn to a JSON Schema.

    Declared with `supports_structured_output = True`; the loop calls it with
    `response_schema` only on a constrained turn, and with no tools.
    """

    supports_structured_output: bool

    async def turn(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        *,
        response_schema: dict[str, Any] | None = None,
    ) -> Reply: ...


class StreamingStructuredTransport(Protocol):
    def stream_turn(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        *,
        response_schema: dict[str, Any] | None = None,
    ) -> AsyncGenerator[Delta | Reply, None]: ...


class ToolChoiceTransport(Protocol):
    """A transport that keeps a turn's tools on the wire and can set a tool
    choice on it. The loop passes `tool_choice="none"` on a turn-limit summary
    and on a compaction summary (`--compaction summary`), each of which keeps
    the request's tool set, and so its prefix, the same as the turns before it
    while forbidding calls.
    """

    async def turn(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        *,
        tool_choice: str | None = None,
    ) -> Reply: ...

    def stream_turn(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        *,
        tool_choice: str | None = None,
    ) -> AsyncGenerator[Delta | Reply, None]: ...


class Transport(Protocol):
    """A turn and optional backend window discovery. Configuration is bound at
    construction, which keeps the
    loop free of vendor parameters entirely.

    Structural, not nominal: implementations inherit nothing and import nothing
    from here, and mypy still checks them.
    """

    async def context_window(self) -> int | None: ...

    async def turn(
        self, messages: list[Message], tools: list[dict[str, Any]]
    ) -> Reply: ...


def make_transport(
    kind: str,
    *,
    model: str,
    base_url: str | None = None,
    api_key: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    effort: Effort | None = None,
    thinking_budget: int | None = None,
    system: str | None = None,
    streaming: bool = False,
    image_input: bool = False,
    proxy_num_retries: int | None = None,
    cache_breakpoints: bool = False,
    replay: str | os.PathLike[str] | None = None,
    request_timeout: float | None = None,
    region: str | None = None,
    direct_ca_file: str | os.PathLike[str] | None = None,
) -> Transport:
    """Build a transport from configuration.

    Three arms. `openai` reaches anything speaking Chat Completions, which is a
    proxy, vLLM, llama.cpp or Ollama as much as it is OpenAI, and `--base-url`
    is how a caller says which. A registry is slice 4, with the rest of the
    extension surface.

    `cache_breakpoints` reaches the openai arm only. The anthropic arm always
    marks its breakpoints, so the option asks it for nothing it lacks.
    `request_timeout` reaches both; None keeps each rail's 600 seconds.

    `bedrock` is the anthropic arm reached through AWS: the same request, signed
    with the AWS credential chain in place of an API key. `region` applies to it
    alone, and `base_url`, when given, overrides its runtime endpoint.

    `vanik` is the openai arm for the Vanik AI inference API, and
    `vanik-staging` the same arm pointed at its staging deployment. Each has
    its own key. `base_url`, when given, overrides the endpoint.
    `direct_ca_file` adds a CA only for the redirected serving host.

    `fake` replays the JSON script at `replay` and talks to nothing, which is
    how a caller tests its integration with no key and no network. The
    vendor options mean nothing to it and are ignored.
    """
    if replay is not None and kind != "fake":
        raise ValueError("replay requires the fake provider")
    if region is not None and kind != "bedrock":
        raise ValueError(f"--region applies only to --provider bedrock, not {kind}")
    if direct_ca_file is not None and kind not in ("vanik", "vanik-staging"):
        raise ValueError("direct_ca_file requires a Vanik provider")
    match kind:
        case "bedrock":
            if proxy_num_retries is not None:
                raise ValueError("proxy_num_retries requires the openai provider")
            if api_key is not None:
                raise ValueError(
                    "bedrock takes AWS credentials, not an API key; there is "
                    "no api_key for this provider"
                )
            from nare.transport.bedrock import BedrockTransport

            return BedrockTransport(
                model=model,
                region=region,
                base_url=base_url,
                temperature=temperature,
                max_tokens=max_tokens,
                effort=effort,
                thinking_budget=thinking_budget,
                system=system,
                streaming=streaming,
                image_input=image_input,
                request_timeout=request_timeout,
            )
        case "anthropic":
            if proxy_num_retries is not None:
                raise ValueError("proxy_num_retries requires the openai provider")
            from nare.transport.anthropic import AnthropicTransport

            return AnthropicTransport(
                model=model,
                base_url=base_url,
                api_key=api_key,
                temperature=temperature,
                max_tokens=max_tokens,
                effort=effort,
                thinking_budget=thinking_budget,
                system=system,
                streaming=streaming,
                image_input=image_input,
                request_timeout=request_timeout,
            )
        case "openai":
            if thinking_budget is not None:
                raise ValueError(
                    "thinking_budget requires the anthropic or bedrock provider"
                )
            from nare.transport.openai import OpenAITransport

            return OpenAITransport(
                model=model,
                base_url=base_url,
                api_key=api_key,
                temperature=temperature,
                max_tokens=max_tokens,
                effort=effort,
                system=system,
                streaming=streaming,
                image_input=image_input,
                proxy_num_retries=proxy_num_retries,
                cache_breakpoints=cache_breakpoints,
                request_timeout=request_timeout,
            )
        case "vanik" | "vanik-staging":
            if thinking_budget is not None:
                raise ValueError(
                    "thinking_budget requires the anthropic or bedrock provider"
                )
            if proxy_num_retries is not None:
                raise ValueError("proxy_num_retries requires the openai provider")
            from nare.transport.vanik import VanikTransport

            return VanikTransport(
                model=model,
                staging=kind == "vanik-staging",
                direct_ca_file=direct_ca_file,
                base_url=base_url,
                api_key=api_key,
                temperature=temperature,
                max_tokens=max_tokens,
                effort=effort,
                system=system,
                streaming=streaming,
                image_input=image_input,
                request_timeout=request_timeout,
            )
        case "fake":
            if replay is None:
                raise ValueError("the fake provider requires a replay script")
            from nare.transport.replay import ReplayTransport

            return ReplayTransport.from_file(replay, model=model, streaming=streaming)
        case _:
            raise ValueError(
                f"unknown provider {kind!r}; nare supports: anthropic, bedrock, "
                "openai, vanik, vanik-staging, fake"
            )


__all__ = [
    "Capacity",
    "ProviderStatusError",
    "Reply",
    "RequestClock",
    "StopReason",
    "StreamDropped",
    "Timing",
    "ToolCall",
    "Transient",
    "Transport",
    "capacity_refusal",
    "declared_concurrency",
    "make_transport",
    "transient",
]


def reported_cost(
    headers: Mapping[str, str], *, streamed: bool = False
) -> float | None:
    # Stream headers precede final usage, even when a proxy reports zero.
    if streamed:
        return None
    raw = headers.get("x-litellm-response-cost")
    if raw is None:
        raw = headers.get("x-litellm-response-cost-original")
    if raw is None:
        return None
    return _dollars(raw)


def usage_cost(
    headers: Mapping[str, str], usage: Mapping[str, Any] | None
) -> float | None:
    """The dollar cost a LiteLLM proxy puts on a stream's final usage chunk.

    The stream's cost header precedes final usage, so `reported_cost` ignores
    it; the proxy also writes the charge into the last usage chunk as
    `usage.cost`, which is final when the stream ends. Only a LiteLLM response
    is read, as for the header: another gateway's `usage.cost` may count in
    other units. Anything but a finite, non-negative number is no report.
    """
    if not any(name.lower().startswith("x-litellm-") for name in headers):
        return None
    raw = (usage or {}).get("cost")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return _dollars(raw)


def _dollars(raw: str | float) -> float | None:
    try:
        cost = float(raw)
    except (ValueError, OverflowError):
        return None
    return cost if math.isfinite(cost) and cost >= 0 else None


# Share successful discovery across transports. A miss belongs to one lookup.
_DISCOVERED: dict[tuple[str, str], dict[str, Any]] = {}


def model_window(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


async def discover_model(
    client: httpx2.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    vanik: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Retry a transient metadata GET once. Never include URLs, bodies or
    exception text in diagnostics. A long Retry-After means fall back now."""
    report: dict[str, Any] = {}
    for attempt in (1, 2):
        report["attempts"] = attempt
        delay = 0.1
        try:
            response = await client.get(url, headers=headers, timeout=5.0)
        except ValueError:
            report["reason"] = "invalid"
            break
        except httpx2.HTTPError as exc:
            failure = transient(exc)
            report["reason"] = failure.reason if failure else "network"
            if not failure:
                break
        else:
            try:
                data = response.json()
            except ValueError:
                data = None
            if response.is_success:
                if isinstance(data, dict):
                    return data, report
                report["reason"] = "invalid"
                break
            status = response.status_code
            report["reason"] = f"HTTP {status}"
            if vanik and isinstance(data, dict) and data.get("retriable") is False:
                break
            error = ProviderStatusError(
                response.text, status_code=status, headers=response.headers
            )
            failure = transient(error)
            if failure is None:
                break
            if (
                "retry-after" in response.headers
                or "retry-after-ms" in response.headers
            ):
                seconds = failure.retry_after
                if seconds is None or seconds > 1:
                    break
                delay = max(delay, seconds)
        if attempt == 1:
            await asyncio.sleep(delay)
    return {}, report


class ModelMetadata:
    """One best-effort discovery shared by window sizing and price estimates."""

    def __init__(
        self,
        client: httpx2.AsyncClient,
        base_url: str | None,
        model: str,
        headers: dict[str, str],
    ) -> None:
        self.client = client
        self.base_url = base_url
        self.model = model
        self.headers = headers
        self.discovery: dict[str, Any] = {}
        self._for_prices: dict[str, Any] | None = None

    async def load(self) -> dict[str, Any]:
        self.discovery = {}
        if self.base_url is None:
            return {}
        base = self.base_url.rstrip("/").removesuffix("/v1")
        key = (base, self.model)
        if key in _DISCOVERED:
            return _DISCOVERED[key]
        data, self.discovery = await discover_model(
            self.client, f"{base}/v1/model/info", self.headers
        )
        entries = data.get("data")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and entry.get("model_name") == self.model:
                    info = entry.get("model_info")
                    if isinstance(info, dict):
                        if model_window(info.get("max_input_tokens")) is not None:
                            _DISCOVERED[key] = info
                        return info
        return {}

    async def context_window(self) -> int | None:
        # The loop asks for prices immediately afterwards. Share even a miss
        # with that call, but always allow the next window lookup to recover.
        self._for_prices = await self.load()
        window = model_window(self._for_prices.get("max_input_tokens"))
        if window is None and self.base_url is not None:
            self.discovery.setdefault("reason", "invalid")
            logging.getLogger(__name__).warning(
                "context window discovery failed (%s)", self.discovery["reason"]
            )
        return window

    async def prices(self) -> Prices | None:
        from nare.accounting import Prices

        info, self._for_prices = self._for_prices, None
        if info is None:
            info = await self.load()
        values: dict[str, float] = {}
        for category, key in (
            ("input", "input_cost_per_token"),
            ("output", "output_cost_per_token"),
            ("cache_read", "cache_read_input_token_cost"),
            ("cache_write", "cache_creation_input_token_cost"),
        ):
            value = info.get(key)
            if value is None and category.startswith("cache_"):
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                return None
            values[category] = value * 1_000_000
        try:
            return Prices(**values)
        except ValueError:
            return None
