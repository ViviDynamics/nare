import dataclasses
import json
import logging
import os
from typing import Any, cast, get_args

import httpx2
import pytest

from fake_provider import FakeProvider, text_reply
from nare.session import Message, Usage
from nare.transport import EFFORTS, Reply, StopReason, ToolCall, make_transport
from nare.transport.anthropic import (
    _STOP_REASONS,
    DEFAULT_MAX_TOKENS,
    EFFORT_MAX_TOKENS,
    NONSTREAMING_MAX_TOKENS,
    AnthropicTransport,
    messages_from,
    stop_reason_from,
    usage_from,
)


def test_stop_reason_vocabulary_is_exact() -> None:
    # repetition is nare's own stop: the transport found the reply looping.
    assert set(get_args(StopReason)) == {
        "end_turn",
        "tool_use",
        "max_tokens",
        "stop_sequence",
        "refusal",
        "schema_violation",
        "repetition",
    }


async def test_fake_provider_replays_in_order() -> None:
    fake = FakeProvider([text_reply("one"), text_reply("two")])
    first = await fake.turn([Message("user", [])], [])
    second = await fake.turn([Message("user", [])], [])
    assert first.content[0]["text"] == "one"
    assert second.content[0]["text"] == "two"
    assert len(fake.calls) == 2


async def test_fake_provider_raises_when_exhausted() -> None:
    with pytest.raises(AssertionError, match="ran out"):
        await FakeProvider([]).turn([], [])


def test_reply_is_frozen() -> None:
    reply = Reply(content=[], tool_calls=[], usage=Usage(), stop_reason="end_turn")
    with pytest.raises(dataclasses.FrozenInstanceError):
        reply.__setattr__("stop_reason", "tool_use")


def test_tool_call_carries_id_name_and_args() -> None:
    call = ToolCall(id="c1", name="read", args={"path": "x.py"})
    assert (call.id, call.name, call.args) == ("c1", "read", {"path": "x.py"})


async def test_recorded_calls_are_snapshots_not_live_references() -> None:
    messages = [Message("user", [{"type": "text", "text": "one"}])]
    tools = [{"name": "read"}]
    fake = FakeProvider([text_reply("ok")])
    await fake.turn(messages, tools)
    # Mutating the caller's objects after the call must not rewrite history:
    # later tasks assert on fake.calls to prove what a transport really saw.
    messages[0].content.append({"type": "text", "text": "two"})
    tools.append({"name": "write"})
    recorded_messages, recorded_tools = fake.calls[0]
    assert recorded_messages[0].content == [{"type": "text", "text": "one"}]
    assert recorded_tools == [{"name": "read"}]


def build(**kwargs: Any) -> AnthropicTransport:
    params: dict[str, Any] = {"model": "claude-sonnet-5", "api_key": "test-key"}
    params.update(kwargs)
    return AnthropicTransport(**params)


def test_max_tokens_defaults_to_8192() -> None:
    assert build().max_tokens == DEFAULT_MAX_TOKENS


def test_explicit_max_tokens_is_bound() -> None:
    assert build(max_tokens=512).max_tokens == 512


def test_no_effort_means_no_thinking_and_no_output_config() -> None:
    t = build()
    assert t.thinking is None
    assert t.output_config is None


def test_the_effort_levels_are_the_five_anthropic_documents() -> None:
    assert EFFORTS == ("low", "medium", "high", "xhigh", "max")


@pytest.mark.parametrize("effort", EFFORTS)
def test_effort_renders_output_config_with_adaptive_thinking(effort: str) -> None:
    t = build(effort=effort)
    assert t.thinking == {"type": "adaptive"}
    assert t.output_config == {"effort": effort}
    # Adaptive thinking counts toward max_tokens, so the default leaves room.
    assert t.max_tokens == NONSTREAMING_MAX_TOKENS == 21333


def test_effort_streaming_defaults_to_a_larger_max_tokens() -> None:
    assert build(effort="xhigh", streaming=True).max_tokens == EFFORT_MAX_TOKENS
    assert EFFORT_MAX_TOKENS == 64000


def test_effort_with_an_explicit_max_tokens_keeps_it() -> None:
    assert build(effort="high", max_tokens=4096).max_tokens == 4096


