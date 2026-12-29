"""Images a library caller attaches to a user turn, checked on the wire."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from io import BytesIO
from typing import Any

import httpx2
import pytest
from PIL import Image

from nare import Tool, append_user_image, dumps, fork, loads, new_session
from nare.compact import apply_summary, compact, context_chars, estimate, plan_summary
from nare.events import Event
from nare.images import MAX_IMAGE_BYTES
from nare.loop import CapacityQueue, RetryPolicy, run, step
from nare.session import Message, Session, append_user_text, reopen
from nare.tools import Policy, approve_all
from nare.transport import Reply
from nare.transport.anthropic import AnthropicTransport
from nare.transport.anthropic import messages_from as anthropic_messages
from nare.transport.openai import OpenAITransport
from nare.transport.openai import messages_from as openai_messages

NONE = Policy(tools=frozenset())
DRAW = Policy(tools=frozenset({"draw"}), pending=frozenset({"draw"}))
RAILS = ("openai", "anthropic")


def picture(
    color: str = "blue", size: tuple[int, int] = (16, 16), kind: str = "PNG"
) -> bytes:
    out = BytesIO()
    Image.new("RGB", size, color).save(out, format=kind)
    return out.getvalue()


BLUE, RED, GREEN = picture("blue"), picture("red"), picture("green")


def encoded(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


async def _draw(args: dict[str, Any]) -> str:
    return f"drew {args['color']}"


DRAW_TOOL = Tool(
    "draw",
    "Redraw the chart.",
    {
        "type": "object",
        "properties": {"color": {"type": "string"}},
        "required": ["color"],
    },
    _draw,
)


def said(rail: str, text: str, tokens: int = 50) -> httpx2.Response:
    if rail == "openai":
        body: dict[str, Any] = {
            "choices": [{"finish_reason": "stop", "message": {"content": text}}],
            "usage": {"prompt_tokens": tokens, "completion_tokens": 1},
        }
    else:
        body = {
            "id": "m1",
            "type": "message",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": tokens, "output_tokens": 1},
        }
    return httpx2.Response(200, json=body)


def called(rail: str, call_id: str, color: str) -> httpx2.Response:
    if rail == "openai":
        function = {"name": "draw", "arguments": json.dumps({"color": color})}
        body: dict[str, Any] = {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {"id": call_id, "type": "function", "function": function}
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 1},
        }
    else:
        body = {
            "id": "m1",
            "type": "message",
            "role": "assistant",
            "model": "m",
            "content": [
                {
                    "type": "tool_use",
                    "id": call_id,
                    "name": "draw",
                    "input": {"color": color},
                }
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 50, "output_tokens": 1},
        }
    return httpx2.Response(200, json=body)


class Endpoint:
    """Records request bodies and answers from a script, then with "ok"."""

    def __init__(self, rail: str, *responses: httpx2.Response) -> None:
        self.rail = rail
        self.sent: list[dict[str, Any]] = []
        self.responses = list(responses)

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(404)
        self.sent.append(json.loads(request.content))
        return self.responses.pop(0) if self.responses else said(self.rail, "ok")

    def transport(self, **options: Any) -> Any:
        factory: Any = OpenAITransport if self.rail == "openai" else AnthropicTransport
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(self.answer))
        return factory(
            model="m",
            api_key="test",
            http_client=client,
            **{"image_input": True, **options},
        )


async def drive(
    s: Session, transport: Any, *, window: int = 32000, **options: Any
) -> list[Event]:
    options.setdefault("policy", NONE)
    return [
        event
        async for event in run(s, transport=transport, context_window=window, **options)
    ]


def user_images(rail: str, body: dict[str, Any]) -> list[str]:
    """The base64 of every image in a user turn, in order."""
    found = []
    for message in body["messages"]:
        if message["role"] != "user" or not isinstance(message["content"], list):
            continue
        for part in message["content"]:
            if part["type"] == "image_url":
                found.append(part["image_url"]["url"].partition(";base64,")[2])
            elif part["type"] == "image":
                found.append(part["source"]["data"])
    return found


def paired(rail: str, body: dict[str, Any]) -> bool:
    calls: list[str] = []
    results: list[str] = []
    for message in body["messages"]:
        if rail == "openai":
            calls += [c["id"] for c in message.get("tool_calls") or []]
            if message["role"] == "tool":
                results.append(message["tool_call_id"])
        else:
            content = message["content"]
            calls += [b["id"] for b in content if b["type"] == "tool_use"]
            results += [b["tool_use_id"] for b in content if b["type"] == "tool_result"]
    return bool(calls) and calls == results


# The request bodies.


@pytest.mark.parametrize("rail", RAILS)
async def test_first_turn_image_is_sent_exactly_once(rail: str) -> None:
    endpoint = Endpoint(rail)
    s = new_session("Describe the chart.")
    append_user_image(s, BLUE, "image/png")
    await drive(s, endpoint.transport())
    assert s.status == "done", s.error
    (body,) = endpoint.sent
    (message,) = body["messages"]
    assert message["role"] == "user"
    assert message["content"][0] == {"type": "text", "text": "Describe the chart."}
    part = message["content"][1]
    if rail == "openai":
        assert part == {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64," + encoded(BLUE)},
        }
    else:
        part.pop("cache_control")
        assert part == {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": encoded(BLUE),
            },
        }
    assert json.dumps(body).count(encoded(BLUE)) == 1


@pytest.mark.parametrize("rail", RAILS)
async def test_image_after_a_text_tool_result_is_sent_exactly_once(
    rail: str,
) -> None:
    endpoint = Endpoint(rail, called(rail, "c1", "blue"))
    s = new_session("Draw the chart.")
    policy = replace(DRAW, image_input=True)
    transport = endpoint.transport()
    await step(s, transport, approve_all, policy, tools=[DRAW_TOOL])
    append_user_text(s, "The chart now:")
    append_user_image(s, BLUE, "image/png")
    append_user_text(s, "Is it blue?")
    await step(s, transport, approve_all, policy, tools=[DRAW_TOOL])
    assert s.status == "done", s.error
    body = endpoint.sent[1]
    assert user_images(rail, body) == [encoded(BLUE)]
    assert json.dumps(body).count(encoded(BLUE)) == 1
    assert paired(rail, body)
    if rail == "openai":
        assert [m["role"] for m in body["messages"]] == [
            "user",
            "assistant",
            "tool",
            "user",
        ]
        assert body["messages"][2]["content"] == "drew blue"
        kinds = [p["type"] for p in body["messages"][3]["content"]]
        assert kinds == ["text", "image_url", "text"]
    else:
        kinds = [b["type"] for b in body["messages"][2]["content"]]
        assert kinds == ["tool_result", "text", "image", "text"]


@pytest.mark.parametrize("rail", RAILS)
async def test_the_inbox_can_attach_an_image_between_turns(rail: str) -> None:
    endpoint = Endpoint(rail, called(rail, "c1", "red"))
    s = new_session("Make the chart red.")
    append_user_image(s, BLUE, "image/png", current=True)
    turns = 0

    def inbox() -> list[str]:
        nonlocal turns
        turns += 1
        if turns == 2:
            append_user_image(s, RED, "image/png", current=True)
            return ["The chart was redrawn."]
        return []

    await drive(s, endpoint.transport(), policy=DRAW, tools=[DRAW_TOOL], inbox=inbox)
    assert s.status == "done", s.error
    assert [user_images(rail, b) for b in endpoint.sent] == [
        [encoded(BLUE)],
        [encoded(RED)],
    ]
    assert "The chart was redrawn." in json.dumps(endpoint.sent[1])


@pytest.mark.parametrize("rail", RAILS)
async def test_images_are_kept_by_default(rail: str) -> None:
    endpoint = Endpoint(rail)
    s = new_session("First chart.")
    append_user_image(s, BLUE, "image/png")
    await drive(s, endpoint.transport())
    reopen(s, "Second chart.")
    append_user_image(s, RED, "image/png")
    await drive(s, endpoint.transport())
    assert user_images(rail, endpoint.sent[-1]) == [encoded(BLUE), encoded(RED)]


@pytest.mark.parametrize("rail", RAILS)
async def test_replacement_leaves_only_the_newest_and_keeps_calls_paired(
    rail: str,
) -> None:
    endpoint = Endpoint(rail, called(rail, "c1", "red"), called(rail, "c2", "green"))
    s = new_session("Here is the chart:")
    append_user_image(s, BLUE, "image/png", current=True)
    append_user_text(s, "Make it green.")
    policy = replace(DRAW, image_input=True)
    transport = endpoint.transport()
    for chart in (RED, GREEN):
        await step(s, transport, approve_all, policy, tools=[DRAW_TOOL])
        append_user_image(s, chart, "image/png", current=True)
    await step(s, transport, approve_all, policy, tools=[DRAW_TOOL])
    assert s.status == "done", s.error
    body = endpoint.sent[-1]
    assert user_images(rail, body) == [encoded(GREEN)]
    wire = json.dumps(body)
    assert encoded(BLUE) not in wire and encoded(RED) not in wire
    assert "Here is the chart:" in wire and "Make it green." in wire
    assert "drew red" in wire and "drew green" in wire
    assert paired(rail, body)


@pytest.mark.parametrize("rail", RAILS)
def test_a_read_image_and_an_attached_image_share_a_turn(rail: str) -> None:
    source = {"type": "base64", "media_type": "image/png", "data": encoded(RED)}
    s = Session("s")
    s.messages = [
        Message("user", [{"type": "text", "text": "go"}]),
        Message(
            "assistant", [{"type": "tool_use", "id": "c1", "name": "read", "input": {}}]
        ),
        Message(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "c1",
                    "content": "Read image",
                    "image": {
                        "type": "image",
                        "width": 16,
                        "height": 16,
                        "source": source,
                    },
                }
            ],
        ),
    ]
    append_user_image(s, BLUE, "image/png")
    convert = openai_messages if rail == "openai" else anthropic_messages
    wire = json.dumps(convert(s.messages, image_input=True))
    assert wire.count(encoded(BLUE)) == 1 and wire.count(encoded(RED)) == 1


def test_text_only_requests_are_what_they_were() -> None:
    messages = [
        Message("user", [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]),
        Message(
            "assistant",
            [
                {"type": "text", "text": "c"},
                {"type": "tool_use", "id": "c1", "name": "read", "input": {"p": 1}},
            ],
        ),
        Message(
            "user",
            [
                {"type": "tool_result", "tool_use_id": "c1", "content": "d"},
                {"type": "text", "text": "e"},
            ],
        ),
    ]
    assert json.dumps(openai_messages(messages, image_input=True)) == (
        '[{"role": "user", "content": "a\\nb"}, '
        '{"role": "assistant", "content": "c", "tool_calls": [{"id": "c1", '
        '"type": "function", "function": {"name": "read", '
        '"arguments": "{\\"p\\": 1}"}}]}, '
        '{"role": "tool", "tool_call_id": "c1", "content": "d"}, '
        '{"role": "user", "content": "e"}]'
    )
    assert json.dumps(anthropic_messages(messages, image_input=True)) == json.dumps(
        [{"role": m.role, "content": m.content} for m in messages]
    )


# Refusals.


@pytest.mark.parametrize(
    "data,media_type,reason",
    [
        (None, "image/png", "bytes"),
        (b"", "image/png", "empty"),
        ("image/png", BLUE, "bytes"),
        (BLUE, None, "image/png"),
        (picture(kind="GIF"), "image/gif", "PNG/JPEG"),
        (picture(kind="GIF"), "image/png", "PNG/JPEG"),
        (BLUE, "image/jpeg", "image/png"),
        (b"\x89PNG\r\n\x1a\ninvalid", "image/png", "invalid image"),
        (BLUE + b"x" * MAX_IMAGE_BYTES, "image/png", "bytes"),
        (picture(size=(5000, 5000)), "image/png", "pixels"),
        (picture(size=(8001, 1)), "image/png", "8000"),
    ],
)
def test_a_bad_image_is_refused_and_leaves_the_session_alone(
    data: Any, media_type: Any, reason: str
) -> None:
    s = new_session("go")
    before = dumps(s)
    with pytest.raises(ValueError, match=reason) as caught:
        append_user_image(s, data, media_type)
    assert dumps(s) == before and not s.events
    assert "iVBOR" not in str(caught.value) and "\\x89" not in str(caught.value)


def test_an_image_never_separates_a_call_from_its_result() -> None:
    s = new_session("go")
    s.messages.append(
        Message(
            "assistant", [{"type": "tool_use", "id": "c1", "name": "x", "input": {}}]
        )
    )
    with pytest.raises(ValueError, match="tool results"):
        append_user_image(s, BLUE, "image/png")
    assert len(s.messages) == 2


class TextOnly:
    """A caller's transport that says nothing about images."""

    model = "text-only"

    def __init__(self) -> None:
        self.asked = 0

    async def context_window(self) -> int:
        return 32000

    async def turn(self, messages: Any, tools: Any) -> Reply:
        self.asked += 1
        raise AssertionError("the request must not be made")


