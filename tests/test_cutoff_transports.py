"""The two rails name a cut-off reply the same way: a reply that repeats one
span is stopped and reported as repetition, a reply the vendor cut at its cap
is max_tokens, and a stream that loops is stopped early rather than read to
the end.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest

from nare.loop import run
from nare.session import Message, new_session
from nare.transport.anthropic import AnthropicTransport
from nare.transport.openai import OpenAITransport

LOOP = " | 1"


def sse(payload: dict[str, Any], event: str | None = None) -> bytes:
    prefix = f"event: {event}\n" if event else ""
    return (prefix + "data: " + json.dumps(payload) + "\n\n").encode()


class Counted(httpx2.AsyncByteStream):
    """A response body that records how many chunks were read and whether it
    was closed, so a test can tell an early stop from a full read."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.pulled = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.pulled += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def openai_delta(
    content: str = "",
    *,
    reasoning: str | None = None,
    finish: str | None = None,
) -> bytes:
    delta: dict[str, Any] = {"content": content}
    if reasoning is not None:
        delta["reasoning_content"] = reasoning
    return sse({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})


OPENAI_USAGE = sse(
    {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 9}}
)
OPENAI_DONE = b"data: [DONE]\n\n"


def tool_delta(index: int, name: str, arguments: str) -> bytes:
    function = {"name": name, "arguments": arguments}
    part = {"index": index, "id": f"c{index}" if name else "", "function": function}
    return sse({"choices": [{"delta": {"tool_calls": [part]}}]})


def openai_transport(handler: Any, *, streaming: bool) -> OpenAITransport:
    return OpenAITransport(
        model="m",
        api_key="test",
        streaming=streaming,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )


def user(text: str = "go") -> list[Message]:
    return [Message("user", [{"type": "text", "text": text}])]


def stream_handler(body: Counted) -> Any:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=body,
        )

    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tail",
    ["aaaaa", "".join(f"{i:04x}" for i in range(400)) * 8],
    ids=["short", "passage"],
)
async def test_repeating_read_stops_the_entire_turn(tail: str) -> None:
    complete = '{"path": "café"}'
    prefix = '{"path":"'.ljust(4096, "a")
    # A complete sibling call must also be skipped. The first 4,096
    # characters alone must not stop the stream.
    body = Counted(
        [
            tool_delta(1, "read", prefix),
            tool_delta(0, "read", complete),
            tool_delta(1, "", tail),
            tool_delta(1, "", '"}'),
            openai_delta(finish="tool_calls"),
            OPENAI_USAGE,
            OPENAI_DONE,
        ]
    )
    transport = openai_transport(stream_handler(body), streaming=True)
    session = new_session("go")
    events = [
        event
        async for event in run(session, transport=transport, max_cutoffs=0, max_turns=1)
    ]

    assert session.stop_reason == "repetition"
    assert body.closed and body.pulled == 3
    assert session.tool_calls == 0
    [cost] = [event.detail for event in events if event.type == "cost"]
    assert cost["argument_chars"] == [len(complete), len(prefix + tail)]
    assert "café" not in str(cost) and "aaaaa" not in str(cost)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "start", "value"),
    [
        ("write", '{"path":"a","content":"', "abcd" * 4096),
        ("edit", '{"path":"a","old":"x","new":"', "abcd" * 4096),
        ("read", '{"path":"', "/".join(f"folder{i:x}" for i in range(640))),
    ],
    ids=["write", "edit", "varied-read"],
)
async def test_large_tool_arguments_are_preserved(
    name: str, start: str, value: str
) -> None:
    body = Counted(
        [
            tool_delta(0, name, start),
            tool_delta(0, "", value),
            tool_delta(0, "", '"}'),
            openai_delta(finish="tool_calls"),
            OPENAI_USAGE,
            OPENAI_DONE,
        ]
    )
    reply = await openai_transport(stream_handler(body), streaming=True).turn(
        user(), []
    )

    raw = start + value + '"}'
    assert reply.stop_reason == "tool_use"
    assert reply.tool_calls[0].args == json.loads(raw)
    assert reply.argument_chars == [len(raw)]


@pytest.mark.asyncio
async def test_nonstreaming_counts_unparsed_arguments_in_call_order() -> None:
    arguments = ['{ "path": "a" }', '{"path":', ""]
    calls = [
        {"id": str(i), "function": {"name": "read", "arguments": raw}}
        for i, raw in enumerate(arguments)
    ]
    choice = {"message": {"tool_calls": calls}, "finish_reason": "tool_calls"}

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"choices": [choice]})

    reply = await openai_transport(handler, streaming=False).turn(user(), [])
    assert reply.tool_calls[1].error
    assert reply.argument_chars == [len(raw) for raw in arguments]


