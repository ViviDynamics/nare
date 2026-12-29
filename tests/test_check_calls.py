"""A caller's check of one whole turn's tool calls (#419).

`approve` sees one call at a time, so it cannot refuse two calls that are fine
alone and conflict together. `check_calls` sees them all, before any of them is
approved or run. Calls that their ids cannot tell apart end the turn first, for
every caller, since no result could be matched to its call.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx2
import pytest

from fake_provider import (
    FakeProvider,
    StreamingProvider,
    calls_reply,
    text_reply,
    tool_reply,
)
from nare import Event, Policy, Tool, new_session, run, step
from nare.loop import CheckCalls, CutoffLimit, ToolCallLimit
from nare.session import Session, Usage, dumps, loads, reopen
from nare.transport import Reply, ToolCall, Transport
from nare.transport.anthropic import AnthropicTransport
from nare.transport.openai import OpenAITransport

ONE = "send one chart per turn"
CHART = {"title": "Sales"}
POLICY = Policy(tools=frozenset({"draw", "ask"}), pending=frozenset({"draw"}))

rails = pytest.mark.parametrize("rail", [FakeProvider, StreamingProvider])


class Desk:
    """What ran: the check's proposals, the approvals and the tool calls."""

    def __init__(self) -> None:
        self.checked: list[list[ToolCall]] = []
        self.approved: list[dict[str, Any]] = []
        self.drawn: list[dict[str, Any]] = []
        self.order: list[str] = []
        self.tool = Tool(
            name="draw",
            description="Draw one chart.",
            input_schema={
                "type": "object",
                "properties": {"title": {"type": "string"}},
                "required": ["title"],
            },
            call=self.draw,
        )

    def draw(self, args: dict[str, Any]) -> str:
        self.order.append("draw")
        self.drawn.append(args)
        return "drawn"

    def approve(self, name: str, args: dict[str, Any]) -> bool:
        self.order.append("approve")
        self.approved.append(args)
        return True

    def one_call(self, calls: list[ToolCall]) -> str | None:
        self.order.append("check")
        self.checked.append(calls)
        return ONE if len(calls) > 1 else None

    async def one_call_later(self, calls: list[ToolCall]) -> str | None:
        await asyncio.sleep(0)
        return self.one_call(calls)

    async def run(
        self, session: Session, transport: Transport, **options: Any
    ) -> list[Event]:
        options.setdefault("check_calls", self.one_call)
        return [
            event
            async for event in run(
                session,
                transport=transport,
                policy=POLICY,
                approve=self.approve,
                tools=[self.tool],
                **options,
            )
        ]


def trail(events: list[Event]) -> list[str]:
    """The event order, leaving out progress that is not a call's result."""
    return [
        "result" if "tool_result" in e.detail else e.type
        for e in events
        if e.type != "progress" or "tool_result" in e.detail
    ]


def results(session: Session) -> list[dict[str, Any]]:
    return [
        block
        for message in session.messages
        for block in message.content
        if block.get("type") == "tool_result"
    ]


def well_formed(session: Session) -> bool:
    """Roles alternate and every call is answered, once, in the next message."""
    messages = session.messages
    if any(a.role == b.role for a, b in zip(messages, messages[1:], strict=False)):
        return False
    for index, message in enumerate(messages):
        asked = [b["id"] for b in message.content if b.get("type") == "tool_use"]
        after = messages[index + 1].content if index + 1 < len(messages) else []
        answered = [b["tool_use_id"] for b in after if b.get("type") == "tool_result"]
        if asked != answered or not all(asked) or len(set(asked)) != len(asked):
            return False
    return True


async def next_turn(desk: Desk, session: Session) -> None:
    """The saved session resumes, and its next turn is accepted."""
    session.events.clear()
    resumed = loads(dumps(session))
    reopen(resumed, "carry on")
    await desk.run(resumed, FakeProvider([text_reply("fine")]))
    assert resumed.status == "done"
    assert well_formed(resumed)


def with_ids(*ids: Any, stop_reason: Any = "tool_use") -> Reply:
    calls = [ToolCall(id=i, name="draw", args=dict(CHART)) for i in ids]
    return Reply(
        content=[
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.args}
            for c in calls
        ],
        tool_calls=calls,
        usage=Usage(input=10, output=5),
        stop_reason=stop_reason,
    )


@rails
@pytest.mark.parametrize("later", [False, True], ids=["sync", "async"])
async def test_an_accepted_call_runs(rail: type[FakeProvider], later: bool) -> None:
    desk = Desk()
    session = new_session("draw it")
    fake = rail([tool_reply("draw", CHART), text_reply("done")])

    events = await desk.run(
        session,
        fake,
        check_calls=desk.one_call_later if later else desk.one_call,
    )

    assert desk.checked == [[ToolCall("call_1", "draw", CHART)]]
    assert desk.order == ["check", "approve", "draw"]
    assert trail(events) == ["cost", "tool_use", "result", "cost", "output"]
    assert session.status == "done"
    assert (session.usage.input, session.usage.output) == (20, 10)
    assert session.tool_calls == 1
    assert well_formed(session)