@pytest.mark.parametrize("compaction", ["elide", "summary"])
async def test_a_transport_without_image_support_refuses_the_turn(
    compaction: Any,
) -> None:
    transport = TextOnly()
    s = new_session("go")
    append_user_image(s, BLUE, "image/png")
    events = await drive(s, transport, compaction=compaction)
    assert transport.asked == 0 and s.turns == 0 and s.tool_calls == 0
    assert s.status == "error" and s.error is not None
    assert "TextOnly/model=text-only does not accept image input" in s.error
    assert [e.text for e in events if e.type == "error"] == [s.error]


@pytest.mark.parametrize("rail", RAILS)
async def test_image_input_off_refuses_the_turn(rail: str) -> None:
    endpoint = Endpoint(rail)
    s = new_session("go")
    append_user_image(s, BLUE, "image/png")
    await drive(s, endpoint.transport(image_input=False))
    assert endpoint.sent == [] and s.turns == 0
    assert "does not accept image input" in str(s.error)
    # The image is still there for a transport that can show it.
    reopen(s)
    await drive(s, endpoint.transport())
    assert s.status == "done" and user_images(rail, endpoint.sent[0]) == [encoded(BLUE)]


@pytest.mark.parametrize("rail", RAILS)
def test_the_wire_format_never_withholds_an_attached_image(rail: str) -> None:
    convert = openai_messages if rail == "openai" else anthropic_messages
    s = new_session("go")
    append_user_image(s, BLUE, "image/png")
    with pytest.raises(ValueError, match="rail/model=x does not accept image input"):
        convert(s.messages, image_input=False, image_model="rail/model=x")
    with pytest.raises(ValueError, match="attach it again"):
        convert(loads(dumps(s)).messages, image_input=True)