@pytest.mark.parametrize("budget", [1024, 4096])
def test_a_thinking_budget_renders_the_legacy_shape(budget: int) -> None:
    t = build(thinking_budget=budget)
    assert t.thinking == {"type": "enabled", "budget_tokens": budget}
    assert t.output_config is None
    assert t.max_tokens == budget + DEFAULT_MAX_TOKENS


def test_a_thinking_budget_with_effort_sends_both() -> None:
    # What Opus 4.5, the one budget model that takes effort, documents.
    t = build(thinking_budget=2048, effort="medium")
    assert t.thinking == {"type": "enabled", "budget_tokens": 2048}
    assert t.output_config == {"effort": "medium"}
    assert t.max_tokens == 2048 + DEFAULT_MAX_TOKENS


def test_a_large_thinking_budget_clamps_to_the_nonstreaming_ceiling() -> None:
    assert build(thinking_budget=16384).max_tokens == NONSTREAMING_MAX_TOKENS


def test_a_thinking_budget_at_or_above_max_tokens_raises() -> None:
    with pytest.raises(ValueError, match="must exceed"):
        build(thinking_budget=4096, max_tokens=4096)


@pytest.mark.parametrize("budget", [0, -1, True, 1.5])
def test_an_invalid_thinking_budget_raises(budget: Any) -> None:
    with pytest.raises(ValueError, match="thinking_budget"):
        build(thinking_budget=budget)


def test_the_openai_rail_refuses_a_thinking_budget() -> None:
    with pytest.raises(ValueError, match="anthropic"):
        make_transport("openai", model="m", api_key="k", thinking_budget=2048)


def test_temperature_is_refused_outright() -> None:
    # anthropic 1.6.0 removed temperature from messages.create. Refusing beats
    # silently dropping a sampling parameter the caller explicitly asked for.
    with pytest.raises(ValueError, match="temperature"):
        build(temperature=0.2)


def test_temperature_is_refused_with_effort_too() -> None:
    with pytest.raises(ValueError, match="temperature"):
        build(effort="high", temperature=0.2)


def test_max_tokens_above_the_nonstreaming_ceiling_raises() -> None:
    with pytest.raises(ValueError, match="streaming"):
        build(max_tokens=NONSTREAMING_MAX_TOKENS + 1)


def test_missing_api_key_raises_at_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        AnthropicTransport(model="claude-sonnet-5")


CANNED_BODY: dict[str, Any] = {
    "id": "msg_01",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-5",
    "content": [
        {"type": "text", "text": "reading it now"},
        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "a.py"}},
    ],
    "stop_reason": "tool_use",
    "stop_sequence": None,
    "usage": {
        "input_tokens": 200,
        "output_tokens": 50,
        "cache_read_input_tokens": 800,
        "cache_creation_input_tokens": 12,
    },
}


def recording_client(captured: list[httpx2.Request]) -> httpx2.AsyncClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json=CANNED_BODY)

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


async def outbound(**kwargs: Any) -> dict[str, Any]:
    captured: list[httpx2.Request] = []
    transport = build(http_client=recording_client(captured), **kwargs)
    await transport.turn(
        [Message("user", [{"type": "text", "text": "read a.py"}])],
        [{"name": "read", "description": "read a file", "input_schema": {}}],
    )
    body: dict[str, Any] = json.loads(captured[0].content)
    return body


async def test_model_and_max_tokens_reach_the_wire() -> None:
    body = await outbound(max_tokens=512)
    assert body["model"] == "claude-sonnet-5"
    assert body["max_tokens"] == 512


async def test_temperature_never_reaches_the_wire() -> None:
    # The constructor refuses --temperature outright (task 5), so there is no
    # path by which this vendor's request body can carry one.
    assert "temperature" not in await outbound()
    with pytest.raises(ValueError, match="temperature"):
        await outbound(temperature=0.2)


async def test_unset_sampling_params_are_omitted_entirely() -> None:
    body = await outbound()
    assert "thinking" not in body
    assert "output_config" not in body
    assert "system" not in body


async def test_system_reaches_the_wire() -> None:
    assert (await outbound(system="You are the architect."))["system"] == (
        "You are the architect."
    )


