"""A final answer turn before the budget, and cache reads at a weight (#394).

A run near its token budget gets one last turn with tools disabled, told to
answer now, so a review that has read most of a change ends with its findings
instead of nothing. The turn ends `done` with stop_reason `budget_wrapup`.
Separately, a cache read can count at a weight against the token budget.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fake_provider import (
    FakeProvider,
    StreamingProvider,
    StructuredProvider,
    text_reply,
    tool_reply,
)
from nare.cli import build_parser, main
from nare.contract import STOP_REASONS, describe
from nare.events import Event
from nare.loop import (
    BUDGET_WRAPUP,
    BUDGET_WRAPUP_DEFAULT,
    BUDGET_WRAPUP_SCHEMA,
    WRAPUP_REFUSED,
    budget_record,
    check_budget_wrapup,
    configure_budgets,
    run,
)
from nare.session import (
    Session,
    Usage,
    counted_tokens,
    dumps,
    loads,
    new_session,
    reopen,
)
from nare.tools import Policy
from nare.transport import Reply, ToolCall

SCHEMA = {
    "type": "object",
    "properties": {"findings": {"type": "array", "items": {"type": "string"}}},
    "required": ["findings"],
    "additionalProperties": False,
}
FINDINGS = '{"findings": ["off by one in the loop"]}'


class CappedProvider(FakeProvider):
    """A fake with a large output cap, as a transport given --max-tokens has."""

    max_tokens = 64000


def turn(path: Path, call_id: str, inputs: int, outputs: int = 1000) -> Reply:
    """A read call that counted `inputs` in and `outputs` out."""
    return replace(read_reply(path, call_id), usage=Usage(input=inputs, output=outputs))


def read_reply(path: Path, call_id: str = "call_1") -> Reply:
    return tool_reply("read", {"path": str(path)}, call_id=call_id)


def source(tmp_path: Path) -> Path:
    path = tmp_path / "code.py"
    path.write_text("print('evidence')\n")
    return path


async def drive(
    session: Session, fake: Any, tmp_path: Path, **kwargs: Any
) -> list[Event]:
    return [
        event
        async for event in run(
            session,
            transport=fake,
            policy=Policy(tools=frozenset({"read"}), root=tmp_path),
            **kwargs,
        )
    ]


def wrapups(events: list[Event]) -> list[dict[str, Any]]:
    return [e.detail["budget_wrapup"] for e in events if "budget_wrapup" in e.detail]


def last_user_text(fake: FakeProvider, turn: int) -> list[str]:
    messages, _ = fake.calls[turn]
    return [b["text"] for b in messages[-1].content if b.get("type") == "text"]


# The final turn


async def test_crossing_the_share_makes_exactly_one_final_turn_without_tools(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    fake = FakeProvider([read_reply(path), text_reply("one finding")])
    session = new_session("review")

    # 15 tokens a turn: after the first, 15 of 400 is past a share of 0.03.
    events = await drive(session, fake, tmp_path, budget_tokens=400, budget_wrapup=0.03)

    assert len(fake.calls) == 2
    # The final turn keeps the tool set on the wire, and may not call it.
    assert fake.choices == [None, "none"]
    assert fake.calls[1][1] == fake.calls[0][1] != []
    assert BUDGET_WRAPUP in last_user_text(fake, 1)
    assert (session.status, session.stop_reason) == ("done", "budget_wrapup")
    assert [e.text for e in events if e.type == "output"] == ["one finding"]
    assert not any(e.type == "error" for e in events)
    (record,) = wrapups(events)
    assert record["reason"] == "share"
    assert record["share"] == 0.03
    assert record["counted_tokens"] == record["used_tokens"] == 15
    assert record["tokens"] == 400


async def test_a_schema_run_returns_its_findings_on_the_final_turn(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    fake = FakeProvider([read_reply(path), text_reply(FINDINGS)])
    session = new_session("review")

    await drive(
        session,
        fake,
        tmp_path,
        schema=SCHEMA,
        budget_tokens=400,
        budget_wrapup=0.03,
    )

    assert BUDGET_WRAPUP_SCHEMA in last_user_text(fake, 1)
    assert (session.status, session.stop_reason) == ("done", "budget_wrapup")
    assert session.output == {"findings": ["off by one in the loop"]}


async def test_a_constrained_run_keeps_its_tools_on_the_final_turn(
    tmp_path: Path,
) -> None:
    """Withholding the tools mid-run would change the prefix: a prompt cache
    miss, and signed thinking made with the tools gone stale. The final turn
    keeps them with tool_choice none, and its answer is checked as JSON."""
    path = source(tmp_path)
    thinking = {"type": "thinking", "thinking": "look first", "signature": "sig"}
    first = read_reply(path)
    first = replace(first, content=[thinking, *first.content])
    fake = StructuredProvider([first, text_reply(FINDINGS)])
    session = new_session("review")

    events = await drive(
        session,
        fake,
        tmp_path,
        schema=SCHEMA,
        structured_output="json_schema",
        budget_tokens=400,
        budget_wrapup=0.03,
    )

    # Same tools on the wire, not constrained, no tool may be called.
    assert fake.constraints == [None, None]
    assert fake.calls[1][1] == fake.calls[0][1] != []
    assert fake.choices == [None, "none"]
    # The signed thinking goes back with the tools it was made with.
    sent = [b for m in fake.calls[1][0] for b in m.content]
    assert thinking in sent
    assert not any("structured_output" in e.detail for e in events)
    assert (session.status, session.stop_reason) == ("done", "budget_wrapup")
    assert session.output == {"findings": ["off by one in the loop"]}


async def test_a_streamed_run_takes_the_final_turn_too(tmp_path: Path) -> None:
    path = source(tmp_path)
    fake = StreamingProvider([read_reply(path), text_reply("done early")])
    session = new_session("review")

    async for _ in run(
        session,
        transport=fake,
        policy=Policy(tools=frozenset({"read"}), root=tmp_path),
        budget_tokens=400,
        budget_wrapup=0.03,
    ):
        pass

    assert fake.choices == [None, "none"]
    assert (session.status, session.stop_reason) == ("done", "budget_wrapup")


async def test_the_final_turn_leaves_room_for_the_next_turn(tmp_path: Path) -> None:
    """A share alone cannot leave room for an answer, since one turn can count
    more than what is left: the next turn's expected cost decides too."""
    path = source(tmp_path)
    fake = FakeProvider(
        [turn(path, "a", 40_000), turn(path, "b", 50_000), text_reply("answered")]
    )
    session = new_session("review")

    # After two turns, 92k of 100k is below the share of 0.99, but the next
    # turn's input (50k and growing) would not fit.
    events = await drive(
        session,
        fake,
        tmp_path,
        budget_tokens=100_000,
        budget_wrapup=0.99,
        context_window=1_000_000,
    )

    (record,) = wrapups(events)
    assert record["reason"] == "headroom"
    assert record["counted_tokens"] == 92_000
    assert record["reserve"] >= 50_000 + 1_000
    assert fake.choices == [None, None, "none"]
    assert (session.status, session.stop_reason) == ("done", "budget_wrapup")


