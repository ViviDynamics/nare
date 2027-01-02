"""The Vanik chat redirect is a single-use grant for the exact POST bytes."""

from __future__ import annotations

import logging
import os
import ssl
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from contextvars import ContextVar
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import httpx2

DIRECT_HEADER = "X-ELM-Direct"


class DirectError(RuntimeError):
    """A direct attempt ended. The retry and capacity loops must not replay it."""

    capacity_marker = None

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status


# httpx2 logs the request URL at INFO. The wire log also includes the original
# Location header at DEBUG. Scope the filter to sends in this task so concurrent
# requests and the caller's logging configuration are unaffected.
_sending = ContextVar("vanik_chat_send", default=False)


def _public_record(record: logging.LogRecord) -> bool:
    return not _sending.get()


async def _send(client: httpx2.AsyncClient, request: httpx2.Request) -> httpx2.Response:
    for name in ("httpx2", "httpcore2.http11", "httpcore2.http2", "hpack.hpack"):
        logging.getLogger(name).addFilter(_public_record)
    token = _sending.set(True)
    try:
        return await client.send(
            request, stream=True, auth=None, follow_redirects=False
        )
    except httpx2.RemoteProtocolError as exc:
        # Even with follow_redirects=False the client parses a Location into
        # next_request. A bad port, for example, can be quoted in the exception.
        if "location" not in str(exc).lower():
            raise
        raise DirectError("Invalid Vanik redirect") from None
    finally:
        _sending.reset(token)


def _target(response: httpx2.Response) -> httpx2.URL:
    # Validate the original header. next_request may have resolved a relative
    # URL against the API, and may have inherited its credentials.
    values = response.headers.get_list("location")
    if len(values) == 1:
        try:
            url = urlsplit(values[0])
            if (
                url.scheme == "https"
                and url.hostname
                and url.port != 0
                and url.username is None
                and not url.fragment
                and "\\" not in url.netloc
            ):
                return httpx2.URL(values[0])
        except (ValueError, httpx2.InvalidURL):
            pass
    raise DirectError("Vanik redirect requires a single absolute HTTPS URL")


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise DirectError("Vanik redirect deadline expired")
    return remaining


def _tls_failure(exc: BaseException | None) -> bool:
    # The connection pool re-raises with "from None", leaving the TLS
    # exception in the context rather than the cause.
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, ssl.SSLError):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _host_client(ca_file: str | os.PathLike[str] | None) -> httpx2.AsyncClient:
    if not ca_file:
        return httpx2.AsyncClient(trust_env=False)
    context = ssl.create_default_context()
    try:
        context.load_verify_locations(cafile=ca_file)
    except (OSError, ValueError):
        raise DirectError("Could not load the Vanik serving host CA file") from None
    return httpx2.AsyncClient(verify=context, trust_env=False)


@asynccontextmanager
async def chat_stream(
    client: httpx2.AsyncClient,
    url: str,
    *,
    key: str,
    payload: dict[str, Any],
    timeout: float,
    direct_client: httpx2.AsyncClient | None,
    ca_file: str | os.PathLike[str] | None,
) -> AsyncIterator[httpx2.Response]:
    request = client.build_request(
        "POST",
        url,
        headers={"authorization": f"Bearer {key}", DIRECT_HEADER: "allow"},
        json=payload,
        timeout=timeout,
    )
    deadline = monotonic() + timeout
    async with aclosing(await _send(client, request)) as initial:
        if initial.status_code != 307:
            if initial.is_redirect:
                raise DirectError("Unexpected Vanik redirect")
            yield initial
            return
        target = _target(initial)

    # Close the API response before opening another connection. A fresh Request
    # bypasses client defaults (cookies, headers, query parameters and auth).
    try:
        async with AsyncExitStack() as stack:
            # A caller-supplied client can sign or log every request in a
            # hook, even one built from scratch and sent with auth=None.
            if (
                direct_client is None
                or ca_file
                or any(direct_client.event_hooks.values())
            ):
                direct_client = await stack.enter_async_context(_host_client(ca_file))
            direct = httpx2.Request(
                "POST",
                target,
                headers={"content-type": "application/json"},
                content=request.content,
                extensions={"timeout": httpx2.Timeout(_remaining(deadline)).as_dict()},
            )
            try:
                response = await _send(direct_client, direct)
            except (httpx2.ConnectError, httpx2.ConnectTimeout) as exc:
                if _tls_failure(exc):
                    raise DirectError(
                        "Vanik serving host TLS certificate or handshake failed"
                    ) from None
                # Only connection setup failed. Once any bytes might have been
                # sent to the host, even a dropped stream must end the attempt.
                fallback = client.build_request(
                    "POST",
                    url,
                    content=request.content,
                    headers={
                        "authorization": f"Bearer {key}",
                        "content-type": "application/json",
                        DIRECT_HEADER: "deny",
                    },
                    timeout=_remaining(deadline),
                )
                response = await _send(client, fallback)
            stack.push_async_callback(response.aclose)
            if response.is_redirect:
                raise DirectError("Refusing a second Vanik redirect")
            if not response.is_success:
                status = response.status_code
                raise DirectError(f"Vanik redirect failed with HTTP {status}", status)
            yield response
    except DirectError:
        raise
    except Exception:
        # A transport exception or an SSE error frame can echo the signed URL.
        raise DirectError("Vanik redirect request failed") from None
