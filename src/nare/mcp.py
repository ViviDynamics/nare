"""Explicit MCP sources, with bounded requests and session-owned connections.

The `mcp` package is imported only by the code that connects to a server.
It is most of nare's import time, and a run without `--mcp-config` never
touches it; parsing and validating the configuration need none of it.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TextIO
from urllib.parse import urlsplit

import httpx2

from nare import mcp_auth
from nare.mcp_auth import Authorizer, OAuthSettings
from nare.tool_outcomes import CallerResult
from nare.unsupported import refuse_on_windows

if TYPE_CHECKING:
    from mcp import ClientSession


def _errlog() -> TextIO:
    """The process's own stderr, fd 2, for a stdio server's stderr.

    The SDK's default is `sys.stderr` as it was when `mcp` was imported. That
    used to be nare's startup; imported lazily, it would be whatever replaced
    `sys.stderr` by the first connect, such as a terminal UI's or a test
    runner's capture, which has no file descriptor to hand a child.
    """
    return sys.__stderr__ if sys.__stderr__ is not None else sys.stderr


_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\Z")


@dataclass(frozen=True)
class Server:
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    timeout: float = 30
    auth: OAuthSettings | None = None

    def __post_init__(self) -> None:
        if (self.command is None) == (self.url is None):
            raise ValueError("MCP server needs exactly one of command or url")
        if self.auth is not None and not isinstance(self.auth, OAuthSettings):
            raise ValueError("MCP auth must be an OAuth settings object")
        if self.auth is not None:
            refuse_on_windows("MCP sign-in")
        if (
            not isinstance(self.timeout, (int, float))
            or isinstance(self.timeout, bool)
            or self.timeout <= 0
        ):
            raise ValueError("MCP timeout must be a positive finite number")
        try:
            finite = math.isfinite(self.timeout)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("MCP timeout must be a positive finite number")
        if self.command is not None and (
            not isinstance(self.command, str) or not self.command
        ):
            raise ValueError("MCP command must be a nonempty string")
        if not isinstance(self.args, list) or not all(
            isinstance(a, str) for a in self.args
        ):
            raise ValueError("MCP args must be an array of strings")
        for value in (self.env, self.headers):
            if not isinstance(value, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()
            ):
                raise ValueError("MCP env and headers must be string maps")
        if self.url is not None:
            if not isinstance(self.url, str):
                raise ValueError("MCP url must be a string")
            parsed = urlsplit(self.url)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise ValueError("MCP url must be HTTP(S) without embedded credentials")
            if self.args or self.env:
                raise ValueError("MCP remote server cannot specify args or env")
            if self.auth is not None and not mcp_auth.secure_url(self.url):
                raise ValueError("MCP auth needs an https URL (or a loopback host)")
            if self.auth is not None and any(
                k.lower() == "authorization" for k in self.headers
            ):
                raise ValueError("MCP auth supplies the Authorization header itself")
        elif self.headers or self.auth is not None:
            raise ValueError("MCP stdio server cannot specify headers or auth")


def parse_servers(value: Any) -> dict[str, Server]:
    if not isinstance(value, dict):
        raise ValueError("MCP config must be an object keyed by server alias")
    servers: dict[str, Server] = {}
    for alias, config in value.items():
        if not isinstance(alias, str) or not _NAME.fullmatch(alias) or "__" in alias:
            raise ValueError(
                "MCP alias must start with a letter; use letters, digits, _ or -; no __"
            )
        if not isinstance(config, dict) or set(config) - {
            "command",
            "args",
            "env",
            "url",
            "headers",
            "timeout",
            "auth",
        }:
            raise ValueError(f"invalid MCP configuration for {alias}")
        if "auth" in config:
            config = {**config, "auth": mcp_auth.parse_oauth(config["auth"])}
        servers[alias] = Server(**config)
    return servers


@dataclass(frozen=True)
class ExternalTool:
    schema: dict[str, Any]
    call: Callable[[dict[str, Any]], Awaitable[tuple[str, bool]]]
    # "mcp" or "caller": which source registered it, for the event text.
    source: str = "mcp"
    # Checks the model's arguments against the tool's schema before approval,
    # as built-ins are checked. None leaves them unchecked, as MCP always has.
    arguments: Callable[[dict[str, Any]], tuple[dict[str, Any], list[str]]] | None = (
        None
    )
    # Takes the checked arguments and the call's id.
    classified_call: Callable[..., Awaitable[CallerResult]] | None = None
    # The caller tool asked for a context, so a cancel while it runs is recorded.
    context: bool = False


async def _bounded[Result](
    request: Coroutine[Any, Any, Result], timeout: float
) -> Result:
    """Own the write/read deadline, including SDK cancellation backpressure."""
    task = asyncio.create_task(request)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            raise TimeoutError(f"MCP request exceeded {timeout}s")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            # The SDK tries a courtesy cancellation on the same transport.
            # Give it a short grace, then interrupt that write too: a wedged
            # server must not turn timeout handling into another stalled call.
            await asyncio.wait({task}, timeout=0.1)
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def _tool(
    session: ClientSession, name: str, schema: dict[str, Any], timeout: float
) -> ExternalTool:
    from mcp import types

    async def call(args: dict[str, Any]) -> tuple[str, bool]:
        result = await _bounded(session.call_tool(name, args), timeout)
        if not isinstance(result, types.CallToolResult):
            raise ValueError("MCP tool did not return a completed tool result")
        parts = [
            c.text
            if isinstance(c, types.TextContent)
            else json.dumps(c.model_dump(mode="json", exclude_none=True))
            for c in result.content
        ]
        if result.structured_content is not None:
            parts.append(json.dumps(result.structured_content))
        return "\n".join(parts), result.is_error

    return ExternalTool(schema, call)


def _guarded(alias: str, tool: ExternalTool) -> ExternalTool:
    """An OAuth server's call errors go through the same sanitizing as startup."""
    inner = tool.call

    async def call(args: dict[str, Any]) -> tuple[str, bool]:
        try:
            return await inner(args)
        except Exception as exc:
            err = mcp_auth.failure(alias, exc)
        # Raised outside the handler, so no raw exception is kept as context.
        raise err

    return replace(tool, call=call)