async def test_the_first_turn_is_not_the_final_turn_for_a_large_output_cap(
    tmp_path: Path,
) -> None:
    """The projection is what a turn is expected to count, not the most it
    could: a 64k output cap does not make a 60k budget's first turn its last."""
    fake = CappedProvider([text_reply("answered")])
    session = new_session("review the change")

    events = await drive(
        session, fake, tmp_path, budget_tokens=60_000, budget_wrapup=0.85
    )

    assert wrapups(events) == []
    assert fake.choices == [None]
    assert (session.status, session.stop_reason) == ("done", "end_turn")


async def test_a_large_output_cap_does_not_end_a_run_early(tmp_path: Path) -> None:
    """Turns of 31k, 46k, 56k and 61k on a 300k budget: with the whole 64k cap
    reserved, the final turn came at 65%. Reserving the outputs seen, the run
    reaches its own answer."""
    path = source(tmp_path)
    fake = CappedProvider(
        [
            turn(path, "a", 30_000),
            turn(path, "b", 45_000),
            turn(path, "c", 55_000),
            turn(path, "d", 60_000),
            replace(text_reply("answer"), usage=Usage(input=62_000, output=2_000)),
        ]
    )
    session = new_session("review")

    events = await drive(
        session,
        fake,
        tmp_path,
        budget_tokens=300_000,
        budget_wrapup=0.85,
        context_window=1_000_000,
    )

    assert wrapups(events) == []
    assert fake.choices == [None] * 5
    assert (session.status, session.stop_reason) == ("done", "end_turn")
    assert session.usage.total_tokens == 258_000


