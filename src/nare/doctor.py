"""Small live probes. Never execute model-supplied code or read a workspace."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import secrets
from contextlib import aclosing
from typing import Any, cast

from nare import transport
from nare.credentials import key_for
from nare.defaults import default_model, default_provider
from nare.session import Message, dumps, loads, new_session
from nare.tools import tool_result
from nare.transport import (
    Delta,
    Reply,
    StreamingTransport,
    StructuredTransport,
    Transport,
)

SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
LOOKUP = {
    "name": "lookup",
    "description": "Return the code stored under a key.",
    "input_schema": {
        "type": "object",
        "properties": {"key": {"type": "string"}},
        "required": ["key"],
        "additionalProperties": False,
    },
}


def add_flags(p: argparse.ArgumentParser, providers: tuple[str, ...]) -> None:
    p.description = "Run four live probes per model. Requests may incur charges."
    p.add_argument(
        "--model", "-m", action="append", help="repeat for each model on this provider"
    )
    p.add_argument(
        "--provider",
        choices=[x for x in providers if x != "fake"],
        default=os.environ.get("NARE_PROVIDER"),
    )
    p.add_argument("--base-url", default=os.environ.get("NARE_BASE_URL"))
    p.add_argument("--region")
    p.add_argument("--effort", choices=transport.EFFORTS)
    p.add_argument("--max-tokens", type=int, default=2048)
    p.add_argument("--timeout", type=float, default=90, help="seconds per probe")
    p.add_argument("--json", action="store_true")


def _text(reply: Reply) -> str:
    if reply.stop_reason != "end_turn" or reply.tool_calls:
        return ""
    return "".join(b["text"] for b in reply.content if b["type"] == "text").strip()


async def probe(t: Transport, timeout: float) -> dict[str, Any]:
    checks: dict[str, str] = dict.fromkeys(
        ("streaming", "structured", "tools", "continuation"), "skipped"
    )
    out: dict[str, Any] = {"checks": checks}
    session = new_session(
        "Call lookup with key sample. Return only the exact code that the tool returns."
    )
    code = secrets.token_hex(8)

    async def check(name: str) -> bool:
        if name == "streaming":
            progress = False
            final = None
            async with aclosing(
                cast(StreamingTransport, t).stream_turn(
                    new_session("Reply with OK only.").messages, []
                )
            ) as stream:
                async for item in stream:
                    if isinstance(item, Delta):
                        progress |= item.kind == "progress" and bool(item.text.strip())
                    else:
                        final = item
            return progress and final is not None and _text(final) == "OK"
        if name == "structured":
            reply = await cast(StructuredTransport, t).turn(
                new_session(
                    'Return a JSON object with only the key "ok" set to true.'
                ).messages,
                [],
                response_schema=SCHEMA,
            )
            value = json.loads(_text(reply))
            return (
                isinstance(value, dict) and len(value) == 1 and value.get("ok") is True
            )
        if name == "tools":
            reply = await t.turn(session.messages, [LOOKUP])
            if len(reply.tool_calls) != 1 or reply.stop_reason != "tool_use":
                return False
            call = reply.tool_calls[0]
            if call.error or call.name != "lookup" or call.args != {"key": "sample"}:
                return False
            session.messages.extend(
                [
                    Message("assistant", reply.content),
                    Message("user", [tool_result(call.id, code)]),
                ]
            )
            return True
        restored = loads(dumps(session))
        return _text(await t.turn(restored.messages, [LOOKUP])) == code

    try:
        async with asyncio.timeout(timeout):
            discover = getattr(t, "generation_settings", None)
            if discover:
                out["limits"] = await discover(None)
            else:
                out["limits"] = {
                    "context_window": await t.context_window(),
                    "sent": {"max_tokens": getattr(t, "max_tokens", None)},
                }
    except Exception as exc:
        out["discovery_error"] = type(exc).__name__
    for name in checks:
        if name == "continuation" and checks["tools"] != "pass":
            continue
        try:
            async with asyncio.timeout(timeout):
                checks[name] = "pass" if await check(name) else "fail"
        except Exception as exc:
            # Error bodies, URLs and response content may contain credentials.
            checks[name] = "fail"
            out.setdefault("errors", {})[name] = type(exc).__name__
    return out


async def diagnose(args: argparse.Namespace, provided: Transport | None) -> int:
    from nare.cli import PROVIDERS
    from nare.contract import NEVER_STARTED

    if not math.isfinite(args.timeout) or args.timeout <= 0 or args.max_tokens < 1:
        import sys

        print(
            "nare: --timeout and --max-tokens must be positive and finite",
            file=sys.stderr,
        )
        return NEVER_STARTED
    results = []
    fallback = args.provider or default_provider(args.base_url)
    for model in args.model or [
        os.environ.get("NARE_MODEL") or default_model(fallback)
    ]:
        provider = fallback
        prefix, _, suffix = model.partition("/")
        if (
            args.model
            and not args.base_url
            and not args.provider
            and suffix
            and prefix in PROVIDERS
            and prefix != "fake"
        ):
            provider, model = prefix, suffix
        result: dict[str, Any] = {"model": model, "provider": provider}
        try:
            t = provided or transport.make_transport(
                provider,
                model=model,
                api_key=key_for(provider),
                region=args.region,
                base_url=args.base_url,
                effort=args.effort,
                max_tokens=args.max_tokens,
                request_timeout=args.timeout,
                streaming=True,
            )
            try:
                result.update(await probe(t, args.timeout))
            finally:
                if provided is None:
                    client = getattr(t, "_client", None)
                    close = getattr(client, "aclose", None) or getattr(
                        client, "close", None
                    )
                    if close:
                        await close()
        except Exception as exc:
            result["error"] = type(exc).__name__
        result["ok"] = "error" not in result and all(
            v == "pass" for v in result["checks"].values()
        )
        results.append(result)
    if args.json:
        print(json.dumps({"models": results}))
    else:
        for item in results:
            print(
                item["provider"],
                item["model"],
                item.get("error")
                or " ".join(f"{k}={v}" for k, v in item["checks"].items()),
            )
    return int(not all(r["ok"] for r in results))