@pytest.mark.asyncio
async def test_an_openai_stream_that_loops_is_stopped_early_as_repetition() -> None:
    frames = [openai_delta('{"findings":[')]
    frames += [openai_delta(LOOP) for _ in range(5000)]
    frames += [openai_delta("", finish="length"), OPENAI_USAGE, OPENAI_DONE]
    body = Counted(frames)

    reply = await openai_transport(stream_handler(body), streaming=True).turn(
        user(), []
    )

    assert reply.stop_reason == "repetition"
    assert reply.content[-1]["text"].startswith('{"findings":[')
    assert reply.tool_calls == []
    assert reply.argument_chars is None
    assert body.pulled < 1000
    assert body.closed


@pytest.mark.asyncio
async def test_an_openai_stream_that_loops_in_reasoning_is_stopped_too() -> None:
    frames = [openai_delta("", reasoning="no, just finish. ") for _ in range(3000)]
    frames += [openai_delta("{}", finish="stop"), OPENAI_USAGE, OPENAI_DONE]
    body = Counted(frames)

    reply = await openai_transport(stream_handler(body), streaming=True).turn(
        user(), []
    )

    assert reply.stop_reason == "repetition"
    assert body.pulled < 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["content", "reasoning_content"])
async def test_a_stream_repeating_a_whole_passage_is_closed_early(channel: str) -> None:
    # The runaway GLM stream had a 1,779-character cycle. Recreate its size
    # and irregular boundaries without keeping any of the original response.
    passage = "".join(f"Check setting {i:04x}.\n" for i in range(100))[:1779]
    text = "Looking at the settings.\n" + passage * 100
    frames = [
        sse({"choices": [{"delta": {channel: text[i : i + 23]}}]})
        for i in range(0, len(text), 23)
    ]
    body = Counted(frames)

    reply = await openai_transport(stream_handler(body), streaming=True).turn(
        user(), []
    )

    assert reply.stop_reason == "repetition"
    assert 8 * len(passage) <= body.pulled * 23 < 12 * len(passage)
    assert body.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["content", "reasoning_content"])
async def test_short_phrases_can_change_period_mid_stream(channel: str) -> None:
    phrase = "I will check the pending operation again now."
    text = "".join(phrase + ending for ending in (" ... ", " ", "\n", "\n\n") * 9)
    text += (phrase + " ... ") * 80
    body = Counted(
        [
            sse({"choices": [{"delta": {channel: text[i : i + 13]}}]})
            for i in range(0, len(text), 13)
        ]
    )
    reply = await openai_transport(stream_handler(body), streaming=True).turn(
        user(), []
    )
    assert reply.stop_reason == "repetition"
    assert body.pulled * 13 < 3300
    assert body.closed


@pytest.mark.asyncio
async def test_a_stream_that_drops_on_a_loop_is_repetition_not_a_retry() -> None:
    # No final marker: a dropped connection would normally be resent, but a
    # resend of a looping reply loops again, so the reply is reported as the
    # loop it is.
    frames = [openai_delta('{"a":[')] + [openai_delta(LOOP) for _ in range(600)]
    body = Counted(frames)

    reply = await openai_transport(stream_handler(body), streaming=True).turn(
        user(), []
    )

    assert reply.stop_reason == "repetition"


@pytest.mark.asyncio
async def test_a_stream_length_cut_with_no_content_is_max_tokens() -> None:
    frames = [openai_delta("", finish="length"), OPENAI_USAGE, OPENAI_DONE]
    body = Counted(frames)

    reply = await openai_transport(stream_handler(body), streaming=True).turn(
        user(), []
    )

    assert reply.stop_reason == "max_tokens"
    assert reply.content == []


@pytest.mark.asyncio
async def test_a_complete_stream_that_is_not_looping_is_unchanged() -> None:
    frames = [openai_delta("a short answer.", finish="stop"), OPENAI_USAGE, OPENAI_DONE]

    reply = await openai_transport(
        stream_handler(Counted(frames)), streaming=True
    ).turn(user(), [])

    assert reply.stop_reason == "end_turn"
    assert reply.content[-1] == {"type": "text", "text": "a short answer."}


def openai_json(content: str, finish: str) -> Any:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": finish,
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4},
            },
        )

    return handler


@pytest.mark.asyncio
async def test_a_finished_openai_reply_that_loops_is_repetition() -> None:
    reply = await openai_transport(
        openai_json('{"findings":[' + LOOP * 1000, "stop"), streaming=False
    ).turn(user(), [])

    assert reply.stop_reason == "repetition"