async def test_a_resume_past_the_share_does_not_open_on_a_final_turn(
    tmp_path: Path,
) -> None:
    """Only a crossing in the invocation takes the final turn for the share,
    so a resume of a session already past it runs with its tools."""
    path = source(tmp_path)
    session = new_session("review")
    await drive(
        session,
        FakeProvider([turn(path, "a", 860, 5), text_reply("partial")]),
        tmp_path,
        budget_tokens=1000,
        budget_wrapup=0.85,
    )
    assert (session.status, session.stop_reason) == ("done", "budget_wrapup")

    resumed = loads(dumps(session))
    reopen(resumed, "now read code.py and tell me more")
    fake = FakeProvider([text_reply("more")])
    events = await drive(
        resumed, fake, tmp_path, budget_tokens=1000, budget_wrapup=0.85
    )

    assert wrapups(events) == []
    assert fake.choices == [None]
    assert (resumed.status, resumed.stop_reason) == ("done", "end_turn")


async def test_a_resume_whose_next_turn_cannot_fit_takes_the_final_turn(
    tmp_path: Path,
) -> None:
    """Past the share, a resume still takes the final turn when the next
    request's input alone would not fit in what is left."""
    path = source(tmp_path)
    session = new_session("review")
    await drive(
        session,
        FakeProvider([turn(path, "a", 860, 5), text_reply("partial")]),
        tmp_path,
        budget_tokens=1000,
        budget_wrapup=0.85,
    )
    resumed = loads(dumps(session))
    resumed.last_input_tokens = 200
    reopen(resumed, "and the rest?")
    fake = FakeProvider([text_reply("the rest")])

    events = await drive(
        resumed, fake, tmp_path, budget_tokens=1000, budget_wrapup=0.85
    )

    (record,) = wrapups(events)
    assert record["reason"] == "headroom"
    assert fake.choices == ["none"]
    assert resumed.stop_reason == "budget_wrapup"


