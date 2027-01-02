"""Vanik AI: the openai rail, with Vanik's errors, capacity refusals and limits.

Vanik serves OpenAI Chat Completions, so the request, streaming, tool calls,
reasoning, structured output and usage are the openai rail's. What differs:

- HTTP errors may carry the envelope at the top level or under `error`.
  An explicit `retriable: false` vetoes a resend.
- The capacity queue covers concurrency limits, unavailable offers, a host
  yielding and a gateway reporting the original status on a 503.
- Send `max` as `xhigh` unless the model explicitly supports `max`.
- A 307 can route a chat directly to a serving host. The one-time ticket
  replaces the API key for that POST. See vanik_direct for fallback rules.
- The edge cuts off a response with no first byte for 100 seconds, and only a
  stream carries keepalives, so every request is streamed on the wire. Whether
  the caller sees deltas is still --stream's choice.
- Text only: image input is refused at startup.
- Model limits come from the vendor's model resource.

`vanik` is production; `vanik-staging` is the same rail on the staging
deployment, with its own key, since the two deployments issue separate keys.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager, aclosing
from typing import Any, Self
from urllib.parse import quote

import httpx2

from nare.accounting import Prices
from nare.session import Message
from nare.transport import (
    Effort,
    ProviderStatusError,
    Reply,
    StreamDropped,
    Transient,
    discover_model,
    model_window,
    quota_message,
    transient,
)
from nare.transport.openai import OpenAITransport
from nare.transport.vanik_direct import DirectError, chat_stream

PRODUCTION_BASE_URL = "https://api.vanikai.com/v1"
STAGING_BASE_URL = "https://api.vanikai.dev/v1"

# The variable each deployment's key is read from.
KEY_ENV = {"vanik": "VANIK_API_KEY", "vanik-staging": "VANIK_STAGING_API_KEY"}

# nare's effort levels Vanik does not take, as the nearest level it does.
EFFORTS: dict[Effort, Effort] = {"max": "xhigh"}


class VanikError(ProviderStatusError):
    """Vanik refused a request with its error envelope."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str,
        retriable: bool,
        retry_after: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retry_after=retry_after,
            code=code,
            headers=headers,
        )
        self.retriable = retriable
        self.capacity_marker = None
        if retriable and (
            code == "host_yielded"
            or (status_code, code)
            in {(429, "parallel_limit_exceeded"), (503, "no_eligible_offer")}
        ):
            self.capacity_marker = code