@pytest.mark.parametrize("effort", EFFORTS)
async def test_effort_reaches_the_wire_as_output_config(effort: str) -> None:
    body = await outbound(effort=effort)
    assert body["output_config"] == {"effort": effort}
    assert body["thinking"] == {"type": "adaptive"}
    # The shape current Claude models reject is gone from the request.
    assert "budget_tokens" not in json.dumps(body)
    assert "temperature" not in body
    assert body["max_tokens"] == 21333


async def test_a_thinking_budget_reaches_the_wire() -> None:
    body = await outbound(thinking_budget=2048)
    assert body["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert "output_config" not in body


async def test_tool_schemas_pass_through_anthropic_shaped() -> None:
    assert (await outbound())["tools"] == [
        {
            "name": "read",
            "description": "read a file",
            "input_schema": {},
            "cache_control": {"type": "ephemeral"},
        }
    ]


async def test_messages_serialize_as_role_plus_blocks() -> None:
    assert (await outbound())["messages"] == [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "read a.py",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    ]


async def test_turn_normalizes_the_response() -> None:
    transport = build(http_client=recording_client([]))
    reply = await transport.turn([Message("user", [])], [])
    assert reply.stop_reason == "tool_use"
    assert reply.tool_calls == [
        ToolCall(id="call_1", name="read", args={"path": "a.py"})
    ]
    assert reply.content[0]["text"] == "reading it now"
    assert reply.usage == Usage(input=200, output=50, cache_read=800, cache_write=12)


def test_unsigned_thinking_and_empty_text_are_not_sent_back() -> None:
    # On the practice run all 44 thinking blocks had signature '': a proxy
    # made them, and re-sending them was 38% of every request. Empty text
    # blocks were re-sent too. Signed and redacted thinking go back as is.
    messages = [
        Message("user", [{"type": "text", "text": "task"}]),
        Message(
            "assistant",
            [
                {"type": "thinking", "thinking": "plan", "signature": ""},
                {"type": "thinking", "thinking": "no signature at all"},
                {"type": "thinking", "thinking": "real", "signature": "sig"},
                {"type": "redacted_thinking", "data": "opaque"},
                {"type": "text", "text": ""},
                {"type": "tool_use", "id": "c1", "name": "read", "input": {}},
            ],
        ),
        Message(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "c1",
                    "content": "a",
                    "is_error": False,
                }
            ],
        ),
    ]
    assert messages_from(messages)[1]["content"] == [
        {"type": "thinking", "thinking": "real", "signature": "sig"},
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "tool_use", "id": "c1", "name": "read", "input": {}},
    ]
    assert len(messages[1].content) == 6, "serialization edited the session"


def test_an_assistant_turn_left_empty_is_dropped_and_the_user_turns_join() -> None:
    # A reply of unsigned thinking and empty text leaves nothing to send.
    # Dropping it puts two user turns side by side, and roles must alternate.
    messages = [
        Message("user", [{"type": "text", "text": "task"}]),
        Message(
            "assistant",
            [
                {"type": "thinking", "thinking": "plan", "signature": ""},
                {"type": "text", "text": ""},
            ],
        ),
        Message("user", [{"type": "text", "text": "go on"}]),
    ]
    assert messages_from(messages) == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "task"},
                {"type": "text", "text": "go on"},
            ],
        }
    ]
    assert len(messages[0].content) == 1, "serialization edited the session"


async def test_the_last_tool_and_the_newest_block_are_cache_breakpoints() -> None:
    # The practice run re-sent 1.82M tokens with 0 cache reads. A marker on
    # the newest block caches the history before it; one on the last tool
    # keeps a long tool list, such as one with MCP tools, cached when
    # compaction rewrites old messages.
    captured: list[httpx2.Request] = []
    transport = build(http_client=recording_client(captured))
    tools = [
        {"name": "read", "description": "read a file", "input_schema": {}},
        {"name": "write", "description": "write a file", "input_schema": {}},
    ]
    unmarked = [dict(tool) for tool in tools]
    messages = [
        Message("user", [{"type": "text", "text": "read a.py"}]),
        Message(
            "assistant",
            [{"type": "tool_use", "id": "c1", "name": "read", "input": {}}],
        ),
        Message(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "c1",
                    "content": "print(1)",
                    "is_error": False,
                }
            ],
        ),
    ]
    await transport.turn(messages, tools)
    body = json.loads(captured[0].content)
    ephemeral = {"type": "ephemeral"}
    marked = [
        block
        for message in body["messages"]
        for block in message["content"]
        if "cache_control" in block
    ]
    assert marked == [body["messages"][-1]["content"][-1]]
    assert marked[0]["cache_control"] == ephemeral
    assert [tool.get("cache_control") for tool in body["tools"]] == [None, ephemeral]
    # Markers are for the wire: never saved, never left on the caller's tools.
    assert all("cache_control" not in b for m in messages for b in m.content)
    assert tools == unmarked