async def test_a_resume_that_crosses_the_share_takes_the_final_turn(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    session = new_session("review")
    await drive(
        session,
        FakeProvider([text_reply("first round")]),
        tmp_path,
        budget_tokens=1000,
    )
    resumed = loads(dumps(session))
    reopen(resumed, "look closer")
    fake = FakeProvider([turn(path, "a", 850, 5), text_reply("closer")])

    events = await drive(
        resumed, fake, tmp_path, budget_tokens=1000, budget_wrapup=0.85
    )

    assert [r["reason"] for r in wrapups(events)] == ["share"]
    assert fake.choices == [None, "none"]
    assert resumed.stop_reason == "budget_wrapup"


async def test_a_tool_call_on_the_final_turn_is_refused_and_ends_at_the_budget(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    partial = Reply(
        content=[
            {"type": "text", "text": FINDINGS},
            {
                "type": "tool_use",
                "id": "call_1",
                "name": "read",
                "input": {"path": str(path)},
            },
        ],
        tool_calls=[ToolCall(id="call_1", name="read", args={"path": str(path)})],
        usage=Usage(input=10, output=5),
        stop_reason="tool_use",
    )
    fake = FakeProvider([partial, read_reply(path, "call_2"), text_reply("never")])
    session = new_session("review")

    events = await drive(
        session,
        fake,
        tmp_path,
        schema=SCHEMA,
        budget_tokens=400,
        budget_wrapup=0.03,
    )

    # One final turn and no more, and its call did not run.
    assert len(fake.calls) == 2
    refused = [
        b
        for m in session.messages
        for b in m.content
        if b.get("type") == "tool_result" and b["tool_use_id"] == "call_2"
    ]
    assert refused == [
        {
            "type": "tool_result",
            "tool_use_id": "call_2",
            "content": WRAPUP_REFUSED,
            "is_error": True,
        }
    ]
    assert (session.status, session.stop_reason) == ("error", "budget")
    assert "final answer turn" in (session.error or "")
    # What a budget stop always kept is kept.
    assert session.output == {"findings": ["off by one in the loop"]}
    error = next(e for e in events if e.type == "error")
    assert error.detail["budget"]["tokens"] == 400


async def test_an_answer_needing_a_correction_ends_at_the_budget(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    fake = FakeProvider([read_reply(path), text_reply('{"wrong": 1}')])
    session = new_session("review")

    await drive(
        session,
        fake,
        tmp_path,
        schema=SCHEMA,
        budget_tokens=400,
        budget_wrapup=0.03,
    )

    assert len(fake.calls) == 2
    assert (session.status, session.stop_reason) == ("error", "budget")
    assert session.output is None


async def test_a_failed_final_turn_ends_as_that_failure(tmp_path: Path) -> None:
    path = source(tmp_path)
    fake = FakeProvider([read_reply(path)])  # nothing left for the final turn
    session = new_session("review")

    await drive(session, fake, tmp_path, budget_tokens=400, budget_wrapup=0.03)

    assert len(fake.calls) == 2
    assert session.status == "error"
    assert session.stop_reason is None
    assert "ran out of scripted replies" in (session.error or "")


async def test_a_run_already_at_its_budget_makes_no_final_turn(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    # One turn jumps from below the share straight past the budget.
    jump = replace(read_reply(path), usage=Usage(input=100, output=5))
    fake = FakeProvider([jump, text_reply("done")])
    session = new_session("review")

    events = await drive(session, fake, tmp_path, budget_tokens=100, budget_wrapup=0.5)

    assert len(fake.calls) == 1
    assert wrapups(events) == []
    assert (session.status, session.stop_reason) == ("error", "budget")


async def test_off_is_todays_behaviour(tmp_path: Path) -> None:
    path = source(tmp_path)
    fake = FakeProvider(
        [read_reply(path), read_reply(path, "call_2"), text_reply("done")]
    )
    session = new_session("review")

    events = await drive(session, fake, tmp_path, budget_tokens=30)

    assert fake.choices == [None, None]
    assert wrapups(events) == []
    assert (session.status, session.stop_reason) == ("error", "budget")


async def test_a_usd_budget_takes_the_final_turn_at_its_share(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    priced = read_reply(path)
    priced = replace(priced, cost=0.5)
    fake = FakeProvider([priced, text_reply("answered")])
    session = new_session("review")

    events = await drive(session, fake, tmp_path, budget_usd=0.6, budget_wrapup=0.8)

    (record,) = wrapups(events)
    assert record["reason"] == "usd"
    assert (record["usd"], record["used_usd"]) == (0.6, 0.5)
    assert session.stop_reason == "budget_wrapup"


async def test_the_turn_limit_summary_wins_over_the_final_turn(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    fake = FakeProvider([read_reply(path), text_reply("summary")])
    session = new_session("review")

    events = await drive(
        session,
        fake,
        tmp_path,
        max_turns=1,
        budget_tokens=400,
        budget_wrapup=0.03,
    )

    assert wrapups(events) == []
    assert (session.status, session.stop_reason) == ("error", "max_turns")


def test_the_share_is_checked() -> None:
    check_budget_wrapup(None)
    check_budget_wrapup(1)
    check_budget_wrapup(0.5)
    bad_values: list[Any] = [0, -0.1, 1.5, float("nan"), float("inf"), True, "0.5"]
    for bad in bad_values:
        with pytest.raises(ValueError, match="budget_wrapup"):
            check_budget_wrapup(bad)


async def test_run_refuses_a_bad_share_before_any_call(tmp_path: Path) -> None:
    fake = FakeProvider([text_reply("done")])
    with pytest.raises(ValueError, match="budget_wrapup"):
        await drive(new_session("x"), fake, tmp_path, budget_wrapup=2)
    assert fake.calls == []


# Cache reads at a weight


def test_the_weight_counts_cache_reads_and_nothing_else() -> None:
    usage = Usage(input=3, output=2, cache_read=7, cache_write=4)
    assert usage.counted() == usage.total_tokens == 16
    assert usage.counted(1.0) == 16
    assert usage.counted(0) == 9
    # A fractional cache read rounds up, so a weight never undercounts.
    assert usage.counted(0.1) == 3 + 2 + 4 + 1
    assert Usage(cache_read=200_000).counted(0.1) == 20_000
    assert Usage(cache_read=15).counted(0.1) == 2


def test_the_weight_is_saved_with_the_budget_and_kept_on_resume() -> None:
    session = new_session("x")
    configure_budgets(session, 100, cache_read_weight=0.1)
    assert session.budget == {"tokens": 100, "cache_read_weight": 0.1}
    configure_budgets(session)
    assert session.budget["cache_read_weight"] == 0.1
    configure_budgets(session, cache_read_weight=0.5)
    assert session.budget["cache_read_weight"] == 0.5
    for bad in (-0.1, 1.5, float("nan"), True):
        with pytest.raises(ValueError, match="cache_read_weight"):
            configure_budgets(session, cache_read_weight=bad)


def test_without_a_weight_the_budget_record_is_unchanged() -> None:
    session = new_session("x")
    configure_budgets(session, 100)
    session.usage = Usage(input=10, output=5, cache_read=100)
    assert budget_record(session) == {
        "tokens": 100,
        "used_tokens": 115,
        "used_usd": 0.0,
    }
    assert counted_tokens(session) == 115


async def test_a_weighted_budget_counts_less_and_reports_both(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)

    def cached(call_id: str) -> Reply:
        reply = read_reply(path, call_id)
        return replace(reply, usage=Usage(input=10, output=5, cache_read=100))

    # In full, the first turn's 115 tokens exhaust a budget of 100.
    full = new_session("review")
    await drive(
        full,
        FakeProvider([cached("c1"), text_reply("done")]),
        tmp_path,
        budget_tokens=100,
    )
    assert (full.status, full.stop_reason) == ("error", "budget")

    # At 0.1, it counts 25, and the run goes on to answer.
    weighted = new_session("review")
    fake = FakeProvider([cached("c1"), text_reply("answered")])
    await drive(weighted, fake, tmp_path, budget_tokens=100, cache_read_weight=0.1)
    assert (weighted.status, weighted.stop_reason) == ("done", "end_turn")
    record = budget_record(weighted)
    assert record["used_tokens"] == weighted.usage.total_tokens == 130
    assert record["counted_tokens"] == 10 + 5 + 10 + 10 + 5
    assert record["cache_read_weight"] == 0.1
    # Usage is recorded raw.
    assert weighted.usage.cache_read == 100


async def test_an_exhausted_weighted_budget_names_both_counts(
    tmp_path: Path,
) -> None:
    path = source(tmp_path)
    reply = read_reply(path)
    reply = replace(reply, usage=Usage(input=30, output=5, cache_read=100))
    session = new_session("review")

    await drive(
        session,
        FakeProvider([reply]),
        tmp_path,
        budget_tokens=40,
        cache_read_weight=0.1,
    )

    assert session.stop_reason == "budget"
    assert session.error == (
        "token budget exhausted: counted 45 with cache reads at 0.1 "
        "(used 135), limit 40"
    )


async def test_the_final_turn_counts_with_the_weight(tmp_path: Path) -> None:
    path = source(tmp_path)
    reply = read_reply(path)
    reply = replace(reply, usage=Usage(input=10, output=5, cache_read=1000))
    fake = FakeProvider([reply, read_reply(path, "call_2"), text_reply("done")])
    session = new_session("review")

    # Counted in full, 1015 is past 85% of 1500; weighted, 115 is not, and
    # the reserve (the last input, 110 counted, plus 5 out) still fits.
    events = await drive(
        session,
        fake,
        tmp_path,
        budget_tokens=1500,
        budget_wrapup=0.85,
        cache_read_weight=0.1,
    )

    assert wrapups(events) == []
    assert fake.choices == [None, None, None]


# Defaults and the command line


def test_the_library_defaults_are_off() -> None:
    params = inspect.signature(run).parameters
    assert params["budget_wrapup"].default is None
    assert params["cache_read_weight"].default is None


def test_the_command_line_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NARE_BUDGET_WRAPUP", raising=False)
    monkeypatch.delenv("NARE_BUDGET_CACHE_READ_WEIGHT", raising=False)
    args = build_parser().parse_args(["run", "--yes", "x"])
    assert args.budget_wrapup == BUDGET_WRAPUP_DEFAULT == 0.85
    assert args.budget_cache_read_weight is None


def test_the_command_line_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NARE_BUDGET_WRAPUP", "off")
    monkeypatch.setenv("NARE_BUDGET_CACHE_READ_WEIGHT", "0.1")
    args = build_parser().parse_args(["run", "--yes", "x"])
    assert args.budget_wrapup is None
    assert args.budget_cache_read_weight == 0.1
    args = build_parser().parse_args(["run", "--yes", "--budget-wrapup", "0.9", "x"])
    assert args.budget_wrapup == 0.9


@pytest.mark.parametrize(
    "flag",
    [
        ["--budget-wrapup", "0"],
        ["--budget-wrapup", "1.5"],
        ["--budget-wrapup", "nan"],
        ["--budget-wrapup", "soon"],
        ["--budget-cache-read-weight", "-1"],
        ["--budget-cache-read-weight", "2"],
        ["--budget-cache-read-weight", "inf"],
    ],
)
def test_a_bad_value_never_starts(
    flag: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeProvider([text_reply("done")])
    with pytest.raises(SystemExit) as exited:
        code = main(["run", "--yes", "--jsonl", *flag, "go"], transport=fake)
        raise SystemExit(code)
    assert exited.value.code == 2
    assert fake.calls == []
    assert capsys.readouterr().out == ""


def lines(out: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def test_the_command_line_takes_the_final_turn_by_default(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NARE_BUDGET_WRAPUP", raising=False)
    path = source(tmp_path)
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps(SCHEMA))
    saved = tmp_path / "s.json"
    # The first turn counts 355 of 400, past the default share of 0.85.
    first = replace(read_reply(path), usage=Usage(input=350, output=5))
    fake = FakeProvider([first, text_reply(FINDINGS)])

    code = main(
        ["run", "--yes", "--jsonl", "--root", str(tmp_path), "--tools", "read"]
        + ["--budget-tokens", "400", "--schema", str(schema)]
        + ["--session", str(saved), "review"],
        transport=fake,
    )

    out = lines(capsys.readouterr().out)
    result = out[-1]
    assert code == 0
    assert fake.choices == [None, "none"]
    assert (result["status"], result["stop_reason"]) == ("done", "budget_wrapup")
    assert result["output"] == {"findings": ["off by one in the loop"]}
    assert result["budget"]["wrapup"] == 0.85
    assert result["budget"]["tokens"] == 400
    assert "counted_tokens" not in result["budget"]
    assert [
        e["detail"]["budget_wrapup"]["reason"]
        for e in out
        if "budget_wrapup" in e.get("detail", {})
    ] == ["share"]
    session = loads(saved.read_text())
    assert (session.status, session.stop_reason) == ("done", "budget_wrapup")


def test_off_on_the_command_line_stops_at_the_budget(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = source(tmp_path)
    fake = FakeProvider(
        [read_reply(path), read_reply(path, "call_2"), text_reply("done")]
    )

    code = main(
        ["run", "--yes", "--jsonl", "--root", str(tmp_path), "--tools", "read"]
        + ["--budget-tokens", "30", "--budget-wrapup", "off", "review"],
        transport=fake,
    )

    result = lines(capsys.readouterr().out)[-1]
    assert code == 1
    assert fake.choices == [None, None]
    assert (result["status"], result["stop_reason"]) == ("error", "budget")
    assert "wrapup" not in result["budget"]


def test_the_command_line_weight_is_saved_and_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = source(tmp_path)
    reply = read_reply(path)
    reply = replace(reply, usage=Usage(input=10, output=5, cache_read=100))
    saved = tmp_path / "s.json"
    fake = FakeProvider([reply, text_reply("answered")])

    code = main(
        ["run", "--yes", "--jsonl", "--root", str(tmp_path), "--tools", "read"]
        + ["--budget-tokens", "100", "--budget-cache-read-weight", "0.1"]
        + ["--session", str(saved), "review"],
        transport=fake,
    )

    result = lines(capsys.readouterr().out)[-1]
    assert code == 0
    assert result["usage"]["total"] == result["budget"]["used_tokens"] == 130
    assert result["budget"]["counted_tokens"] == 40
    assert result["budget"]["cache_read_weight"] == 0.1
    assert json.loads(saved.read_text())["budget"]["cache_read_weight"] == 0.1


def test_the_contract_advertises_the_stop_reason_and_the_flags() -> None:
    assert ("budget_wrapup", "limit", ("done",)) in STOP_REASONS
    described = describe()
    assert {
        "stop_reason": "budget_wrapup",
        "kind": "limit",
        "statuses": ["done"],
    } in described["stop_reasons"]
    assert described["budget_wrapup"]["default"] == BUDGET_WRAPUP_DEFAULT
    assert described["budget_wrapup"]["stop_reason"] == "budget_wrapup"
    assert described["budget_cache_read_weight"]["default"] == 1.0
    for flag in ("--budget-wrapup", "--budget-cache-read-weight"):
        assert flag in described["flags"]


def test_the_contract_documents_the_final_turn() -> None:
    doc = (Path(__file__).parent.parent / "docs" / "contract.md").read_text(
        encoding="utf-8"
    )
    assert "| `budget_wrapup` | `limit` | `done` |" in doc
    section = doc.split("### Final answer turn before the budget", 1)[1]
    section = section.split("\n### ", 1)[0]
    for needle in ("--budget-wrapup", "NARE_BUDGET_WRAPUP", "0.85", "`off`"):
        assert needle in section
    weight = doc.split("### Cache reads at a weight", 1)[1].split("\n## ", 1)[0]
    for needle in ("--budget-cache-read-weight", "NARE_BUDGET_CACHE_READ_WEIGHT"):
        assert needle in weight