async def test_escalation_to_a_text_transport_refuses_the_turn() -> None:
    first = Endpoint("openai", said("openai", "1"), said("openai", "1"))
    second = TextOnly()
    s = new_session("Answer with a number.")
    append_user_image(s, BLUE, "image/png")
    await drive(
        s,
        first.transport(),
        escalation=second,
        schema={"type": "integer"},
        check=lambda answer: ["not that number"],
        max_corrections=4,
    )
    assert len(first.sent) == 2 and second.asked == 0
    assert s.status == "error"
    assert "TextOnly/model=text-only does not accept image input" in str(s.error)


# Resends, recovery and compaction.


@pytest.mark.parametrize("rail", RAILS)
async def test_a_resend_sends_the_same_image(rail: str) -> None:
    endpoint = Endpoint(rail, httpx2.Response(503, json={"error": {"message": "x"}}))
    s = new_session("go")
    append_user_image(s, BLUE, "image/png")

    async def sleep(_: float) -> None:
        return None

    await drive(s, endpoint.transport(), retry=RetryPolicy(2, sleep=sleep))
    assert s.status == "done" and s.retries == 1
    assert endpoint.sent[0] == endpoint.sent[1]
    assert user_images(rail, endpoint.sent[1]) == [encoded(BLUE)]


