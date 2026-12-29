"""nare — a standalone agent harness.

import asyncio
from nare import make_transport, new_session, run

async def main() -> None:
    transport = make_transport("anthropic", model="claude-sonnet-5")
    session = new_session("add a docstring to foo() in bar.py")
    async for event in run(session, transport=transport):
        print(event.type, event.text)

asyncio.run(main())
"""

from nare.caller_tools import CallContext, Tool, ToolError
from nare.contract import NARE_VERSION
from nare.events import Event
from nare.loop import run, step
from nare.session import (
    Message,
    Session,
    Usage,
    append_user_image,
    dumps,
    fork,
    loads,
    new_session,
)
from nare.tools import Policy, approve_all
from nare.transport import Reply, Timing, ToolCall, Transport, make_transport
from nare.transport.replay import ReplayTransport

__version__ = NARE_VERSION

__all__ = [
    "CallContext",
    "Event",
    "Message",
    "Policy",
    "Reply",
    "ReplayTransport",
    "Session",
    "Timing",
    "Tool",
    "ToolCall",
    "ToolError",
    "Transport",
    "Usage",
    "append_user_image",
    "approve_all",
    "dumps",
    "fork",
    "loads",
    "make_transport",
    "new_session",
    "run",
    "step",
]