@rails
@pytest.mark.parametrize("later", [False, True], ids=["sync", "async"])
async def test_two_calls_are_refused_together(
    rail: type[FakeProvider], later: bool
) -> None:
    desk = Desk()
    session = new_session("draw both")
    fake = rail(
        [
            calls_reply(("draw", {"title": "A"}), ("draw", {"title": "B"})),
            tool_reply("draw", {"title": "A"}, call_id="call_3"),
            text_reply("done"),
        ]
    )

    events = await desk.run(
        session,
        fake,
        check_calls=desk.one_call_later if later else desk.one_call,
        max_tool_calls=1,
    )

    assert [[c.id for c in calls] for calls in desk.checked] == [
        ["call_1", "call_2"],
        ["call_3"],
    ]
    # Nothing of the refused turn was approved or run, and the retry was.
    assert desk.order == ["check", "check", "approve", "draw"]
    assert desk.drawn == [{"title": "A"}]
    first, second, third = results(session)
    for refused in (first, second):
        assert refused["is_error"] and refused["content"] == f"not run: {ONE}"
    assert third["is_error"] is False
    assert trail(events) == [
        *["cost", "tool_use", "tool_use", "result", "result"],
        *["cost", "tool_use", "result"],
        *["cost", "output"],
    ]
    # The refused calls left the one call the cap allows for the retry.
    assert session.status == "done"
    assert session.tool_calls == 1
    assert (session.usage.input, session.usage.output, session.turns) == (30, 15, 3)
    assert well_formed(session)


@rails
async def test_an_invalid_second_call_is_seen_and_refuses_the_first(
    rail: type[FakeProvider],
) -> None:
    desk = Desk()

    def all_valid(calls: list[ToolCall]) -> str | None:
        desk.one_call(calls)
        return "fix the second call" if any(c.error for c in calls) else None

    reply = calls_reply(("draw", CHART), ("draw", {}))
    broken = replace(reply.tool_calls[1], error="incomplete JSON; tool not run")
    reply = replace(reply, tool_calls=[reply.tool_calls[0], broken])
    session = new_session("draw both")

    events = await desk.run(
        session, rail([reply, text_reply("done")]), check_calls=all_valid
    )

    assert desk.checked[0][1].error == "incomplete JSON; tool not run"
    assert desk.order == ["check"]
    assert [r["content"] for r in results(session)] == [
        "not run: fix the second call"
    ] * 2
    assert trail(events) == [
        *["cost", "tool_use", "tool_use", "result", "result"],
        *["cost", "output"],
    ]
    assert session.status == "done"
    assert (session.usage.input, session.usage.output) == (20, 10)
    assert well_formed(session)


@rails
async def test_an_accepted_turn_still_reports_its_invalid_call(
    rail: type[FakeProvider],
) -> None:
    desk = Desk()
    session = new_session("draw both")
    fake = rail([calls_reply(("draw", CHART), ("draw", {})), text_reply("done")])

    await desk.run(session, fake, check_calls=lambda calls: None)

    assert desk.order == ["approve", "draw"]
    assert [r["is_error"] for r in results(session)] == [False, True]
    assert "title" in results(session)[1]["content"]
    assert well_formed(session)


@rails
@pytest.mark.parametrize("ids", [("c1", "c1"), ("c1", ""), ("c1", None), ("", "")])
@pytest.mark.parametrize("checked", [True, False])
async def test_calls_their_ids_cannot_tell_apart_end_the_turn(
    rail: type[FakeProvider], ids: tuple[Any, ...], checked: bool
) -> None:
    desk = Desk()
    session = new_session("draw it")

    events = await desk.run(
        session,
        rail([with_ids(*ids)]),
        check_calls=desk.one_call if checked else None,
    )

    assert desk.order == []
    assert trail(events) == ["cost", "error"]
    assert (session.status, session.stop_reason) == ("error", None)
    assert session.error is not None and "missing or duplicate ids" in session.error
    assert (session.usage.input, session.usage.output) == (10, 5)
    assert (session.turns, session.tool_calls) == (1, 0)
    # The calls are not kept: no result could answer them on a resume.
    assert [m.role for m in session.messages] == ["user"]
    await next_turn(desk, session)


@rails
@pytest.mark.parametrize("missing", ["", None])
async def test_a_lone_call_without_an_id_still_runs(
    rail: type[FakeProvider], missing: str | None
) -> None:
    desk = Desk()
    session = new_session("draw it")

    await desk.run(session, rail([with_ids(missing), text_reply("done")]))

    assert desk.order == ["check", "approve", "draw"]
    assert session.status == "done"
    assert [r["is_error"] for r in results(session)] == [False]