@pytest.mark.parametrize("rail", RAILS)
async def test_the_turn_limit_summary_still_shows_the_image(rail: str) -> None:
    endpoint = Endpoint(rail, called(rail, "c1", "red"))
    s = new_session("go")
    append_user_image(s, BLUE, "image/png")
    await drive(s, endpoint.transport(), policy=DRAW, tools=[DRAW_TOOL], max_turns=1)
    assert s.stop_reason == "max_turns"
    assert [user_images(rail, b) for b in endpoint.sent] == [[encoded(BLUE)]] * 2


def exchange(n: int, size: int = 2000) -> list[Message]:
    call = f"c{n}"
    return [
        Message(
            "assistant",
            [{"type": "tool_use", "id": call, "name": "read", "input": {"path": "a"}}],
        ),
        Message(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": call,
                    "is_error": False,
                    "content": f"{n}" * size,
                }
            ],
        ),
    ]


def data_of(s: Session) -> list[str]:
    return [
        b["source"]["data"]
        for m in s.messages
        for b in m.content
        if b.get("type") == "image"
    ]


def test_estimates_count_the_image_by_its_size() -> None:
    s = new_session("go")
    plain = estimate(s)
    append_user_image(s, picture(size=(640, 480)), "image/png")
    # 20 by 15 patches at four tokens each.
    assert 1200 <= estimate(s) - plain < 1400
    big = new_session("go")
    append_user_image(big, picture(size=(1280, 960)), "image/png")
    assert estimate(big) - estimate(s) == pytest.approx(3600, abs=10)


