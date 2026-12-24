"""Effort and verification routing use one execution and its original limits."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import pytest

from fake_provider import FakeProvider, StreamingProvider, text_reply
from nare import Policy, dumps, loads, new_session, run
from nare.accounting import Prices
from nare.cli import main, result_record
from nare.session import reopen
from nare.transport.anthropic import AnthropicTransport
from nare.transport.openai import OpenAITransport
from test_effort import recorder
from test_streaming import anthropic_chunks


def reject(value: Any) -> list[str]:
    return [] if value == "correct" else ["try again"]


def responder(seen: list[dict[str, Any]], *replies: str) -> httpx2.MockTransport:
    pending = iter(replies)

    def answer(req: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(req.content))
        return httpx2.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": next(pending)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    return httpx2.MockTransport(answer)


@pytest.mark.parametrize(
    ("prompt", "initial"),
    [
        ("Return the capital of Spain.", "low"),
        ("Edit the service name in config.txt.", "medium"),
        ("Diagnose the race condition and refactor the worker.", "high"),
        ("Compare a.json, b.json and c.json.", "high"),
    ],
)
async def test_effort_is_selected_on_the_wire_and_does_not_leak(
    prompt: str, initial: str
) -> None:
    seen: list[dict[str, Any]] = []
    client = httpx2.AsyncClient(transport=responder(seen, "correct", "ok"))
    t = OpenAITransport(model="m", api_key="test", http_client=client, max_tokens=80)
    s = new_session(prompt)
    events = [
        e
        async for e in run(
            s,
            transport=t,
            adaptive_effort=True,
            prices=Prices(1, 1),
            context_window=16000,
        )
    ]
    assert s.status == "done" and s.effort == initial
    assert seen[0]["reasoning_effort"] == initial and seen[0]["max_tokens"] == 80
    assert any(e.detail.get("routing", {}).get("effort") == initial for e in events)
    assert result_record(s)["routing"][0]["route"] == "primary"
    assert "routing" not in json.loads(dumps(s))
    s = loads(dumps(s))
    reopen(s, "Another question")
    _ = [
        e async for e in run(s, transport=t, prices=Prices(1, 1), context_window=16000)
    ]
    assert "reasoning_effort" not in seen[1] and "routing" not in result_record(s)
    await client.aclose()


async def test_adaptive_streams_anthropic_with_the_callers_output_limit() -> None:
    seen: list[dict[str, Any]] = []
    t = AnthropicTransport(
        model="m",
        api_key="test",
        http_client=recorder(seen, anthropic_chunks()),
        streaming=True,
        max_tokens=512,
    )
    s = new_session("Refactor this module")
    _ = [
        e
        async for e in run(
            s,
            transport=t,
            adaptive_effort=True,
            prices=Prices(1, 1),
            context_window=16000,
        )
    ]
    assert s.status == "done"
    assert seen[0]["thinking"] == {"type": "adaptive"}
    assert seen[0]["output_config"]["effort"] == "high"
    assert seen[0]["max_tokens"] == 512
    assert t.effort is None and t.output_config is None


async def test_verification_increases_effort_and_switches_only_on_second_repair() -> (
    None
):
    seen: list[dict[str, Any]] = []
    client = httpx2.AsyncClient(transport=responder(seen, "wrong", "wrong", "correct"))
    first = OpenAITransport(model="small", api_key="test", http_client=client)
    second = OpenAITransport(model="large", api_key="test", http_client=client)
    s = new_session("Give the code")
    _ = [
        e
        async for e in run(
            s,
            transport=first,
            adaptive_effort=True,
            escalation=second,
            verify=reject,
            max_corrections=2,
            context_window=16000,
            prices=Prices(1, 2),
            escalation_prices=Prices(10, 20),
        )
    ]
    assert s.status == "done" and s.verification["status"] == "passed"
    assert [(q["model"], q["reasoning_effort"]) for q in seen] == [
        ("small", "low"),
        ("small", "medium"),
        ("large", "high"),
    ]
    assert s.usage.cost == pytest.approx(0.00024)
    assert s.schema_corrections == 2 and s.turns == 3
    assert "try again" in str(seen[2]["messages"])
    assert result_record(s)["routing"][-1]["route"] == "escalated"
    await client.aclose()


@pytest.mark.parametrize("provider", [FakeProvider, StreamingProvider])
async def test_only_trusted_failures_switch_and_no_more_corrections_are_granted(
    provider: type[FakeProvider],
) -> None:
    first = provider([text_reply("{"), text_reply("1"), text_reply("2")])
    second = provider([text_reply("3")])
    s = new_session("Give an integer")
    _ = [
        e
        async for e in run(
            s,
            transport=first,
            escalation=second,
            max_corrections=3,
            schema={"type": "integer"},
            check=lambda value: ["invalid"],
        )
    ]
    assert s.stop_reason == "schema_violation"
    assert (len(first.calls), len(second.calls), s.schema_corrections) == (3, 1, 3)


async def test_escalation_never_buys_extra_turns_or_tokens() -> None:
    s = new_session("repair")
    first = FakeProvider([text_reply("one"), text_reply("two")])
    second = FakeProvider([text_reply("correct")])
    _ = [
        e
        async for e in run(
            s,
            transport=first,
            escalation=second,
            verify=reject,
            max_corrections=2,
            budget_tokens=30,
        )
    ]
    assert s.stop_reason == "budget" and s.usage.total_tokens == 30
    assert not second.calls


async def test_escalation_drops_incompatible_thinking_and_preserves_the_verifier() -> (
    None
):
    answer = text_reply("bad")
    signed = replace(
        answer,
        content=[
            {"type": "thinking", "thinking": "private", "signature": "a"},
            *answer.content,
        ],
    )
    first = StreamingProvider([signed, text_reply("bad")])
    second = FakeProvider([text_reply("bad"), text_reply("correct")])
    s = new_session("repair")
    _ = [
        e
        async for e in run(
            s,
            transport=first,
            escalation=second,
            verify=reject,
            max_corrections=3,
            prices=Prices(1, 2),
            policy=Policy(tools=frozenset()),
        )
    ]
    assert s.status == "done" and s.verification["status"] == "passed"
    assert len(second.calls) == 2 and s.usage.cost is None
    assert "private" not in str(second.calls[0])
    assert len([e for e in s.routing if e["route"] == "escalated"]) == 1


@pytest.mark.parametrize(
    ("argv", "reason"),
    [
        (["--adaptive-effort", "--effort", "medium"], "--effort"),
        (["--adaptive-effort", "--thinking-budget", "512"], "--thinking-budget"),
        (["--escalate-model", "big"], "verification"),
        (
            [
                "--escalate-model",
                "big",
                "--verify-command",
                '["false"]',
                "--max-corrections",
                "1",
            ],
            "--max-corrections",
        ),
        (
            [
                "--escalate-model",
                "small",
                "--verify-command",
                '["false"]',
                "--max-corrections",
                "2",
            ],
            "different",
        ),
    ],
)
def test_invalid_routes_are_refused_before_provider_setup(
    argv: list[str], reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        main(
            ["run", "--yes", "--provider", "openai", "--model", "small", *argv, "task"]
        )
        == 2
    )
    assert reason in capsys.readouterr().err


def test_cli_escalation_rechecks_work_on_the_same_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    seen: list[dict[str, Any]] = []
    from nare.capacity import Grant, RouteLimiter

    routes = []
    acquire = RouteLimiter.acquire

    async def track(limiter: RouteLimiter) -> Grant:
        routes.append(limiter.route.split("|")[-1])
        return await acquire(limiter)

    monkeypatch.setattr(RouteLimiter, "acquire", track)
    original = httpx2.AsyncClient
    stream = responder(seen, "bad", "bad", "correct")

    def client(*a: Any, **kw: Any) -> httpx2.AsyncClient:
        return original(*a, **kw, transport=stream)

    monkeypatch.setattr(httpx2, "AsyncClient", client)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.delenv("NARE_STREAM", raising=False)
    root = tmp_path / "work"
    root.mkdir()
    checker = tmp_path / "check.py"
    checker.write_text(
        "import sys,json\nsys.exit(json.load(sys.stdin)['answer']!='correct')\n"
    )
    rc = main(
        [
            "run",
            "--yes",
            "--jsonl",
            "--root",
            str(root),
            "--tools",
            "none",
            "--provider",
            "openai",
            "--model",
            "small",
            "--capacity-queue",
            "--capacity-adaptive",
            "--escalate-model",
            "large",
            "--adaptive-effort",
            "--max-corrections",
            "2",
            "--context-window",
            "16000",
            "--verify-command",
            json.dumps([sys.executable, "-I", str(checker)]),
            "task",
        ]
    )
    assert rc == 0
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert [p["model"] for p in seen] == ["small", "small", "large"]
    assert routes == ["small", "small", "large"]
    assert last["verification"]["status"] == "passed" and last["turns"] == 3
    assert last["routing"][-1]["verification_failures"] == 2


async def test_inactive_fallback_is_never_probed_and_does_not_change_a_pass() -> None:
    class Offline(FakeProvider):
        async def context_window(self) -> int:
            raise AssertionError("unexpected discovery")

    s = new_session("go")
    first = FakeProvider([text_reply("bad"), text_reply("correct")])
    fb = Offline([])
    _ = [
        e
        async for e in run(
            s, transport=first, escalation=fb, verify=reject, max_corrections=2
        )
    ]
    assert s.status == "done"
    assert not fb.calls and s.turns == 2


async def test_only_the_new_model_supplies_its_window_and_prices() -> None:
    class Secondary(FakeProvider):
        async def prices(self) -> Prices:
            return Prices(10, 20)

        async def context_window(self) -> int:
            return 54321

    s = new_session("go")
    first = FakeProvider([text_reply("bad"), text_reply("bad")])
    fb = Secondary([text_reply("correct")])
    events = [
        e
        async for e in run(
            s,
            transport=first,
            escalation=fb,
            verify=reject,
            max_corrections=2,
            prices=Prices(1, 2),
        )
    ]
    assert s.status == "done" and s.usage.cost == pytest.approx(0.00024)
    assert [
        e.detail["context_window"]["tokens"]
        for e in events
        if "context_window" in e.detail
    ] == [32000, 54321]


async def test_summaries_do_not_dispatch_an_escalation() -> None:
    s = new_session("go")
    first = FakeProvider([text_reply("bad"), text_reply("bad"), text_reply("summary")])
    fb = FakeProvider([])
    _ = [
        e
        async for e in run(
            s,
            transport=first,
            escalation=fb,
            verify=reject,
            max_corrections=2,
            max_turns=2,
        )
    ]
    assert s.stop_reason == "max_turns" and not fb.calls and len(first.calls) == 3


async def test_signed_reply_from_escalation_is_safe_to_resume_on_primary() -> None:
    reply = text_reply("correct")
    signed = replace(
        reply,
        content=[
            {"type": "thinking", "thinking": "secondary-only", "signature": "b"},
            *reply.content,
        ],
    )
    first = FakeProvider([text_reply("bad"), text_reply("bad"), text_reply("ok")])
    s = new_session("go")
    _ = [
        e
        async for e in run(
            s,
            transport=first,
            escalation=FakeProvider([signed]),
            verify=reject,
            max_corrections=2,
        )
    ]
    assert s.status == "done"
    s = loads(dumps(s))
    reopen(s, "continue")
    _ = [e async for e in run(s, transport=first)]
    assert "correct" in str(first.calls[-1])
    assert "secondary-only" not in str(first.calls[-1])


@pytest.mark.parametrize(("supported", "sent"), [(["low", "high"], "low"), ([], None)])
async def test_adaptive_vanik_uses_advertised_levels(
    supported: list[str], sent: str | None
) -> None:
    from test_vanik_transport import Server, answer_stream, vanik

    server = Server(
        httpx2.Response(200, json={"supported_reasoning_efforts": supported}),
        answer_stream(),
    )
    t = vanik(server)
    s = new_session("Edit one file")
    _ = [e async for e in run(s, transport=t, adaptive_effort=True)]
    assert s.status == "done"
    get, post = server.seen
    assert (
        get.method == "GET" and json.loads(post.content).get("reasoning_effort") == sent
    )
    assert len(s.routing) == 1 and s.routing[0]["effort"] == sent
    assert t.effort is None


@pytest.mark.parametrize(
    ("task_text", "tier"),
    [
        ("Return the id in item.txt, e.g. name.", 0),
        ("Read ./src/a.ts and /tmp/b.ts.", 1),
        ("Can we safely process two messages in parallel?", 2),
        ("Summarize tasks with unbounded parallelism.", 2),
    ],
)
def test_local_file_counts_and_concurrency_terms(task_text: str, tier: int) -> None:
    from nare.routing import complexity

    assert complexity(task_text, 0) == tier
