"""Context checks at the HTTP boundary, with no vendor account."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest

from nare.caller_tools import Tool
from nare.events import Event
from nare.loop import run
from nare.session import Session, dumps, loads, new_session, reopen
from nare.tools import Policy
from nare.transport.anthropic import AnthropicTransport
from nare.transport.openai import OpenAITransport
from test_compact import read_turns
from test_structured_anthropic import PERSON

NONE = Policy(tools=frozenset())
READ = Policy(tools=frozenset({"read"}))


class Endpoint:
    """Record model requests and serve a separate input limit."""

    def __init__(self, *responses: httpx2.Response, limit: int | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.responses = list(responses)
        self.limit = limit
        self.client = httpx2.AsyncClient(transport=httpx2.MockTransport(self.answer))

    def answer(self, req: httpx2.Request) -> httpx2.Response:
        if req.method == "GET":
            entry = {"model_name": "m", "model_info": {"max_input_tokens": self.limit}}
            return httpx2.Response(200, json={"data": [entry]})
        self.sent.append(json.loads(req.content))
        if self.responses:
            return self.responses.pop(0)
        return httpx2.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": {
                    "prompt_tokens": 400,
                    "prompt_tokens_details": {"cached_tokens": 300},
                    "completion_tokens": 1,
                },
            },
        )

    def chat(self, **options: Any) -> OpenAITransport:
        return OpenAITransport(
            model="m", api_key="test", http_client=self.client, **options
        )


async def drive(
    s: Session,
    transport: Any,
    window: int | None,
    policy: Policy = NONE,
    **options: Any,
) -> list[Event]:
    return [
        event
        async for event in run(
            s, transport=transport, policy=policy, context_window=window, **options
        )
    ]


@pytest.mark.parametrize("factory", [OpenAITransport, AnthropicTransport])
async def test_large_system_stops_before_first_post(factory: Any) -> None:
    endpoint = Endpoint()
    transport = factory(
        model="m",
        api_key="test",
        system="x" * 28000,
        max_tokens=50,
        http_client=endpoint.client,
    )
    session = new_session("hello")
    events = await drive(session, transport, 6000)
    assert not endpoint.sent
    assert session.stop_reason == "context" and session.turns == 0
    detail = events[-1].detail["context"]
    assert detail["input_estimate"] >= 7000 and detail["prefix_chars"] >= 28000
    assert "xxxx" not in str(detail)


async def test_only_offered_schemas_take_space() -> None:
    endpoint = Endpoint()
    external = Tool(
        "lookup",
        "x" * 8000,
        {"type": "object", "properties": {}},
        lambda args: "result",
    )
    s = new_session("hi")
    await drive(
        s,
        endpoint.chat(),
        1000,
        Policy(tools=frozenset({"lookup"}), pending=frozenset({"lookup"})),
        tools=[external],
    )
    assert not endpoint.sent and s.stop_reason == "context"
    allowed = new_session("hi")
    await drive(allowed, endpoint.chat(), 1000, tools=[external])
    assert allowed.status == "done" and "tools" not in endpoint.sent[0]


@pytest.mark.parametrize("mode", ["json_schema", "tool_call"])
async def test_constrained_request_includes_wire_answer_schema(mode: str) -> None:
    endpoint = Endpoint()
    s = new_session("hi")
    schema = {**PERSON, "description": "d" * 2400}
    await drive(s, endpoint.chat(), 1000, schema=schema, structured_output=mode)
    assert not endpoint.sent and s.stop_reason == "context"


async def test_reserve_only_the_transmitted_cap_on_a_shared_window() -> None:
    endpoint = Endpoint()
    s = new_session("x" * 1200)
    events = await drive(s, endpoint.chat(max_tokens=800), 1000)
    assert not endpoint.sent and s.stop_reason == "context"
    assert events[-1].detail["context"]["output_reserve"] == 800
    # The gateway has already separated input and output. A larger caller
    # window still needs to fit both, with only its overlap reserved.
    gateway = Endpoint(limit=1000)
    transport = gateway.chat(max_tokens=800, base_url="https://input-only.test/v1")
    for window, expected in [(None, "done"), (1800, "done"), (1050, "error")]:
        task = new_session("x" * 1200)
        await drive(task, transport, window)
        assert task.status == expected, task.error
    assert len(gateway.sent) == 2


async def test_resume_calibrates_once_and_invalidates_changed_prefix() -> None:
    endpoint = Endpoint()
    s = new_session("hi")
    # The provider reports 400 tokens including 300 cached, despite the
    # 700-token fresh estimate. A stable prefix is not billed twice.
    transport = endpoint.chat(system="p" * 2800)
    await drive(s, transport, 1000)
    assert s.last_input_tokens == 400
    s = loads(dumps(s))
    reopen(s, "go")
    events = await drive(s, transport, 650)
    assert s.status == "done", s.error
    cost = next(e for e in events if e.type == "cost")
    ctx = cost.detail["context"]
    assert 400 < ctx["input_estimate"] < 500 and ctx["calibrated"]
    assert "pppp" not in dumps(s)
    reopen(s, "go")
    await drive(s, endpoint.chat(system="q" * 2800), 650)
    assert s.stop_reason == "context" and len(endpoint.sent) == 2


async def test_prefix_triggers_elision_and_prevents_oversize_summary() -> None:
    endpoint = Endpoint()
    s = new_session("go")
    s.messages.extend(read_turns(1, 6))
    # First four turns plus summary instruction, prefix and the sent cap
    # exceed 10k. Two recent turns still fit with the same prefix and cap.
    events = await drive(
        s,
        endpoint.chat(system="p" * 16000, max_tokens=2000),
        10000,
        READ,
        compaction="summary",
    )
    assert s.status == "done", s.error
    assert len(endpoint.sent) == 1 and "tool_choice" not in endpoint.sent[0]
    assert any("compaction" in e.detail for e in events)
    assert "[elided by nare:" in str(endpoint.sent[0]["messages"])


async def test_impossible_output_reserve_leaves_history_for_a_resume() -> None:
    endpoint = Endpoint()
    s = new_session("go")
    s.messages.extend(read_turns(1, 5))
    await drive(s, endpoint.chat(max_tokens=64000), 32000, READ, compaction="summary")
    assert not endpoint.sent and s.stop_reason == "context"
    assert "[elided" not in dumps(s)


async def test_density_is_bounded_when_a_short_request_has_hidden_overhead() -> None:
    endpoint = Endpoint()
    s = new_session("ok")
    await drive(s, endpoint.chat(), 2000)
    # 400 reported tokens for a two-character question. A short follow-up
    # should not cost ten tokens per character.
    reopen(s, "word " * 100)
    await drive(s, endpoint.chat(), 2000)
    assert s.status == "done", s.error


def test_standalone_estimate_counts_saved_system_before_first_reply() -> None:
    from nare.compact import estimate

    s = new_session("Read the file.")
    size = estimate(s)
    s.system = "Large project instructions. " * 1000
    assert estimate(s) == size + 7000


async def test_fixed_prefix_alone_overflows_without_eliding_data() -> None:
    s = new_session("go")
    s.messages.extend(read_turns(1, 5))
    endpoint = Endpoint()
    await drive(s, endpoint.chat(system="p" * 28000), 6000, READ)
    assert s.stop_reason == "context" and not endpoint.sent
    assert "[elided" not in dumps(s)


async def test_a_custom_transport_can_reserve_explicit_output() -> None:
    from fake_provider import FakeProvider, text_reply

    class Custom(FakeProvider):
        max_tokens = 800

    s = new_session("go" * 1000)
    custom = Custom([text_reply("too large")])
    await drive(s, custom, 1000)
    assert s.stop_reason == "context" and not custom.calls


async def test_contract_identifies_sizing_on_success_and_local_stop() -> None:
    from nare.contract import describe

    endpoint = Endpoint()
    accepted = await drive(new_session("go"), endpoint.chat(max_tokens=200), 1000)
    refused = await drive(new_session("x" * 4000), endpoint.chat(max_tokens=200), 1000)
    entry = describe()["context_sizing"]
    for events in (accepted, refused):
        [detail] = [
            e.detail[entry["event_detail"]] for e in events if e.type in entry["events"]
        ]
        assert set(detail) == set(entry["fields"])
        assert detail["output_reserve"] == 200


async def test_messages_reserves_even_an_implicit_transmitted_cap() -> None:
    endpoint = Endpoint()
    client = AnthropicTransport(model="m", api_key="test", http_client=endpoint.client)
    s = new_session("go")
    events = await drive(s, client, 8192)
    assert not endpoint.sent and s.stop_reason == "context"
    assert events[-1].detail["context"]["output_reserve"] == client.max_tokens == 8192