@pytest.mark.parametrize("rail", RAILS)
async def test_the_context_check_counts_the_image(rail: str) -> None:
    endpoint = Endpoint(rail)
    s = new_session("go")
    append_user_image(s, picture(size=(1280, 960)), "image/png")
    await drive(s, endpoint.transport(), window=4000)
    assert endpoint.sent == [] and s.stop_reason == "context"
    assert len(data_of(s)) == 1


def test_compaction_drops_older_images_but_never_the_current_one() -> None:
    s = new_session("First chart:")
    append_user_image(s, picture("blue", (640, 480)), "image/png")
    s.messages += exchange(1, 40)
    append_user_image(s, picture("red", (640, 480)), "image/png")
    s.messages += exchange(2, 40)
    append_user_image(s, picture("green", (640, 480)), "image/png")
    s.messages += [*exchange(3, 40), *exchange(4, 40)]
    report = compact(s, 2000)
    assert report is not None and report.images == 2
    assert data_of(s) == [encoded(picture("green", (640, 480)))]
    assert "First chart:" in str(s.messages[0].content)
    assert "no longer shown" in str(s.messages[0].content)


def test_compaction_leaves_images_alone_once_it_fits() -> None:
    s = new_session("First chart:")
    append_user_image(s, picture("blue", (320, 320)), "image/png")
    s.messages += exchange(1, 20000)
    append_user_image(s, picture("red", (320, 320)), "image/png")
    s.messages += [*exchange(2, 40), *exchange(3, 40)]
    report = compact(s, 6000)
    assert report is not None and report.elided == 1 and report.images == 0
    assert len(data_of(s)) == 2


async def test_dropped_images_are_reported() -> None:
    endpoint = Endpoint("openai")
    s = new_session("First chart:")
    append_user_image(s, picture("blue", (640, 480)), "image/png")
    s.messages += exchange(1, 40)
    append_user_image(s, picture("red", (640, 480)), "image/png")
    s.messages += [*exchange(2, 40), *exchange(3, 40)]
    events = await drive(s, endpoint.transport(), window=3000)
    assert s.status == "done", s.error
    (notice,) = [e for e in events if "compaction" in e.detail]
    assert notice.detail["compaction"]["images"] == 1
    assert "1 older attached image" in notice.text
    assert user_images("openai", endpoint.sent[0]) == [
        encoded(picture("red", (640, 480)))
    ]


@pytest.mark.parametrize("rail", RAILS)
async def test_overflow_recovery_keeps_the_current_image(rail: str) -> None:
    error = (
        {"code": "context_length_exceeded", "message": "too long"}
        if rail == "openai"
        else {"type": "invalid_request_error", "message": "prompt is too long: 9 > 8"}
    )
    endpoint = Endpoint(
        rail, httpx2.Response(400, json={"type": "error", "error": error})
    )
    s = new_session("The chart:")
    append_user_image(s, BLUE, "image/png")
    for n in range(1, 5):
        s.messages += exchange(n)
    append_user_text(s, "go on")
    events = await drive(s, endpoint.transport(), policy=Policy(frozenset({"read"})))
    assert s.status == "done", s.error
    assert any(e.detail.get("context_recovery") for e in events)
    assert [user_images(rail, b) for b in endpoint.sent] == [[encoded(BLUE)]] * 2


