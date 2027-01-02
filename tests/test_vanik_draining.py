"""A draining Vanik host ends the current stream, including buffered tools."""

from __future__ import annotations

import httpx2
import pytest

from nare.accounting import Prices
from nare.loop import CapacityQueue, RetryPolicy, run
from nare.session import new_session
from test_retry import Sleeps, _rail
from test_vanik_transport import (
    DONE,
    HELLO,
    USAGE,
    Server,
    answer_stream,
    chunk,
    finished,
    sse,
    vanik,
)

EVENT = "event: host.draining\ndata: {}"
CODE = 'data: {"code": "host.draining"}'
TOOL = chunk(
    tool_calls=[
        {
            "index": 0,
            "id": "uncommitted",
            "function": {"name": "read", "arguments": '{"path":"'},
        }
    ]
)


def draining(frame: str, *before: str, veto: bool = False) -> httpx2.Response:
    # A later finish must not turn the abandoned response into an answer.
    headers = {"Retry-After": "3"}
    if veto:
        headers["x-should-retry"] = "false"
    return httpx2.Response(
        200,
        headers=headers,
        content=sse(*before, frame, chunk(content="discard"), finished(), USAGE, DONE),
    )


@pytest.mark.parametrize(
    "frame",
    [
        EVENT,
        CODE,
        "event: host.draining",
        "event: host.draining\ndata:",
        "event: host.draining\ndata: server shutting down",
        "event: host.draining\ndata: [DONE]",
        'event: error\ndata: {"code": "host.draining"}',
        'data: {"code":"host.draining","choices":[]}',
        'data: {"error":{"code":"host.draining"}}',
    ],
)
@pytest.mark.parametrize("streaming", [False, True])
async def test_drain_retries_once_before_output(frame: str, streaming: bool) -> None:
    server = Server(httpx2.Response(404), draining(frame), answer_stream("recovered"))
    session = new_session("go")
    sleeps = Sleeps()
    events = [
        e
        async for e in run(
            session,
            transport=vanik(server, streaming=streaming),
            retry=RetryPolicy(retries=1, sleep=sleeps),
            capacity=CapacityQueue(sleep=sleeps),
        )
    ]
    assert session.status == "done", session.error
    assert session.retries == session.turns == 1
    assert session.capacity_refusals == 0 and sleeps.waits == [3]
    assert [e.text for e in events if e.type == "output"] == ["recovered"]
    assert [e.detail["retry"]["reason"] for e in events if "retry" in e.detail] == [
        "stream"
    ]
    first, second = [r for r in server.seen if r.method == "POST"]
    assert first.content == second.content
    assert not session.usage.incomplete


@pytest.mark.parametrize("frame", [EVENT, CODE])
@pytest.mark.parametrize("kind", ["content", "reasoning_content"])
async def test_drain_cannot_replay_visible_output(frame: str, kind: str) -> None:
    first = draining(frame, chunk(**{kind: "partial"}))
    server = Server(httpx2.Response(404), first, answer_stream())
    session = new_session("go")
    sleeps = Sleeps()
    events = [
        e
        async for e in run(
            session,
            transport=vanik(server, streaming=True),
            retry=RetryPolicy(retries=1, sleep=sleeps),
        )
    ]
    assert session.status == "error" and session.retries == 0
    assert session.usage.incomplete and not sleeps.waits
    assert [r.method for r in server.seen] == ["GET", "POST"]
    assert not any(m.role == "assistant" for m in session.messages)
    assert not any(e.type in ("output", "tool_use") for e in events)
    assert session.failure and session.failure["reason"] == "stream"
    assert not session.failure["transient"]


@pytest.mark.parametrize("frame", [EVENT, CODE])
@pytest.mark.parametrize("limited", [False, True])
async def test_drain_discards_pending_tools_and_accounts_for_hidden_work(
    frame: str, limited: bool
) -> None:
    server = Server(httpx2.Response(404), draining(frame, TOOL), answer_stream("fresh"))
    session = new_session("go")
    events = [
        e
        async for e in run(
            session,
            transport=vanik(server, streaming=True),
            retry=RetryPolicy(retries=1, sleep=Sleeps()),
            prices=Prices(1, 2),
            budget_usd=1 if limited else None,
        )
    ]
    assert session.usage.incomplete
    assert not any(e.type == "tool_use" for e in events)
    assert not any("uncommitted" in str(m.content) for m in session.messages)
    assert session.retries == (0 if limited else 1)
    assert session.status == ("error" if limited else "done")
    assert [e.text for e in events if e.type == "output"] == (
        [] if limited else ["fresh"]
    )


@pytest.mark.parametrize(
    "first",
    [
        draining(CODE, veto=True),
        draining('event: host.draining\ndata: {"retriable": false}'),
        draining('data: {"code":"host.draining","retriable":false}'),
        draining('data: {"error":{"code":"host.draining","retriable":false}}'),
        draining('event: host.draining\ndata: {"retryable":false}'),
        draining('event: host.draining\ndata: {"message":"insufficient credits"}'),
    ],
)
async def test_drain_cannot_override_a_retry_veto(first: httpx2.Response) -> None:
    server = Server(httpx2.Response(404), first, answer_stream())
    session = new_session("go")
    async for _ in run(
        session, transport=vanik(server), retry=RetryPolicy(retries=1, sleep=Sleeps())
    ):
        pass
    assert session.status == "error" and session.retries == 0
    assert [r.method for r in server.seen] == ["GET", "POST"]


async def test_drain_exhausts_the_existing_request_budget() -> None:
    server = Server(
        httpx2.Response(404), draining(EVENT), draining(CODE), answer_stream()
    )
    session = new_session("go")
    sleeps = Sleeps()
    async for _ in run(
        session, transport=vanik(server), retry=RetryPolicy(retries=1, sleep=sleeps)
    ):
        pass
    assert session.status == "error" and session.retries == 1
    assert sleeps.waits == [3] and session.turns == 0
    assert session.failure and session.failure["reason"] == "stream"
    assert session.failure["attempts"] == 2 and session.failure["transient"]


async def test_other_providers_do_not_interpret_the_vanik_event() -> None:
    server = Server(draining(EVENT))
    reply = await _rail("openai", server, streaming=True).turn(HELLO, [])
    assert reply.content == [{"type": "text", "text": "discard"}]


async def test_text_mentioning_a_drain_is_ordinary_output() -> None:
    server = Server(answer_stream("host.draining"))
    reply = await vanik(server).turn(HELLO, [])
    assert reply.content == [{"type": "text", "text": "host.draining"}]
