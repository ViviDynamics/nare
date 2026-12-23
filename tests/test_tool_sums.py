"""Arithmetic supplied to the model from actual external results."""

from __future__ import annotations

import json
import sys
from decimal import localcontext
from pathlib import Path
from typing import Any

import pytest

from fake_provider import (
    FakeProvider,
    StreamingProvider,
    calls_reply,
    text_reply,
    tool_reply,
)
from nare import Tool, new_session, run
from nare.caller_tools import ToolError
from nare.cli import main
from nare.loop import loop_notice
from nare.mcp import parse_servers
from nare.session import Session, dumps, loads, reopen
from nare.totals import ToolSums
from nare.transport import Reply


def prices(name: str, values: list[str]) -> Tool:
    def lookup(args: dict[str, Any]) -> str:
        if args["index"] < 0:
            raise ToolError("500")
        return values[int(args["index"])]

    return Tool(
        name,
        "Look up the price by index",
        {
            "type": "object",
            "properties": {"index": {"type": "integer"}},
            "required": ["index"],
        },
        lookup,
    )


async def collect(task: Session | str, replies: list[Reply], *tools: Tool) -> Session:
    session = new_session(task) if isinstance(task, str) else task
    provider = StreamingProvider([*replies, text_reply("Finished")])
    [_ async for _ in run(session, transport=provider, tools=tools)]
    assert session.status == "done"
    return session


def note(session: Session) -> str:
    return "\n".join(
        b["text"] for b in session.messages[-2].content if b["type"] == "text"
    )


async def test_signed_decimal_sums_across_batches_are_exact_per_tool() -> None:
    session = await collect(
        "Sum the returned prices and fees separately.",
        [
            tool_reply("prices", {"index": 0}),
            calls_reply(
                ("prices", {"index": 1}),
                ("fees", {"index": 0}),
                ("prices", {"index": 2}),
                ("fees", {"index": 1}),
            ),
        ],
        prices("prices", ["9007199254740993.01", "-0.02", "0.14"]),
        prices("fees", ["0.10", "0.20"]),
    )
    summary = note(session)
    assert "prices" in summary and "9007199254740993.13" in summary
    assert "fees" in summary and "0.3" in summary
    assert session.tool_calls == 5
    assert session.messages[-2].content[0]["content"] == "-0.02"


async def test_single_result_objects_are_supported_without_a_text_copy() -> None:
    session = await collect(
        "Add up the prices.",
        [calls_reply(("prices", {"index": 0}), ("prices", {"index": 1}))],
        prices("prices", ['{"result": "5.75"}', '{"result": -0.25}']),
    )
    assert "sum = 5.5" in note(session)


@pytest.mark.parametrize("deferred", [False, True])
async def test_real_mcp_results_are_counted_once_under_the_resolved_name(
    tmp_path: Path, deferred: bool
) -> None:
    server = parse_servers(
        {
            "shop": {
                "command": sys.executable,
                "args": [
                    str(Path(__file__).with_name("mcp_server.py")),
                    str(tmp_path / "pid"),
                ],
            }
        }
    )
    name = "shop__echo"
    calls: list[tuple[str, dict[str, Any]]] = []
    for result in ['9\n{"result": "9"}', '-4\n{"result": -4}', "2"]:
        args = {"text": result}
        if deferred:
            calls.append(("mcp_call", {"name": name, "arguments": args}))
        else:
            calls.append((name, args))
    replies = [tool_reply("mcp_load", {"names": [name]})] if deferred else []
    fake = FakeProvider([*replies, calls_reply(*calls), text_reply("Finished")])
    session = new_session("Look up all the prices and report the total.")
    [
        _
        async for _ in run(
            session, transport=fake, mcp_servers=server, mcp_defer=deferred
        )
    ]
    assert session.status == "done"
    blocks = fake.calls[-1][0][-1].content
    assert [b["content"] for b in blocks if b["type"] == "tool_result"] == [
        '9\n{"result": "9"}',
        '-4\n{"result": -4}',
        "2",
    ]
    assert "shop__echo" in note(session)
    assert "3 successful" in note(session) and "sum = 7" in note(session)


@pytest.mark.parametrize(
    "ambiguous",
    [
        "9\n42",
        '9\n{"result":"10"}',
        '{"result": 9, "other": 3}',
        '{"result": 9, "result": 9}',
        '{"result": +9}',
        '{"result": 09}',
        '{"result": false}',
        '{"result": [7, 9]}',
        '5\n{"result": 50}',
        '9\n{"result": "9"}\n9',
        "0." + "5" * 65,
        "7" * 65,
        "NaN",
        "3 dollars",
        "9" * 5000,
        "1e999999",
    ],
)
async def test_no_partial_total_for_mixed_or_ambiguous_results(ambiguous: str) -> None:
    session = await collect(
        "Add up the prices.",
        [calls_reply(*(("prices", {"index": n}) for n in range(3)))],
        prices("prices", ["1", ambiguous, "3"]),
    )
    assert not note(session)