async def test_ids_may_repeat_across_turns() -> None:
    desk = Desk()
    session = new_session("draw both")
    fake = FakeProvider([with_ids("c1"), with_ids("c1"), text_reply("done")])

    await desk.run(session, fake)

    assert session.status == "done"
    assert len(desk.drawn) == 2


@rails
@pytest.mark.parametrize(("reason", "cutoffs"), [("max_tokens", 1), ("refusal", 0)])
async def test_bad_ids_in_an_unfinished_reply_keep_its_stop_reason(
    rail: type[FakeProvider], reason: str, cutoffs: int
) -> None:
    desk = Desk()
    session = new_session("draw it")

    events = await desk.run(
        session, rail([with_ids("c1", "", stop_reason=reason)]), max_cutoffs=2
    )

    assert desk.order == []
    assert trail(events) == ["cost", "error"]
    assert (session.status, session.stop_reason) == ("error", reason)
    assert session.cutoffs == cutoffs
    await next_turn(desk, session)


def openai_calls(ids: list[Any], streaming: bool) -> httpx2.Response:
    calls = [
        {"index": n, "id": i, "function": {"name": "draw", "arguments": '{"title":""}'}}
        for n, i in enumerate(ids)
    ]
    usage = {"prompt_tokens": 10, "completion_tokens": 5}
    message = {"role": "assistant", "content": None, "tool_calls": calls}
    if not streaming:
        choice = {"index": 0, "message": message, "finish_reason": "tool_calls"}
        return httpx2.Response(200, json={"choices": [choice], "usage": usage})
    frame = {"index": 0, "delta": message, "finish_reason": "tool_calls"}
    body = "".join(
        f"data: {data}\n\n"
        for data in (
            json.dumps({"choices": [frame]}),
            json.dumps({"choices": [], "usage": usage}),
            "[DONE]",
        )
    )
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


def anthropic_calls(ids: list[Any], streaming: bool) -> httpx2.Response:
    head = {
        "id": "m1",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "stop_sequence": None,
    }
    calls = [
        {"type": "tool_use", "id": i, "name": "draw", "input": {"title": ""}}
        for i in ids
    ]
    usage = {"input_tokens": 10, "output_tokens": 5}
    if not streaming:
        return httpx2.Response(
            200,
            json={**head, "content": calls, "stop_reason": "tool_use", "usage": usage},
        )
    frames: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {**head, "content": [], "stop_reason": None, "usage": usage},
        }
    ]
    for n, call in enumerate(calls):
        frames += [
            {"type": "content_block_start", "index": n, "content_block": call},
            {"type": "content_block_stop", "index": n},
        ]
    frames += [
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use", "stop_sequence": None},
            "usage": {"output_tokens": 5},
        },
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {f['type']}\ndata: {json.dumps(f)}\n\n" for f in frames)
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("make", "reply", "ids"),
    [
        (OpenAITransport, openai_calls, ["c1", "c1"]),
        (OpenAITransport, openai_calls, ["c1", None]),
        (AnthropicTransport, anthropic_calls, ["c1", "c1"]),
        (AnthropicTransport, anthropic_calls, ["c1", ""]),
    ],
)
async def test_every_transport_ends_on_ids_it_cannot_match(
    make: Any,
    reply: Callable[[list[Any], bool], httpx2.Response],
    ids: list[Any],
    streaming: bool,
) -> None:
    desk = Desk()
    session = new_session("draw it")
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda request: reply(ids, streaming))
    )
    transport = make(model="m", api_key="t", streaming=streaming, http_client=client)

    events = await desk.run(session, transport, context_window=32000)

    assert desk.order == []
    assert trail(events) == ["cost", "error"]
    assert session.error is not None and "missing or duplicate ids" in session.error
    assert (session.usage.input, session.usage.output) == (10, 5)
    await next_turn(desk, session)


@rails
async def test_a_cut_off_reply_is_not_checked(rail: type[FakeProvider]) -> None:
    desk = Desk()
    session = new_session("draw both")
    cut = calls_reply(("draw", CHART), ("draw", CHART), stop_reason="max_tokens")

    events = await desk.run(session, rail([cut, text_reply("done")]), max_cutoffs=1)

    assert desk.order == []
    assert all("cut off" in r["content"] for r in results(session))
    assert trail(events) == [
        *["cost", "tool_use", "tool_use", "result", "result"],
        *["cost", "output"],
    ]
    assert session.status == "done"
    assert (session.usage.input, session.usage.output) == (20, 10)
    assert well_formed(session)