@pytest.mark.parametrize(
    "thinking",
    [
        {"type": "thinking", "thinking": "plan", "signature": "sig"},
        {"type": "redacted_thinking", "data": "opaque"},
    ],
)
async def test_a_thinking_block_never_carries_a_cache_marker(
    thinking: dict[str, Any],
) -> None:
    # A resume with no prompt sends the saved reply last, and a reply of
    # thinking with no answer leaves a thinking block there. The API takes no
    # marker on it, so the marker goes on the newest block that can carry one.
    captured: list[httpx2.Request] = []
    transport = build(http_client=recording_client(captured))
    messages = [
        Message("user", [{"type": "text", "text": "task"}]),
        Message("assistant", [thinking, {"type": "text", "text": ""}]),
    ]
    await transport.turn(messages, [])
    body = json.loads(captured[0].content)
    assert body["messages"][-1] == {"role": "assistant", "content": [thinking]}
    marked = [
        block
        for message in body["messages"]
        for block in message["content"]
        if "cache_control" in block
    ]
    assert marked == [body["messages"][0]["content"][-1]]
    assert marked[0]["cache_control"] == {"type": "ephemeral"}


async def test_a_block_with_no_type_still_reaches_the_wire() -> None:
    # A hand-edited session file can hold one. The cache marker walk read
    # block["type"] and raised KeyError: 'type' before any request, where the
    # provider's 400 would have named the missing field.
    captured: list[httpx2.Request] = []
    transport = build(http_client=recording_client(captured))
    messages = [
        Message("user", [{"type": "text", "text": "task"}, {"text": "hand-edited"}])
    ]
    await transport.turn(messages, [])
    assert len(captured) == 1
    sent = json.loads(captured[0].content)["messages"][-1]["content"][-1]
    assert sent["text"] == "hand-edited"
    assert "type" not in sent


# --- Normalization tables, section 4 of the transport spec -------------------
# The OpenAI rows are asserted now, before the OpenAI transport exists. If its
# spec later contradicts these rows, that contradiction is worth catching.

ANTHROPIC_STOP_REASONS = [
    ("end_turn", "end_turn"),
    ("tool_use", "tool_use"),
    ("max_tokens", "max_tokens"),
    ("stop_sequence", "stop_sequence"),
    ("refusal", "refusal"),
    ("schema_enforcement_failed", "schema_violation"),
]

OPENAI_FINISH_REASONS = [
    ("stop", "end_turn"),
    ("tool_calls", "tool_use"),
    ("length", "max_tokens"),
    ("content_filter", "refusal"),
]


@pytest.mark.parametrize("raw,expected", ANTHROPIC_STOP_REASONS)
def test_anthropic_stop_reasons_normalize(raw: str, expected: str) -> None:
    assert stop_reason_from(raw) == expected


@pytest.mark.parametrize("raw,expected", OPENAI_FINISH_REASONS)
def test_openai_finish_reasons_have_a_target_in_the_vocabulary(
    raw: str, expected: str
) -> None:
    assert expected in get_args(StopReason)


def test_every_vendor_stop_reason_is_mapped() -> None:
    # The map must be total against the SDK we ship with. Without this, a
    # new vendor value degrades silently to end_turn, and a truncated run
    # reports itself as done. Verified once by hand that this catches
    # model_context_window_exceeded; the point is that it keeps catching
    # whatever the next SDK release adds.
    from anthropic.types.stop_reason import StopReason as VendorStopReason

    for value in get_args(VendorStopReason):
        assert value in _STOP_REASONS, f"unmapped vendor stop_reason: {value}"


def test_a_genuinely_unknown_stop_reason_degrades_to_end_turn() -> None:
    assert stop_reason_from("something_the_vendor_added_later") == "end_turn"