@pytest.mark.parametrize("rail", RAILS)
async def test_a_summary_sees_the_image_and_carries_the_current_one(rail: str) -> None:
    endpoint = Endpoint(rail, said(rail, "the summary"))
    s = new_session("go")
    s.messages += exchange(1, 9000)
    append_user_text(s, "Old chart:")
    append_user_image(s, BLUE, "image/png")
    s.messages += exchange(2, 9000)
    append_user_text(s, "New chart:")
    append_user_image(s, RED, "image/png")
    s.messages += [*exchange(3, 9000), *exchange(4, 400), *exchange(5, 400)]
    events = await drive(
        s,
        endpoint.transport(max_tokens=500),
        window=9000,
        policy=Policy(frozenset({"read"})),
        compaction="summary",
    )
    assert s.status == "done", s.error
    summary, turn = endpoint.sent
    assert user_images(rail, summary) == [encoded(BLUE), encoded(RED)]
    assert user_images(rail, turn) == [encoded(RED)]
    text = json.dumps(turn)
    assert text.index("New chart:") < text.index(encoded(RED))
    assert "Old chart:" in text and "no longer shown" in text
    (notice,) = [e for e in events if "compaction" in e.detail]
    assert notice.detail["compaction"]["images"] == 1
    assert encoded(BLUE) not in json.dumps(s.summaries)


def test_a_summary_keeps_an_image_in_the_task() -> None:
    s = new_session("The chart:")
    append_user_image(s, BLUE, "image/png")
    for n in range(1, 5):
        s.messages += exchange(n, 6000)
    plan = plan_summary(s, 6000)
    assert plan is not None
    report = apply_summary(s, plan, "notes", 6000)
    assert report is not None and report.images == 0
    assert data_of(s) == [encoded(BLUE)]


# Signed thinking and prompt caching.


def thinking(signature: str) -> dict[str, Any]:
    return {"type": "thinking", "thinking": "hm", "signature": signature}


def test_replacing_an_image_drops_only_the_thinking_made_after_it() -> None:
    s = new_session("go")
    s.messages.append(
        Message("assistant", [thinking("s1"), {"type": "text", "text": "a"}])
    )
    append_user_image(s, BLUE, "image/png", current=True)
    s.messages.append(
        Message("assistant", [thinking("s2"), {"type": "text", "text": "b"}])
    )
    append_user_image(s, BLUE, "image/png", current=True)
    assert "s1" in str(s.messages) and "s2" in str(s.messages)
    append_user_image(s, RED, "image/png", current=True)
    assert "s1" in str(s.messages) and "s2" not in str(s.messages)
    assert data_of(s) == [encoded(RED)]


async def test_the_cache_breakpoint_sits_on_a_trailing_image() -> None:
    for rail, options in (("openai", {"cache_breakpoints": True}), ("anthropic", {})):
        endpoint = Endpoint(rail)
        s = new_session("go")
        append_user_image(s, BLUE, "image/png")
        await drive(s, endpoint.transport(**options))
        reopen(s, "and now?")
        await drive(s, endpoint.transport(**options))
        first, second = (b["messages"] for b in endpoint.sent)
        mark = first[0]["content"][-1].pop("cache_control")
        assert mark == {"type": "ephemeral"}
        assert second[0] == first[0]


# The session file, events and errors.


def test_the_session_file_holds_no_image_bytes() -> None:
    s = new_session("password: privatevalue1")
    append_user_image(s, BLUE, "image/png", current=True)
    saved = dumps(s)
    assert encoded(BLUE) not in saved and "privatevalue1" not in saved
    block = json.loads(saved)["messages"][0]["content"][1]
    assert block["source"] == {"type": "base64", "media_type": "image/png"}
    assert (block["width"], block["height"], block["size"]) == (16, 16, len(BLUE))
    assert data_of(s) == [encoded(BLUE)], "saving changed the live session"
    assert data_of(fork(s)) == [encoded(BLUE)]