class VanikStreamError(RuntimeError):
    """An error frame inside a stream that had already answered 200."""

    def __init__(self, message: str, *, code: str, retriable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retriable = retriable


def envelope(text: str) -> dict[str, Any] | None:
    """Vanik's error envelope, or None when `text` is not one."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    nested = data.get("error")
    if isinstance(nested, dict):
        veto = data.get("retriable") is False or nested.get("retriable") is False
        if not isinstance(data.get("code"), str):
            # Other nested errors can come from a proxy. Without a Vanik
            # signal, let the shared HTTP policy classify those as before.
            if not veto and nested.get("code") != "host_yielded":
                return None
            data = nested
        if veto:
            data["retriable"] = False
    if isinstance(data.get("code"), str):
        return data
    if data.get("retriable") is False:
        return {**data, "code": "unknown"}
    return None


def describe(found: dict[str, Any]) -> str:
    """An envelope as the error text carries it: the code, the message, and
    the details when there are any."""
    text = f"{found['code']}: {found.get('message') or 'no message'}"
    details = found.get("details")
    if details:
        text += f" (details: {json.dumps(details, sort_keys=True)})"
    return text


class VanikTransport(OpenAITransport):
    _terminal_events = frozenset({"host.draining"})
    supports_image_input = False
    capacity_markers: tuple[str, ...] = (
        "parallel_limit_exceeded",
        "no_eligible_offer",
        "host_yielded",
        "original_status",
    )
    # Only structured refusals qualify. host_yielded has no fixed HTTP status.
    capacity_statuses = None

    def __init__(
        self,
        *,
        model: str,
        staging: bool = False,
        base_url: str | None = None,
        api_key: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        effort: Effort | None = None,
        system: str | None = None,
        http_client: httpx2.AsyncClient | None = None,
        streaming: bool = False,
        image_input: bool = False,
        request_timeout: float | None = None,
        direct_ca_file: str | os.PathLike[str] | None = None,
    ) -> None:
        self.provider = "vanik-staging" if staging else "vanik"
        if image_input:
            raise ValueError(
                f"{self.provider} accepts text only: image input is refused, "
                "so drop --image-input"
            )
        env = KEY_ENV[self.provider]
        key = api_key or os.environ.get(env)
        if not key:
            raise ValueError(
                f"no API key: set {env} in the environment, or run nare auth "
                f"login --provider {self.provider} (there is no --api-key flag; "
                "argv is world-readable)"
            )
        super().__init__(
            model=model,
            base_url=base_url or (STAGING_BASE_URL if staging else PRODUCTION_BASE_URL),
            api_key=key,
            temperature=temperature,
            max_tokens=max_tokens,
            effort=effort,
            system=system,
            http_client=http_client,
            streaming=streaming,
            image_input=False,
            request_timeout=request_timeout,
        )
        self.requested_effort = effort
        self._adaptive_effort = False
        self.requested_max_tokens = max_tokens
        self._limits: dict[str, Any] | None = None
        self._direct_client = http_client
        self._direct_ca_file = direct_ca_file or os.environ.get(
            "NARE_VANIK_DIRECT_CA_FILE"
        )
        if effort is not None:
            self.effort = EFFORTS.get(effort, effort)

    def with_effort(self, effort: Effort) -> Self:
        selected = super().with_effort(EFFORTS.get(effort, effort))
        selected.requested_effort = effort
        selected._adaptive_effort = True
        return selected

    async def _model_info(self) -> dict[str, Any]:
        # Keep discovery local to this client, including its deployment and key.
        if self._limits is not None:
            self._metadata.discovery = {}
            return self._limits
        data, self._metadata.discovery = await discover_model(
            self._client,
            f"{self._base_url}/models/{quote(self.model, safe='')}",
            {"authorization": f"Bearer {self._key}"},
            vanik=True,
        )
        if data.get("id", self.model) != self.model:
            data = {}
        if model_window(data.get("context_window")) is not None:
            self._limits = data
        else:
            self._metadata.discovery.setdefault("reason", "invalid")
        return data

    async def generation_settings(self, window: int | None) -> dict[str, Any]:
        data = await self._model_info()
        limit = data.get("max_output_tokens")
        if type(limit) is not int or limit < 1:
            limit = None
        if limit and self.requested_max_tokens is not None:
            self.max_tokens = min(limit, self.requested_max_tokens)
        efforts = data.get("supported_reasoning_efforts")
        if self._adaptive_effort and isinstance(efforts, list):
            levels: tuple[Effort, ...] = ("low", "medium", "high")
            # Do not send an unsupported setting. Prefer the closest cheaper
            # tier, or the smallest on offer. Never opt in to xhigh or max.
            assert self.requested_effort is not None
            allowed = [v for v in levels if v in efforts]
            target = levels.index(self.requested_effort)
            self.effort = min(
                allowed,
                key=lambda v: (levels.index(v) > target, abs(levels.index(v) - target)),
                default=None,
            )
        if (
            self.requested_effort == "max"
            and isinstance(efforts, list)
            and "max" in efforts
        ):
            self.effort = "max"
        context = model_window(data.get("context_window"))
        return {
            "source": "models" if data else None,
            "context_window": context,
            "window_kind": "combined" if context else None,
            "max_output_tokens": limit,
            "requested": {
                "max_tokens": self.requested_max_tokens,
                "effort": self.requested_effort,
                "context_window": window,
            },
            "sent": {"max_tokens": self.max_tokens, "effort": self.effort},
        }

    async def context_window(self) -> int | None:
        return model_window((await self._model_info()).get("context_window"))

    async def prices(self) -> Prices | None:
        return None

    def transient(self, exc: BaseException) -> Transient | None:
        """The openai rail's rule, except that Vanik's own word wins: an
        envelope that says `retriable: false` is never resent, and a retriable
        error frame inside a stream is resent as a dropped stream."""
        current: BaseException | None = exc
        while current is not None:
            if isinstance(current, DirectError):
                return None
            if isinstance(current, VanikError | VanikStreamError):
                if not current.retriable:
                    return None
                if isinstance(current, VanikStreamError):
                    return Transient("stream")
                break
            current = current.__cause__
        return transient(exc)

    def _stream_response(
        self, payload: dict[str, Any]
    ) -> AbstractAsyncContextManager[httpx2.Response]:
        return chat_stream(
            self._client,
            f"{self._base_url}/chat/completions",
            key=self._key,
            payload=payload,
            timeout=self.timeout,
            direct_client=self._direct_client,
            ca_file=self._direct_ca_file,
        )

    async def turn(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        *,
        response_schema: dict[str, Any] | None = None,
        tool_choice: str | None = None,
        response_mode: str = "json_schema",
    ) -> Reply:
        # Streamed on the wire whatever --stream says, for the keepalives.
        async with aclosing(
            self.stream_turn(
                messages,
                tools,
                response_schema=response_schema,
                tool_choice=tool_choice,
                response_mode=response_mode,
            )
        ) as items:
            async for item in items:
                if isinstance(item, Reply):
                    return item
        raise RuntimeError("stream ended without a reply")

    def _frame_failure(
        self, event: str | None, raw: dict[str, Any], *, can_retry: bool
    ) -> Exception | None:
        """Recognize a draining host before accepting any part of the frame."""
        nested = raw.get("error")
        if (
            event in self._terminal_events
            or raw.get("code") == "host.draining"
            or (isinstance(nested, dict) and nested.get("code") == "host.draining")
        ):
            dropped = StreamDropped(f"{self.provider} stream ended: host.draining")
            errors = (raw, nested) if isinstance(nested, dict) else (raw,)
            dropped.retriable = can_retry and not any(
                e.get("retriable") is False
                or e.get("retryable") is False
                or quota_message(e.get("code"), e.get("type"), e.get("message"))
                for e in errors
            )
            return dropped
        found = (
            raw if "choices" not in raw and isinstance(raw.get("code"), str) else None
        )
        if found is None and event != "error":
            return super()._frame_failure(event, raw, can_retry=can_retry)
        if found is None:
            return VanikStreamError(
                f"{self.provider} stream error: {json.dumps(raw)}",
                code="unknown",
                retriable=False,
            )
        return VanikStreamError(
            f"{self.provider} stream error: {describe(found)}",
            code=found["code"],
            retriable=found.get("retriable") is True,
        )

    def _failure(self, response: httpx2.Response) -> ProviderStatusError:
        status = response.status_code
        original = status == 503 and "x-original-status" in response.headers
        found = envelope(response.text)
        if found is None:
            # Not Vanik's own answer: an edge error page, such as a 524.
            error = super()._failure(response)
            error.capacity_marker = "original_status" if original else None
            return error
        message = (
            f"{self.provider} chat completion failed with HTTP {status} "
            f"{describe(found)}"
        )
        trace = response.headers.get("x-trace-id")
        if trace:
            message += f" [trace {trace}]"
        # The two host signals stand on their own unless explicitly vetoed.
        default_retry = original or found["code"] == "host_yielded"
        error = VanikError(
            message,
            status_code=status,
            code=found["code"],
            retriable=found.get("retriable", default_retry) is True,
            headers=response.headers,
        )
        if original and error.retriable and error.capacity_marker is None:
            error.capacity_marker = "original_status"
        return error