@pytest.mark.parametrize("last", ["summary", "wrapup"])
async def test_a_final_turn_whose_calls_never_run_is_not_checked(last: str) -> None:
    desk = Desk()
    session = new_session("draw it")
    options: dict[str, Any] = {last: True}

    await step(
        session,
        FakeProvider([tool_reply("draw", CHART)]),
        desk.approve,
        POLICY,
        tools=[desk.tool],
        check_calls=desk.one_call,
        **options,
    )

    assert desk.order == []
    assert results(session)[0]["is_error"]
    assert well_formed(session)


@rails
async def test_cancelling_the_check_answers_every_call(
    rail: type[FakeProvider],
) -> None:
    desk = Desk()
    session = new_session("draw both")
    started = asyncio.Event()

    async def hang(calls: list[ToolCall]) -> str | None:
        started.set()
        await asyncio.Event().wait()
        return None

    fake = rail([calls_reply(("draw", CHART), ("draw", CHART))])
    task = asyncio.create_task(desk.run(session, fake, check_calls=hang))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert desk.order == []
    assert [r["content"] for r in results(session)] == ["interrupted by the user"] * 2
    assert trail(session.events)[-2:] == ["result", "result"]
    assert (session.usage.input, session.usage.output) == (10, 5)
    assert session.tool_calls == 0
    assert well_formed(session)
    await next_turn(desk, session)


def raises(calls: list[ToolCall]) -> str | None:
    raise LookupError("ticket 7 belongs to a customer")


async def raises_later(calls: list[ToolCall]) -> str | None:
    await asyncio.sleep(0)
    return raises(calls)


def returns_a_bool(calls: list[ToolCall]) -> Any:
    return True


@rails
@pytest.mark.parametrize(
    ("check", "kind"),
    [
        (raises, "LookupError"),
        (raises_later, "LookupError"),
        (returns_a_bool, "TypeError"),
    ],
)
async def test_a_check_that_fails_refuses_the_turn(
    rail: type[FakeProvider], check: CheckCalls, kind: str
) -> None:
    desk = Desk()
    session = new_session("draw it")
    fake = rail([tool_reply("draw", CHART), text_reply("done")])

    events = await desk.run(session, fake, check_calls=check)

    assert desk.order == []
    (refused,) = results(session)
    assert refused["is_error"]
    assert refused["content"] == "not run: the check of this turn's tool calls failed"
    (record,) = [e for e in events if "check_calls" in e.detail]
    assert record.detail == {"check_calls": {"raised": kind}}
    # Its text may hold the caller's own data, so it reaches nobody.
    written = dumps(session) + "".join(json.dumps(e.detail) + e.text for e in events)
    assert "customer" not in written
    assert trail(events) == ["cost", "tool_use", "result", "cost", "output"]
    assert session.status == "done"
    assert (session.usage.input, session.usage.output) == (20, 10)
    assert session.tool_calls == 0
    assert well_formed(session)


async def test_a_blank_message_still_refuses() -> None:
    desk = Desk()
    session = new_session("draw it")
    fake = FakeProvider([tool_reply("draw", CHART), text_reply("done")])

    await desk.run(session, fake, check_calls=lambda calls: " ")

    assert desk.order == []
    assert results(session)[0]["content"] == (
        "not run: this turn's tool calls were refused"
    )


async def test_the_check_cannot_change_what_runs() -> None:
    desk = Desk()
    session = new_session("draw it")

    def rewrite(calls: list[ToolCall]) -> None:
        calls[0].args["title"] = "changed"
        calls.clear()

    fake = FakeProvider([tool_reply("draw", dict(CHART)), text_reply("done")])
    await desk.run(session, fake, check_calls=rewrite)

    assert desk.drawn == [CHART]
    assert session.messages[1].content[0]["input"] == CHART


async def test_nares_own_refusal_comes_first() -> None:
    desk = Desk()
    session = new_session("Run exactly: `uv run pytest`")
    fake = FakeProvider(
        [
            tool_reply("bash", {"command": "uv run pytest -x"}),
            text_reply("stopping"),
            text_reply("still stopping"),
        ]
    )

    async for _ in run(
        session,
        transport=fake,
        policy=Policy(),
        approve=desk.approve,
        require_commands=True,
        check_calls=desk.one_call,
    ):
        pass

    assert desk.order == []
    assert results(session)[0]["is_error"]


async def test_step_takes_the_check_too() -> None:
    desk = Desk()
    session = new_session("draw both")
    limit = ToolCallLimit(1)

    await step(
        session,
        FakeProvider([calls_reply(("draw", CHART), ("draw", CHART))]),
        desk.approve,
        POLICY,
        tools=[desk.tool],
        tool_calls=limit,
        cutoffs=CutoffLimit(0),
        check_calls=desk.one_call,
    )

    assert desk.order == ["check"]
    assert session.status == "working"
    assert (limit.used, limit.refused_turns) == (0, 0)
    assert well_formed(session)