async def test_failed_calls_do_not_contribute_and_resume_starts_fresh() -> None:
    first = await collect(
        "Add up the prices.",
        [
            tool_reply("prices", {"index": -1}),
            calls_reply(("prices", {"index": 0}), ("prices", {"index": 1})),
        ],
        prices("prices", ["10", "6"]),
    )
    assert "2 successful" in note(first) and "sum = 16" in note(first)
    second = loads(dumps(first))
    reopen(second, "Sum the new prices.")
    await collect(
        second,
        [calls_reply(("prices", {"index": 0}), ("prices", {"index": 1}))],
        prices("prices", ["-8", "2"]),
    )
    assert "sum = -6" in note(second)


@pytest.mark.parametrize(
    "prompt",
    [
        "Compare the prices.",
        "Compare total.txt and src/sum.py.",
        "Do not sum the prices.",
        "Compare without adding a total.",
        "Check the subtotal and summary.",
        "Implement sum(values).",
    ],
)
async def test_unrelated_numeric_calls_get_no_extra_text(prompt: str) -> None:
    session = await collect(
        prompt,
        [calls_reply(("prices", {"index": 0}), ("prices", {"index": 1}))],
        prices("prices", ["7", "2"]),
    )
    assert not note(session)


async def test_mixed_output_withdraws_only_that_tools_sum_for_the_run() -> None:
    session = await collect(
        "Sum prices and fees separately.",
        [
            calls_reply(("prices", {"index": 0}), ("prices", {"index": 1})),
            calls_reply(("prices", {"index": 2}), ("fees", {"index": 0})),
            calls_reply(
                ("prices", {"index": 0}),
                ("prices", {"index": 1}),
                ("fees", {"index": 0}),
            ),
        ],
        prices("prices", ["4", "3", "unavailable"]),
        prices("fees", ["0.04"]),
    )
    notices = [
        block["text"]
        for message in session.messages
        for block in message.content
        if block["type"] == "text" and loop_notice(block["text"])
    ]
    assert len(notices) == 3
    assert "sum = 7" in notices[0]
    assert "Ignore its earlier sum" in notices[1] and "sum =" not in notices[1]
    assert (
        "prices" not in notices[2]
        and "fees (2 successful calls): sum = 0.08" in notices[2]
    )
    assert notices[2] == note(session)


async def test_repeated_calls_count_once_each_and_never_change_the_results() -> None:
    call = tool_reply("prices", {"index": 0})
    session = await collect(
        "Return the total.",
        [call, call],
        prices("prices", ['-0.10\r\n{"result": -0.1}']),
    )
    assert "prices (2 successful calls): sum = -0.2" in note(session)
    assert session.tool_calls == 2
    assert [b["type"] for b in session.messages[2].content] == ["tool_result"]
    assert session.messages[-2].content[0]["content"] == '-0.10\r\n{"result": -0.1}'


async def test_prior_request_cannot_enable_sums_after_resume() -> None:
    s = new_session("Sum the prices.")
    reopen(s, "Now compare the prices.")
    await collect(
        s,
        [calls_reply(("prices", {"index": 0}), ("prices", {"index": 1}))],
        prices("prices", ["1", "2"]),
    )
    assert not note(s)


def test_fixed_point_boundaries_and_sign_under_a_low_precision_context() -> None:
    tiny = "0." + "0" * 63 + "1"
    with localcontext() as ctx:
        ctx.prec = 2
        totals = ToolSums()
        assert not totals.update([("a", "9" * 64 + "." + "9" * 64)])
        carry = totals.update([("a", tiny)])
        assert carry.endswith("sum = 1" + "0" * 64)
        assert totals.update([("b", "-" + tiny), ("b", "0")]).endswith("sum = -" + tiny)
        assert totals.update([("b", "+" + tiny)]).endswith("sum = 0")


def test_many_tools_bound_the_note_without_truncating_values_or_losing_state() -> None:
    totals = ToolSums()
    results = [(f"tool{n}", "9" * 64) for n in range(100) for _ in range(2)]
    summary = totals.update(results)
    assert "omitted" in summary and len(summary) < 2048
    assert summary.count("sum = " + str(2 * int("9" * 64))) == 6
    assert totals.update([("tool99", "2")]).endswith("sum = 2" + "0" * 64)


@pytest.mark.parametrize("request_sum", [True, False])
def test_cli_takes_the_task_from_the_prompt_and_keeps_stdin_as_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_sum: bool
) -> None:
    tools = tmp_path / "tools.json"
    tools.write_text(
        json.dumps(
            {
                "prices": {
                    "description": "Fetch prices",
                    "input_schema": {"type": "object", "properties": {}},
                    "command": [sys.executable, "-c", "print(7)"],
                }
            }
        )
    )
    monkeypatch.setattr("nare.person.stdin_piped", lambda: True)
    monkeypatch.setattr("nare.person.read_optional_stdin", lambda: "Sum these prices.")
    task = "ADD UP the prices." if request_sum else "Compare prices."
    model = FakeProvider(
        [calls_reply(("prices", {}), ("prices", {})), text_reply("Done")]
    )
    assert (
        main(["-p", task, "--yes", "--command-tools", str(tools)], transport=model) == 0
    )
    messages = model.calls[-1][0]
    assert "Sum these prices." in messages[0].content[0]["text"]
    assert [
        b["content"].strip() for b in messages[-1].content if b["type"] == "tool_result"
    ] == ["7", "7"]
    assert (
        any("sum = 14" in b.get("text", "") for b in messages[-1].content)
        == request_sum
    )