@asynccontextmanager
async def connect(
    servers: Mapping[str, Server],
    *,
    startup_timeout: float | None = None,
    authorizer: Authorizer | None = None,
) -> AsyncIterator[dict[str, ExternalTool]]:
    if startup_timeout is not None and not (0 < startup_timeout < math.inf):
        raise ValueError("MCP startup timeout must be a positive finite number")
    stack = AsyncExitStack()
    try:
        tools: dict[str, ExternalTool] = {}
        for alias, config in servers.items():
            # Process start and the handshake are bounded by the startup budget.
            # Each call keeps the server's own timeout: a short call deadline
            # must not fail a child that is still starting.
            budget = config.timeout if startup_timeout is None else startup_timeout
            failed = await _start_or_fail(
                stack, alias, config, budget, authorizer, tools
            )
            if failed is not None:
                raise failed
        yield tools
    finally:
        # Close normally: passing GeneratorExit through SDK task groups wraps
        # an ordinary early close into an exception group. A close can also
        # re-raise an OAuth failure from a transport's task group, which must
        # be sanitized the same way as a startup failure.
        closed = await _close_or_fail(stack, servers)
        if closed is not None:
            raise closed


async def _start_or_fail(
    stack: AsyncExitStack,
    alias: str,
    config: Server,
    budget: float,
    authorizer: Authorizer | None,
    tools: dict[str, ExternalTool],
) -> BaseException | None:
    try:
        await _start(stack, alias, config, budget, authorizer, tools)
    except Exception as exc:
        if config.auth is None:
            raise
        return mcp_auth.failure(alias, exc)
    return None


async def _close_or_fail(
    stack: AsyncExitStack, servers: Mapping[str, Server]
) -> BaseException | None:
    try:
        await stack.aclose()
    except BaseException as exc:
        oauth = [alias for alias, c in servers.items() if c.auth is not None]
        if not oauth or not isinstance(exc, Exception | BaseExceptionGroup):
            raise
        return mcp_auth.failure(", ".join(oauth), exc)
    return None


async def _start(
    stack: AsyncExitStack,
    alias: str,
    config: Server,
    budget: float,
    authorizer: Authorizer | None,
    tools: dict[str, ExternalTool],
) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    before = set(tools)
    if config.command is not None:
        # ponytail: a server's stderr goes to fd 2 and can paint
        # over `nare tui` until it redraws. An errlog parameter
        # threaded through connect() and run(), which the TUI points
        # at a file, is the upgrade when a server is chatty.
        streams = await stack.enter_async_context(
            stdio_client(
                StdioServerParameters(
                    command=config.command, args=config.args, env=config.env
                ),
                errlog=_errlog(),
            )
        )
    else:
        assert config.url is not None
        auth = (
            None
            if config.auth is None
            else mcp_auth.build_provider(alias, config.url, config.auth, authorizer)
        )
        client = await stack.enter_async_context(
            httpx2.AsyncClient(
                headers=config.headers,
                timeout=httpx2.Timeout(budget),
                follow_redirects=False,
                auth=auth,
                # An authorized connection never goes through an environment
                # proxy: the client secret, the code and the tokens would reach
                # it in the clear, and a loopback http server bypasses nothing.
                trust_env=config.auth is None,
            )
        )
        streams = await stack.enter_async_context(
            streamable_http_client(config.url, http_client=client)
        )
    session = await stack.enter_async_context(
        ClientSession(*streams, read_timeout_seconds=budget)
    )
    await _bounded(_discover(session, alias, config.timeout, tools), budget)
    if config.auth is not None:
        for name in set(tools) - before:
            tools[name] = _guarded(alias, tools[name])


async def _discover(
    session: ClientSession, alias: str, timeout: float, tools: dict[str, ExternalTool]
) -> None:
    from mcp import types

    await session.initialize()
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        page = await session.list_tools(
            params=types.PaginatedRequestParams(cursor=cursor)
        )
        for item in page.tools:
            name = f"{alias}__{item.name}"
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name in tools:
                raise ValueError(f"invalid or duplicate MCP tool name: {name}")
            tools[name] = _tool(
                session,
                item.name,
                {
                    "name": name,
                    "description": item.description or "",
                    "input_schema": item.input_schema,
                },
                timeout,
            )
        cursor = page.next_cursor
        if cursor is None:
            break
        if cursor in seen:
            raise ValueError(f"MCP tools/list repeats cursor for {alias}")
        seen.add(cursor)
