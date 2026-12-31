"""An opted-in run needs a usable final turn, even without a schema."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fake_provider import (
    FakeProvider,
    StreamingProvider,
    StructuredProvider,
    text_reply,
    thinking_reply,
    tool_reply,
)
from nare import Policy, new_session, run
from nare.cli import main
from nare.contract import describe
from nare.loop import loop_notice
from nare.session import Usage, dumps, loads
from nare.transport import Reply, StopReason

EMPTY = Reply([], [], Usage(input=10, output=5), "end_turn")
ORPHAN = text_reply('{"ok":false}', stop_reason="tool_use")


@pytest.mark.parametrize("provider", [FakeProvider, StreamingProvider])
@pytest.mark.parametrize(
    "missing",
    [EMPTY, text_reply(" \n\t", stop_reason="stop_sequence"), thinking_reply(), ORPHAN],
)
async def test_corrects_once_without_replaying_the_rejected_turn(
    provider: type[FakeProvider], missing: Reply
) -> None:
    fake = provider([missing, text_reply("42")])
    s = new_session("Answer")
    events = [e async for e in run(s, transport=fake, require_answer=True)]
    assert (s.status, s.turns, s.usage.output) == ("done", 2, 10)
    assert [e.text for e in events if e.type == "output"] == ["42"]
    assert len([e for e in events if e.type == "cost"]) == 2
    (correction,) = [
        e.detail["answer_correction"] for e in events if "answer_correction" in e.detail
    ]
    assert correction["kind"] == "answer" and correction["charged"]
    messages, _ = fake.calls[1]
    assert [m.role for m in messages] == ["user"]
    assert loop_notice(messages[0].content[-1]["text"])
    assert [m.role for m in loads(dumps(s)).messages] == ["user", "assistant"]


@pytest.mark.parametrize("checks", [True, False])
async def test_missing_calls_cannot_supply_even_valid_json(checks: bool) -> None:
    def unexpected(answer: Any) -> list[str]:
        pytest.fail(f"checked rejected reply {answer!r}")

    s = new_session("go")
    events = [
        e
        async for e in run(
            s,
            transport=FakeProvider([ORPHAN, ORPHAN]),
            require_answer=True,
            schema={"type": "object"},
            check=unexpected if checks else None,
            verify=unexpected if checks else None,
        )
    ]
    assert (s.status, s.stop_reason, s.output) == ("error", "no_answer", None)
    assert all(e.type != "output" for e in events)
    assert [m.role for m in s.messages] == ["user"]


async def test_real_tool_results_survive_and_schema_shares_the_budget(
    tmp_path: Path,
) -> None:
    fake = FakeProvider(
        [tool_reply("write", {"path": "x", "content": "ok"}), EMPTY, text_reply("[]")]
    )
    s = new_session("write")
    _ = [
        e
        async for e in run(
            s,
            transport=fake,
            policy=Policy(root=tmp_path),
            require_answer=True,
            schema={"type": "object"},
        )
    ]
    assert (s.stop_reason, s.tool_calls, s.schema_corrections) == (
        "schema_violation",
        1,
        1,
    )
    assert (tmp_path / "x").read_text() == "ok"
    assert fake.calls[2][0][-1].content[0]["type"] == "tool_result"


@pytest.mark.parametrize("blank", [EMPTY, text_reply("   ")])
async def test_blank_answer_keeps_schema_correction_and_valid_history(
    blank: Reply,
) -> None:
    fake = FakeProvider([blank, text_reply("{}")])
    s = new_session("go")
    _ = [e async for e in run(s, transport=fake, schema={"type": "object"})]
    assert (s.status, s.output, s.schema_corrections) == ("done", {}, 1)
    assert [m.role for m in fake.calls[1][0]] == ["user"]


async def test_blank_constrained_correction_keeps_the_schema() -> None:
    schema = {"type": "object"}
    fake = StructuredProvider([text_reply("[]"), EMPTY, text_reply("{}")])
    s = new_session("go")
    _ = [
        e
        async for e in run(
            s,
            transport=fake,
            schema=schema,
            structured_output="json_schema",
            require_answer=True,
            max_corrections=2,
        )
    ]
    assert fake.constraints == [None, schema, schema]
    assert (s.status, s.output, s.schema_corrections) == ("done", {}, 2)


@pytest.mark.parametrize("reason", ["max_tokens", "refusal", "repetition"])
async def test_unfinished_reply_keeps_its_own_stop(reason: StopReason) -> None:
    s = new_session("go")
    fake = FakeProvider([text_reply("", stop_reason=reason)])
    _ = [e async for e in run(s, transport=fake, require_answer=True, max_cutoffs=0)]
    assert (s.stop_reason, s.schema_corrections) == (reason, 0)


@pytest.mark.parametrize("summary", [True, False])
async def test_no_correction_on_terminal_turn(tmp_path: Path, summary: bool) -> None:
    fake = FakeProvider([tool_reply("read", {"path": "x"}), EMPTY])
    s = new_session("read")
    (tmp_path / "x").write_text("text")
    events = [
        e
        async for e in run(
            s,
            transport=fake,
            policy=Policy(root=tmp_path),
            require_answer=True,
            max_turns=1 if summary else 10,
            budget_tokens=400,
            budget_wrapup=0.03,
        )
    ]
    assert (s.status, s.stop_reason) == ("error", "max_turns" if summary else "budget")
    assert len(fake.calls) == 2 and s.schema_corrections == 0
    assert all(e.type != "output" for e in events)


def test_cli_opt_in_exhaustion_and_discovery(capsys: Any) -> None:
    args = ["run", "go", "--yes", "--jsonl", "--contract", "4", "--tools", "none"]
    assert main(args, transport=FakeProvider([EMPTY])) == 1
    first = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert (first[-1]["status"], first[-1]["stop_reason"]) == ("error", "no_answer")
    assert first[-1]["turns"] == 1
    assert all(e["type"] != "output" for e in first)
    assert (
        main(
            [*args, "--require-answer", "--max-corrections", "2"],
            transport=FakeProvider([EMPTY, thinking_reply(), EMPTY]),
        )
        != 0
    )
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    result = events[-1]
    assert (result["status"], result["stop_reason"]) == ("error", "no_answer")
    assert result["budget"]["used_schema_corrections"] == 2
    assert [c["kind"] for c in result["corrections"]] == ["answer", "answer"]
    assert all(e["type"] != "output" for e in events)
    contract = describe()
    assert contract["answer_requirement"]["flag"] == "--require-answer"
    assert "--require-answer" in contract["flags"]


@pytest.mark.parametrize("provider", [FakeProvider, StreamingProvider])
async def test_blank_default_is_an_error_and_leaves_resumable_history(
    provider: type[FakeProvider],
) -> None:
    fake = provider([text_reply("  \t")])
    s = new_session("go")
    events = [e async for e in run(s, transport=fake)]
    assert (s.status, s.stop_reason, s.turns) == ("error", "no_answer", 1)
    assert all(e.type != "output" for e in events)
    assert [m.role for m in loads(dumps(s)).messages] == ["user"]