@pytest.mark.parametrize("rail", RAILS)
async def test_a_resume_is_refused_until_the_image_is_attached_again(
    rail: str,
) -> None:
    endpoint = Endpoint(rail)
    s = new_session("Two charts.")
    append_user_image(s, BLUE, "image/png")
    append_user_image(s, RED, "image/png")
    s.messages.append(
        Message("assistant", [thinking("s1"), {"type": "text", "text": "seen"}])
    )
    append_user_text(s, "Compare them.")
    s = loads(dumps(s))
    await drive(s, endpoint.transport())
    assert endpoint.sent == []
    assert "attach it again" in str(s.error) and "16x16" in str(s.error)

    append_user_image(s, RED, "image/png")
    reopen(s)
    await drive(s, endpoint.transport())
    assert endpoint.sent == [] and "attach it again" in str(s.error)

    append_user_image(s, BLUE, "image/png")
    reopen(s)
    await drive(s, endpoint.transport())
    assert s.status == "done", s.error
    assert user_images(rail, endpoint.sent[0]) == [encoded(BLUE), encoded(RED)]
    assert "s1" in str(s.messages)


async def test_a_resumed_current_image_takes_a_newer_one() -> None:
    endpoint = Endpoint("openai")
    s = new_session("go")
    append_user_image(s, BLUE, "image/png", current=True)
    s = loads(dumps(s))
    append_user_image(s, RED, "image/png", current=True)
    await drive(s, endpoint.transport())
    assert user_images("openai", endpoint.sent[0]) == [encoded(RED)]


async def test_attaching_emits_the_type_and_size_only() -> None:
    s = new_session("go")
    append_user_image(s, BLUE, "image/png")
    events = await drive(s, Endpoint("openai").transport())
    (attached,) = [e for e in events if "attached_image" in e.detail]
    assert attached.type == "progress"
    assert attached.detail["attached_image"] == {
        "media_type": "image/png",
        "width": 16,
        "height": 16,
        "size": len(BLUE),
        "replaced": False,
    }
    assert encoded(BLUE) not in json.dumps([e.wire() for e in events])


@pytest.mark.parametrize("rail", RAILS)
async def test_a_provider_that_echoes_the_image_does_not_leak_it(rail: str) -> None:
    data = encoded(BLUE)
    echo = {
        "type": "error",
        "error": {
            "type": "api_error",
            "message": f"cannot decode data:image/png;base64,{data} "
            f"(starts with {data[:40]}...)",
        },
    }
    endpoint = Endpoint(
        rail, httpx2.Response(503, json=echo), httpx2.Response(400, json=echo)
    )

    async def sleep(_: float) -> None:
        return None

    s = new_session("go")
    append_user_image(s, BLUE, "image/png")
    events = await drive(s, endpoint.transport(), retry=RetryPolicy(2, sleep=sleep))
    assert s.status == "error" and s.retries == 1
    assert "cannot decode" in str(s.error)
    everything = json.dumps([e.wire() for e in events]) + str(s.error) + dumps(s)
    assert data not in everything and data[:40] not in everything


async def test_a_queued_request_sends_the_same_image() -> None:
    refusal = httpx2.Response(429, json={"error": {"message": "max_parallel_requests"}})
    endpoint = Endpoint("openai", refusal)

    async def sleep(_: float) -> None:
        return None

    s = new_session("go")
    append_user_image(s, BLUE, "image/png")
    await drive(s, endpoint.transport(), capacity=CapacityQueue(sleep=sleep))
    assert s.status == "done" and s.capacity_refusals == 1
    assert endpoint.sent[0] == endpoint.sent[1]


def test_context_chars_never_counts_the_base64() -> None:
    s = new_session("go")
    append_user_image(s, BLUE, "image/png")
    live = context_chars(s.messages)
    s.messages[0].content[1]["source"]["data"] = "A" * 1_000_000
    assert context_chars(s.messages) == live
