"""Input rejection recovery at the HTTP boundary, with no vendor account."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from nare.compact import PREFIX, context_chars
from nare.events import Event
from nare.loop import RetryPolicy, run
from nare.session import Session, dumps, new_session
from nare.tools import Policy
from nare.transport.anthropic import AnthropicTransport
from nare.transport.openai import OpenAITransport
from test_compact import read_turns, transcript
from test_external_compaction import feed, page
from test_structured_anthropic import PERSON

NONE = Policy(tools=frozenset())
READ = Policy(tools=frozenset({"read"}))


class Endpoint:
    """Record HTTP requests and return scripted provider replies."""

    def __init__(self, *responses: httpx2.Response) -> None:
        self.sent: list[dict[str, Any]] = []
        self.responses = list(responses)
        self.client = httpx2.AsyncClient(transport=httpx2.MockTransport(self.answer))

    def answer(self, req: httpx2.Request) -> httpx2.Response:
        if req.method == "GET":
            return httpx2.Response(404)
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


def overflow() -> httpx2.Response:
    return httpx2.Response(
        400,
        json={
            "error": {
                "code": "context_length_exceeded",
                "type": "invalid_request_error",
                "message": "too many tokens",
            }
        },
    )


@pytest.mark.parametrize("streaming", [False, True])
async def test_confirmed_overflow_compacts_once_below_trigger(streaming: bool) -> None:
    from test_streaming import Bytes, openai_chunks

    final = [httpx2.Response(200, stream=Bytes(openai_chunks()))] if streaming else []
    endpoint = Endpoint(overflow(), *final)
    s = new_session("go")
    s.messages.extend(read_turns(1, 4))
    events = await drive(s, endpoint.chat(streaming=streaming), 32000, READ)
    assert s.status == "done" and s.turns == 1 and s.retries == 0
    first, second = endpoint.sent
    assert first["tools"] == second["tools"]
    assert first["messages"][-4:] == second["messages"][-4:]
    assert len(str(second)) < len(str(first))
    assert sum(1 for e in events if e.detail.get("context_recovery")) == 1
    assert len([e for e in events if e.type == "cost"]) == 1
    assert s.last_input_tokens > 0
    assert s.last_input_chars == context_chars(s.messages[: s.last_input_messages])


async def test_second_overflow_preserves_provider_failure() -> None:
    endpoint = Endpoint(overflow(), overflow())
    s = new_session("go")
    s.messages.extend(read_turns(1, 6))
    before = dumps(s)
    await drive(s, endpoint.chat(), 32000, READ)
    assert json.loads(dumps(s))["messages"] == json.loads(before)["messages"]
    assert s.status == "error" and s.failure and s.failure["status"] == 400
    assert len(endpoint.sent) == 2 and s.turns == 0


@pytest.mark.parametrize(
    "wrong",
    [
        httpx2.Response(
            400,
            json={
                "error": {
                    "code": "invalid_schema",
                    "message": "examples mention context_length_exceeded",
                }
            },
        ),
        httpx2.Response(413, text="request too large"),
        httpx2.Response(403, json={"error": {"code": "context_length_exceeded"}}),
        httpx2.Response(400, text="prompt is too long: context_length_exceeded"),
        httpx2.Response(422, json={"error": "prompt_too_long"}),
        httpx2.Response(400, json={"error": {"code": ["context_length_exceeded"]}}),
    ],
)
async def test_no_recovery_on_unrelated_error(wrong: httpx2.Response) -> None:
    endpoint = Endpoint(wrong)
    s = new_session("go")
    s.messages.extend(read_turns(1, 6))
    await drive(s, endpoint.chat(), 32000, READ)
    assert s.status == "error" and len(endpoint.sent) == 1
    assert "[elided" not in dumps(s)


async def test_overflow_without_eligible_history_is_not_resent() -> None:
    endpoint = Endpoint(overflow())
    s = new_session("go")
    s.messages.extend(read_turns(1, 2))
    await drive(s, endpoint.chat(), 32000, READ)
    assert s.status == "error" and len(endpoint.sent) == 1
    assert "[elided" not in dumps(s)


async def test_partial_stream_is_never_recovered() -> None:
    from test_streaming import Bytes, sse

    frames = [
        sse({"choices": [{"delta": {"content": "started"}}]}),
        sse({"error": {"code": "context_length_exceeded"}}),
    ]
    endpoint = Endpoint(httpx2.Response(200, stream=Bytes(frames)))
    s = new_session("go")
    s.messages.extend(read_turns(1, 6))
    events = await drive(s, endpoint.chat(streaming=True), 32000, READ)
    assert any("started" in e.text for e in events)
    assert s.status == "error" and len(endpoint.sent) == 1
    assert "[elided" not in dumps(s)


async def test_anthropic_rejection_of_prompt_recovers_with_smaller_request() -> None:
    from test_structured_anthropic import ANSWER

    refusal = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "prompt is too long: 32200 tokens > 32000 maximum",
        },
    }
    endpoint = Endpoint(
        httpx2.Response(400, json=refusal), httpx2.Response(200, json=ANSWER)
    )
    rail = AnthropicTransport(model="m", api_key="test", http_client=endpoint.client)
    s = new_session("go")
    s.messages.extend(read_turns(1, 4))
    await drive(s, rail, 32000, READ)
    assert s.status == "done" and len(endpoint.sent) == 2
    assert "[elided by nare:" in str(endpoint.sent[-1]["messages"])


async def test_zero_retries_disables_recovery() -> None:
    endpoint = Endpoint(overflow())
    s = new_session("go")
    s.messages.extend(read_turns(1, 5))
    await drive(s, endpoint.chat(), 32000, READ, retry=RetryPolicy(retries=0))
    assert s.status == "error" and len(endpoint.sent) == 1
    assert "[elided" not in dumps(s)


@pytest.mark.parametrize("code", ["context_window_exceeded", "prompt_too_long"])
async def test_recovery_keeps_the_answer_schema_and_withholds_tools(code: str) -> None:
    refusal = httpx2.Response(422, json={"error": {"type": code}})
    answer = {"content": '{"name": "ada"}'}
    endpoint = Endpoint(
        refusal,
        httpx2.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": answer}],
                "usage": {"prompt_tokens": 123, "completion_tokens": 5},
            },
        ),
    )
    s = new_session("go")
    s.messages.extend(read_turns(1, 3))
    await drive(
        s, endpoint.chat(), 32000, schema=PERSON, structured_output="json_schema"
    )
    assert s.status == "done" and s.output == {"name": "ada"}
    first, second = endpoint.sent
    assert first["response_format"] == second["response_format"]
    assert "tools" not in second
    assert s.usage.input == 123


async def test_no_recovery_after_a_dropped_stream_emitted_text() -> None:
    from test_streaming import Bytes, openai_chunks

    async def skip_wait(seconds: float) -> None:
        pass

    partial = httpx2.Response(200, stream=Bytes(openai_chunks()[:1]))
    endpoint = Endpoint(partial, overflow())
    s = new_session("go")
    s.messages.extend(read_turns(1, 5))
    events = await drive(
        s,
        endpoint.chat(streaming=True),
        32000,
        READ,
        retry=RetryPolicy(sleep=skip_wait),
    )
    assert any("hello" in e.text for e in events)
    assert s.status == "error" and s.retries == 1
    assert s.failure and s.failure["status"] == 400 and s.failure["attempts"] == 2
    assert len(endpoint.sent) == 2 and endpoint.sent[0] == endpoint.sent[1]


async def test_rejection_in_summary_mode_keeps_redacted_single_use_results() -> None:
    endpoint = Endpoint(overflow())
    s = feed()
    s.messages[2].content[0]["content"] = page(1)
    events = await drive(s, endpoint.chat(), 32000, compaction="summary")
    assert s.status == "done" and len(endpoint.sent) == 2
    assert not any("compaction_summary" in e.detail for e in events)
    receipt = s.messages[2].content[0]["content"]
    assert receipt.startswith(PREFIX) and "alert queue full" in receipt
    assert "secretfixture" not in receipt and "Rerun" not in receipt
    assert endpoint.sent[1]["messages"][-5]["content"] == receipt


async def test_recovery_protects_questions_errors_and_drops_stale_thinking() -> None:
    endpoint = Endpoint(overflow())
    s = new_session("go")
    s.messages = transcript()
    await drive(s, endpoint.chat(), 32000, READ)
    assert s.status == "done" and len(endpoint.sent) == 2
    assert s.messages[2].content[0]["content"].startswith(PREFIX)
    assert s.messages[1] == transcript()[1]
    for i in (6, 8, 10, 12):
        assert s.messages[i] == transcript()[i]
    assert all(b["type"] != "thinking" for m in s.messages[2:] for b in m.content)


def command(n: int) -> httpx2.Response:
    args = {"command": f"python3 log.py {n}"}
    function = {"name": "bash", "arguments": json.dumps(args)}
    call = {"id": "same", "type": "function", "function": function}
    choice = {"finish_reason": "tool_calls", "message": {"tool_calls": [call]}}
    return httpx2.Response(
        200,
        json={
            "choices": [choice],
            "usage": {"prompt_tokens": 3000, "completion_tokens": 10},
        },
    )


async def test_separate_turns_can_recover_without_replaying_commands(
    tmp_path: Path,
) -> None:
    (tmp_path / "log.py").write_text(
        'import sys\nn = sys.argv[1]\nwith open("audit", "a") as f: print(n, file=f)\n'
        'print("first-" + n, "x" * 4000, "last-" + n)\n'
    )
    endpoint = Endpoint(
        command(1), command(2), command(3), overflow(), command(4), overflow()
    )
    s = new_session("Run python3 log.py N for each N from 1 through 4, one at a time.")
    events = await drive(
        s, endpoint.chat(), 32000, Policy(root=tmp_path), require_commands=True
    )
    assert s.status == "done" and s.tool_calls == 4
    assert (tmp_path / "audit").read_text().splitlines() == ["1", "2", "3", "4"]
    assert len(endpoint.sent) == 7 and s.turns == 5
    assert sum(bool(e.detail.get("context_recovery")) for e in events) == 2
    results = [
        m["content"] for m in endpoint.sent[-1]["messages"] if m["role"] == "tool"
    ]
    for n, text in enumerate(results, 1):
        assert text.startswith(PREFIX) == (n <= 2)
        assert f"first-{n}" in text and f"last-{n}" in text
    assert len(results) == 4