@pytest.mark.asyncio
async def test_an_openai_length_finish_is_max_tokens_without_streaming() -> None:
    reply = await openai_transport(openai_json("", "length"), streaming=False).turn(
        user(), []
    )

    assert reply.stop_reason == "max_tokens"


@pytest.mark.asyncio
async def test_a_valid_openai_reply_with_eight_identical_items_is_unchanged() -> None:
    content = json.dumps({"items": ["a"] * 8})

    reply = await openai_transport(openai_json(content, "stop"), streaming=False).turn(
        user(), []
    )

    assert reply.stop_reason == "end_turn"


def anthropic_events(*events: dict[str, Any]) -> list[bytes]:
    return [sse(event, event["type"]) for event in events]


ANTHROPIC_START: dict[str, Any] = {
    "type": "message_start",
    "message": {
        "id": "m",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 7,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    },
}


def anthropic_text(text: str) -> dict[str, Any]:
    return {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": text},
    }


def anthropic_transport(handler: Any, *, streaming: bool) -> AnthropicTransport:
    return AnthropicTransport(
        model="m",
        api_key="test",
        streaming=streaming,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )


@pytest.mark.asyncio
async def test_an_anthropic_stream_that_loops_is_stopped_early_as_repetition() -> None:
    events = [
        ANTHROPIC_START,
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
    ]
    events += [anthropic_text('{"findings":[')]
    events += [anthropic_text(LOOP) for _ in range(5000)]
    events += [{"type": "content_block_stop", "index": 0}, {"type": "message_stop"}]
    raw = [sse(e, e["type"]) for e in events]
    body = Counted(raw)

    reply = await anthropic_transport(stream_handler(body), streaming=True).turn(
        user(), []
    )

    assert reply.stop_reason == "repetition"
    assert reply.content == [
        {"type": "text", "text": reply.content[0]["text"]},
    ]
    assert reply.content[0]["text"].startswith('{"findings":[')
    assert reply.usage.input == 7
    assert reply.usage.incomplete
    assert reply.tool_calls == []
    assert body.pulled < 1000
    assert body.closed


@pytest.mark.asyncio
async def test_an_anthropic_finished_reply_that_loops_is_repetition() -> None:
    message = {
        "id": "m",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": [{"type": "text", "text": LOOP * 1000}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 4},
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=message)

    reply = await anthropic_transport(handler, streaming=False).turn(user(), [])

    assert reply.stop_reason == "repetition"


@pytest.mark.asyncio
async def test_an_anthropic_max_tokens_cut_is_max_tokens() -> None:
    message: dict[str, Any] = {
        "id": "m",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": [],
        "stop_reason": "max_tokens",
        "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 4},
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=message)

    reply = await anthropic_transport(handler, streaming=False).turn(user(), [])

    assert reply.stop_reason == "max_tokens"
    assert reply.content == []


@pytest.mark.parametrize("budgeted", [False, True])
async def test_loop_snapshot_is_not_a_zero_cost_receipt(budgeted: bool) -> None:
    from nare.accounting import Prices
    from nare.session import dumps, loads

    provisional = sse(
        {
            "choices": [],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "cost": 0},
        }
    )
    replies = [
        Counted([provisional, openai_delta("ab" * 1500)]),
        Counted([openai_delta("answer", finish="stop"), OPENAI_USAGE, OPENAI_DONE]),
    ]

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream", "x-litellm-id": "test"},
            stream=replies.pop(0),
        )

    session = new_session("go")
    events = [
        e
        async for e in run(
            session,
            transport=openai_transport(handler, streaming=True),
            max_cutoffs=1,
            prices=Prices(1, 2),
            budget_usd=1.0 if budgeted else None,
        )
    ]
    costs = [e.detail for e in events if e.type == "cost"]
    assert costs[0]["cost"] is None and costs[0]["incomplete"]
    assert costs[0]["input"] == 2
    assert session.usage.cost is None and session.usage.incomplete
    assert loads(dumps(session)).usage == session.usage
    if budgeted:
        assert session.stop_reason == "budget" and len(replies) == 1
    else:
        assert session.status == "done" and not replies
        assert session.usage.known_cost == costs[1]["cost"] == pytest.approx(0.000028)
        assert session.usage.total_tokens == 22


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"prompt_tokens": 3},
        {"prompt_tokens": True, "completion_tokens": 4},
        {"prompt_tokens": 5, "completion_tokens": -1},
    ],
)
async def test_nonstream_missing_counters_never_become_a_free_turn(raw: Any) -> None:
    from nare.accounting import Prices

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "answer"}, "finish_reason": "stop"}
                ],
                "usage": raw,
            },
        )

    session = new_session("go")
    _ = [
        e
        async for e in run(
            session,
            transport=openai_transport(handler, streaming=False),
            prices=Prices(1, 3),
        )
    ]
    assert session.status == "done"
    assert session.usage.cost is None and session.usage.incomplete
    assert session.usage.total_tokens >= 0