class _RawUsage:
    input_tokens = 200
    output_tokens = 50
    cache_read_input_tokens = 800
    cache_creation_input_tokens = 12


def test_anthropic_usage_excludes_cache_reads_from_input() -> None:
    assert usage_from(_RawUsage()) == Usage(
        input=200, output=50, cache_read=800, cache_write=12
    )


def test_openai_usage_would_subtract_cached_tokens_to_reach_the_same_numbers() -> None:
    # OpenAI's prompt_tokens INCLUDES cache reads; Anthropic's input_tokens does
    # not. The same logical request must produce the same Usage on both edges.
    prompt_tokens, cached_tokens, completion_tokens = 1000, 800, 50
    openai_side = Usage(
        input=prompt_tokens - cached_tokens,
        output=completion_tokens,
        cache_read=cached_tokens,
        cache_write=0,  # OpenAI has no cache-write concept
    )
    assert openai_side.input == usage_from(_RawUsage()).input
    assert openai_side.cache_read == usage_from(_RawUsage()).cache_read


def test_a_missing_cache_field_warns_instead_of_silently_reporting_zero(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class MovedSchema:
        input_tokens = 200
        output_tokens = 50
        # cache_read_input_tokens / cache_creation_input_tokens are gone

    with caplog.at_level(logging.WARNING):
        usage = usage_from(MovedSchema())
    assert usage == Usage(input=200, output=50, cache_read=0, cache_write=0)
    assert "cache_read_input_tokens" in caplog.text
    assert "cache_creation_input_tokens" in caplog.text


def test_a_null_cache_field_is_a_quiet_zero(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class NullCache:
        input_tokens = 200
        output_tokens = 50
        cache_read_input_tokens = None
        cache_creation_input_tokens = None

    with caplog.at_level(logging.WARNING):
        usage = usage_from(NullCache())
    assert usage == Usage(input=200, output=50, cache_read=0, cache_write=0)
    assert caplog.text == ""


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"), reason="needs a real API key"
)
async def test_live_smoke() -> None:
    transport = AnthropicTransport(
        model=os.environ.get("NARE_MODEL", "claude-sonnet-5"), max_tokens=64
    )
    reply = await transport.turn(
        [Message("user", [{"type": "text", "text": "Reply with the word OK."}])], []
    )
    assert reply.stop_reason in get_args(StopReason)
    assert reply.usage.output > 0


def test_anthropic_kind_builds_an_anthropic_transport() -> None:
    t = make_transport("anthropic", model="claude-sonnet-5", api_key="test-key")
    assert isinstance(t, AnthropicTransport)


def test_parameters_reach_the_transport() -> None:
    t = cast(
        AnthropicTransport,
        make_transport(
            "anthropic", model="m", api_key="k", max_tokens=99, system="persona"
        ),
    )
    assert (t.model, t.max_tokens, t.system) == ("m", 99, "persona")


def test_an_unknown_kind_names_the_supported_kinds() -> None:
    with pytest.raises(ValueError, match="anthropic, bedrock, openai"):
        make_transport("gemini", model="gemini-3.1-flash-lite", api_key="k")


def test_temperature_refusal_surfaces_from_the_factory() -> None:
    with pytest.raises(ValueError, match="temperature"):
        make_transport("anthropic", model="m", api_key="k", temperature=0.2)


# claude-opus-4-0 caps non-streaming output at 8192 in the SDK's own table.
# Checking only the global ceiling let it construct and then fail on every
# single turn, with an error blaming streaming rather than the model.
OPUS = "claude-opus-4-0"


def test_a_models_own_nonstreaming_cap_is_enforced_at_construction() -> None:
    with pytest.raises(ValueError, match="non-streaming cap"):
        build(model=OPUS, max_tokens=12288)


def test_effort_resolves_under_the_models_cap_rather_than_the_global_one() -> None:
    assert build(model=OPUS, effort="medium").max_tokens == 8192
    # An uncapped model still gets the global headroom.
    assert build(effort="medium").max_tokens > 8192


def test_a_thinking_budget_the_model_cannot_afford_fails_loudly() -> None:
    # 16384 of thinking leaves no room under this model's 8192 cap.
    with pytest.raises(ValueError, match="must exceed"):
        build(model=OPUS, thinking_budget=16384)