@pytest.mark.parametrize(
    "raw,reported,expected",
    [(None, "0.2", 0.2), ({"prompt_tokens": 0, "completion_tokens": 0}, None, 0.0)],
)
async def test_explicit_free_and_reported_prices_are_preserved(
    raw: Any, reported: str | None, expected: float
) -> None:
    from nare.accounting import Prices

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "answer"}, "finish_reason": "stop"}
                ],
                "usage": raw,
            },
            headers={"x-litellm-response-cost": reported} if reported else {},
        )

    session = new_session("go")
    _ = [
        e
        async for e in run(
            session,
            transport=openai_transport(handler, streaming=False),
            prices=Prices(1, 3),
        )
    ]
    assert session.usage.cost == expected
    assert session.usage.incomplete == (raw is None)


@pytest.mark.parametrize("limited", [True, False])
@pytest.mark.parametrize("tool_only", [True, False])
async def test_interrupted_stream_has_no_final_receipt(
    limited: bool, tool_only: bool
) -> None:
    from nare.accounting import Prices
    from nare.loop import RetryPolicy
    from test_retry import Sleeps

    replies = [
        Counted(
            [tool_delta(0, "read", '{"path":"') if tool_only else openai_delta("part")]
        ),
        Counted([openai_delta("answer", finish="stop"), OPENAI_USAGE, OPENAI_DONE]),
    ]

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, stream=replies.pop(0)
        )

    session = new_session("go")
    events = [
        event
        async for event in run(
            session,
            transport=openai_transport(handler, streaming=True),
            prices=Prices(1, 2),
            retry=RetryPolicy(retries=1, sleep=Sleeps()),
            budget_usd=1 if limited else None,
        )
    ]
    assert not any(e.type == "tool_use" for e in events)
    assert session.usage.cost is None and session.usage.incomplete
    if limited:
        assert session.status == "error" and session.retries == 0 and len(replies) == 1
    else:
        assert session.status == "done" and session.retries == 1 and not replies
        assert session.usage.known_cost == pytest.approx(0.000028)


@pytest.mark.parametrize("limited", [True, False])
@pytest.mark.parametrize("partial", [tool_delta(0, "read", '{"path":"'), OPENAI_USAGE])
async def test_error_frame_after_hidden_output_keeps_usage_incomplete(
    limited: bool,
    partial: bytes,
) -> None:
    from nare.accounting import Prices
    from nare.loop import RetryPolicy
    from test_retry import Sleeps, drive

    failed = Counted([partial, sse({"error": {"code": "504"}})])
    success = Counted(
        [openai_delta("answer", finish="stop"), OPENAI_USAGE, OPENAI_DONE]
    )
    replies = [failed, success]

    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, stream=replies.pop(0))

    session, events = await drive(
        openai_transport(handler, streaming=True),
        RetryPolicy(retries=1, sleep=Sleeps()),
        prices=Prices(1, 2),
        budget_usd=1 if limited else None,
    )
    assert failed.closed and session.usage.incomplete and session.usage.cost is None
    assert not any(e.type == "tool_use" for e in events)
    if limited:
        assert session.retries == 0 and session.status == "error" and not success.pulled
    else:
        assert session.retries == 1 and session.status == "done" and success.closed
        assert session.usage.known_cost == pytest.approx(0.000028)


async def test_dropped_anthropic_tool_call_counts_as_unpriced_generation() -> None:
    from nare.loop import RetryPolicy
    from test_retry import Sleeps

    start = {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "tool_use", "name": "read", "id": "c1", "input": {}},
    }
    body = Counted(anthropic_events(ANTHROPIC_START, start))
    session = new_session("go")
    events = [
        e
        async for e in run(
            session,
            transport=anthropic_transport(stream_handler(body), streaming=True),
            budget_usd=1,
            retry=RetryPolicy(retries=1, sleep=Sleeps()),
        )
    ]
    assert body.closed and session.status == "error" and session.retries == 0
    assert not any(e.type == "tool_use" for e in events)
    assert session.usage.incomplete and session.usage.cost is None
