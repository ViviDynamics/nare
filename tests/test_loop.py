import asyncio
from pathlib import Path
from typing import Any

import pytest

import nare
from fake_provider import (
    Exploding,
    FakeProvider,
    calls_reply,
    text_reply,
    thinking_reply,
    tool_reply,
)
from nare.loop import (
    ASK_NOT_ALONE,
    ASK_NOT_DELIVERED,
    INTERRUPTED,
    MAX_TURNS_DEFAULT,
    run,
    step,
)
from nare.session import (
    Session,
    Status,
    Usage,
    append_user_text,
    dumps,
    loads,
    new_session,
)
from nare.tools import Policy, approve_all, group_alive, stop_group
from nare.transport import Reply, ToolCall, Transport


async def test_a_reply_without_tool_calls_finishes_the_session() -> None:
    session = new_session("say hi")
    await step(session, FakeProvider([text_reply("all done")]), approve_all, Policy())
    assert session.status == "done"
    assert session.stop_reason == "end_turn"
    assert session.turns == 1


async def test_usage_accumulates_across_steps() -> None:
    session = new_session("go")
    fake = FakeProvider([text_reply("one"), text_reply("two")])
    await step(session, fake, approve_all, Policy())
    session.status = "working"
    await step(session, fake, approve_all, Policy())
    assert session.usage == Usage(input=20, output=10, cost=None)
    assert session.turns == 2


async def test_the_assistant_reply_lands_in_the_transcript() -> None:
    session = new_session("go")
    await step(session, FakeProvider([text_reply("all done")]), approve_all, Policy())
    assert session.messages[-1].role == "assistant"
    assert session.messages[-1].content == [{"type": "text", "text": "all done"}]


async def test_a_tool_call_runs_and_appends_a_user_result(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    session = new_session("write a file")
    fake = FakeProvider([tool_reply("write", {"path": str(target), "content": "hi"})])
    await step(session, fake, approve_all, Policy())
    assert target.read_text() == "hi"
    assert session.status == "working"
    assert session.messages[-1].role == "user"
    assert session.messages[-1].content[0]["type"] == "tool_result"


async def test_ask_blocks_the_session_with_questions() -> None:
    session = new_session("do the thing")
    fake = FakeProvider([tool_reply("ask", {"questions": ["which file?"]})])
    await step(session, fake, approve_all, Policy())
    assert session.status == "blocked"
    assert session.questions == ["which file?"]
    # The tool_result is still appended, so a resume picks up from a
    # well-formed transcript rather than a dangling tool_use.
    assert session.messages[-1].content[0]["type"] == "tool_result"


async def test_two_asks_alone_block_with_every_question() -> None:
    session = new_session("do the thing")
    fake = FakeProvider(
        [
            calls_reply(
                ("ask", {"questions": ["which file?"]}),
                ("ask", {"questions": ["which value?", "which branch?"]}),
            )
        ]
    )
    await step(session, fake, approve_all, Policy())
    assert session.status == "blocked"
    assert session.questions == ["which file?", "which value?", "which branch?"]


async def test_an_ask_beside_an_edit_is_rejected_and_the_edit_runs(
    tmp_path: Path,
) -> None:
    target = tmp_path / "shape.py"
    target.write_text("def calc_area(): ...\n")
    session = new_session("rename calc_area")
    fake = FakeProvider(
        [
            calls_reply(
                ("edit", {"path": str(target), "old": "calc_area", "new": "area"}),
                ("ask", {"questions": ["should I also run the tests?"]}),
            ),
            text_reply("renamed"),
        ]
    )
    await step(session, fake, approve_all, Policy())

    assert target.read_text() == "def area(): ...\n"
    assert session.status == "working"
    assert session.questions == []
    edit_result, ask_result = session.messages[-1].content
    assert [edit_result["tool_use_id"], ask_result["tool_use_id"]] == [
        "call_1",
        "call_2",
    ]
    assert edit_result["is_error"] is False
    assert ask_result["is_error"] is True
    assert ask_result["content"] == ASK_NOT_ALONE
    # The rejected ask is still visible to a reader of the stream.
    assert [e.text for e in session.events if e.type == "tool_use"] == ["edit", "ask"]

    finished = await step(session, fake, approve_all, Policy())
    assert finished.status == "done"


async def test_an_ask_the_policy_refuses_never_blocks() -> None:
    session = new_session("do the thing")
    fake = FakeProvider([tool_reply("ask", {"questions": ["which file?"]})])
    await step(session, fake, approve_all, Policy(tools=frozenset({"read"})))
    assert session.status == "working"
    assert session.questions == []
    assert "not allowed" in session.messages[-1].content[0]["content"]


async def test_a_refused_ask_beside_other_calls_gets_the_policy_refusal(
    tmp_path: Path,
) -> None:
    target = tmp_path / "a.txt"
    target.write_text("hi")
    session = new_session("go")
    fake = FakeProvider(
        [
            calls_reply(
                ("read", {"path": str(target)}),
                ("ask", {"questions": ["which?"]}),
            )
        ]
    )
    await step(session, fake, approve_all, Policy(tools=frozenset({"read"})))
    ask_result = session.messages[-1].content[1]
    assert ask_result["is_error"] is True
    assert "not allowed" in ask_result["content"]
    assert session.status == "working"


async def test_an_ask_that_fails_never_blocks() -> None:
    # No questions argument: ask() raises, dispatch returns an error, and a
    # blocked session with nothing to ask would tell the caller nothing.
    session = new_session("go")
    await step(session, FakeProvider([tool_reply("ask", {})]), approve_all, Policy())
    assert session.status == "working"
    assert session.messages[-1].content[0]["is_error"] is True


async def test_an_ask_with_no_questions_never_blocks() -> None:
    empties: list[list[str] | str | None] = [[], None, "", [""], ["  "], "  "]
    for empty in empties:
        session = new_session("go")
        fake = FakeProvider([tool_reply("ask", {"questions": empty})])
        await step(session, fake, approve_all, Policy())
        assert session.status == "working"
        assert session.messages[-1].content[0]["is_error"] is True


async def test_a_blank_beside_a_real_question_is_dropped() -> None:
    session = new_session("go")
    fake = FakeProvider([tool_reply("ask", {"questions": ["which?", " "]})])
    await step(session, fake, approve_all, Policy())
    assert session.status == "blocked"
    assert session.questions == ["which?"]


async def test_a_good_ask_beside_a_failed_one_is_not_reported_recorded() -> None:
    session = new_session("go")
    fake = FakeProvider(
        [calls_reply(("ask", {"questions": ["which?"]}), ("ask", {"questions": []}))]
    )
    await step(session, fake, approve_all, Policy())
    assert session.status == "working"
    assert session.questions == []
    good, bad = session.messages[-1].content
    assert good["is_error"] is True
    assert good["content"] == ASK_NOT_DELIVERED
    assert bad["is_error"] is True
    assert bad["content"] != ASK_NOT_DELIVERED


async def test_an_unapproved_ask_never_blocks() -> None:
    session = new_session("go")
    fake = FakeProvider([tool_reply("ask", {"questions": ["which?"]})])
    await step(session, fake, lambda tool, args: False, Policy())
    assert session.status == "working"
    assert session.questions == []


async def test_an_ask_alone_after_changes_is_honoured(tmp_path: Path) -> None:
    # A model may find the ambiguity while working; nothing here can tell that
    # apart from a follow-up offer, so a later lone ask blocks.
    target = tmp_path / "out.txt"
    session = new_session("go")
    fake = FakeProvider(
        [
            tool_reply("write", {"path": str(target), "content": "hi"}),
            tool_reply("ask", {"questions": ["which format?"]}),
        ]
    )
    await drain(session, fake)
    assert target.read_text() == "hi"
    assert session.status == "blocked"
    assert session.questions == ["which format?"]


async def test_a_truncated_ask_is_an_error_not_blocked() -> None:
    session = new_session("go")
    fake = FakeProvider(
        [tool_reply("ask", {"questions": ["which"]}, stop_reason="max_tokens")]
    )
    await step(session, fake, approve_all, Policy())
    assert session.status == "error"
    assert session.questions == []


async def test_a_failing_tool_keeps_the_session_working() -> None:
    session = new_session("read a missing file")
    fake = FakeProvider([tool_reply("read", {"path": "/nope/nope.py"})])
    await step(session, fake, approve_all, Policy())
    assert session.status == "working"
    assert session.messages[-1].content[0]["is_error"] is True


async def test_step_emits_progress_and_cost_events() -> None:
    session = new_session("go")
    await step(session, FakeProvider([text_reply("all done")]), approve_all, Policy())
    kinds = [e.type for e in session.events]
    assert kinds == ["progress", "cost", "output"]
    assert session.events[0].text == "all done"
    assert session.events[1].detail == {
        "input": 10,
        "output": 5,
        "cache_read": 0,
        "cache_write": 0,
        "cost": None,
        "estimated": False,
        "total": 15,
        "timing": None,
    }
    assert session.events[2].text == "all done"


async def test_step_emits_a_tool_use_event(tmp_path: Path) -> None:
    session = new_session("go")
    fake = FakeProvider([tool_reply("bash", {"command": "echo hi"})])
    await step(session, fake, approve_all, Policy())
    # The full order is a contract, not an accident: task 13 asserts a golden
    # JSONL stream, and the downstream adapter is built against this sequence.
    # The one `progress` is the call's result: the reply carries no text
    # block.
    assert [e.type for e in session.events] == ["cost", "tool_use", "progress"]
    tool_events = [e for e in session.events if e.type == "tool_use"]
    assert len(tool_events) == 1
    assert tool_events[0].text == "bash"
    assert tool_events[0].detail == {"command": "echo hi"}


async def test_thinking_blocks_become_thinking_events() -> None:
    from nare.transport import Reply

    session = new_session("go")
    reply = Reply(
        content=[
            {"type": "thinking", "thinking": "let me consider"},
            {"type": "text", "text": "done"},
        ],
        tool_calls=[],
        usage=Usage(input=1, output=1),
        stop_reason="end_turn",
    )
    await step(session, FakeProvider([reply]), approve_all, Policy())
    assert [e.type for e in session.events][:2] == ["thinking", "progress"]


async def drain(
    session: Session, transport: Transport, *, max_turns: int = MAX_TURNS_DEFAULT
) -> list[str]:
    return [
        e.type
        async for e in run(
            session, transport=transport, max_turns=max_turns, policy=Policy()
        )
    ]


async def test_run_drives_to_done_and_yields_every_event(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    session = new_session("write then finish")
    fake = FakeProvider(
        [
            tool_reply("write", {"path": str(target), "content": "hi"}),
            text_reply("finished"),
        ]
    )
    kinds = await drain(session, fake)
    assert kinds == [
        "progress",
        "cost",
        "tool_use",
        "progress",  # the write's result
        "progress",
        "cost",
        "output",
    ]
    assert session.status == "done"
    assert session.turns == 2
    assert target.read_text() == "hi"


async def test_run_stops_at_blocked() -> None:
    session = new_session("go")
    fake = FakeProvider([tool_reply("ask", {"questions": ["which one?"]})])
    await drain(session, fake)
    assert session.status == "blocked"
    assert session.questions == ["which one?"]


async def test_max_turns_ends_the_run_honestly(tmp_path: Path) -> None:
    session = new_session("loop forever")
    fake = FakeProvider([tool_reply("bash", {"command": "true"}) for _ in range(5)])
    kinds = await drain(session, fake, max_turns=2)
    assert session.status == "error"
    assert session.stop_reason == "max_turns"
    assert session.turns == 3
    assert "error" in kinds


async def test_a_transport_failure_becomes_status_error() -> None:
    session = new_session("go")
    kinds = await drain(session, Exploding())
    assert session.status == "error"
    assert session.error is not None
    assert "connection reset" in session.error
    assert kinds == ["progress", "error"]


async def test_events_are_drained_not_hoarded() -> None:
    session = new_session("go")
    await drain(session, FakeProvider([text_reply("done")]))
    assert session.events == []


async def test_a_resumed_session_runs_identically(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    first = new_session("write then finish")
    await drain(
        first, FakeProvider([tool_reply("ask", {"questions": ["which path?"]})])
    )
    assert first.status == "blocked"

    revived = loads(dumps(first))
    assert revived == first

    append_user_text(revived, f"use {target}")
    working: Status = "working"
    revived.status = working
    fake = FakeProvider(
        [
            tool_reply("write", {"path": str(target), "content": "hi"}),
            text_reply("finished"),
        ]
    )
    await drain(revived, fake)
    assert revived.status == "done"
    assert revived.turns == 3
    assert target.read_text() == "hi"
    # The revived transcript is what the transport actually saw.
    assert fake.calls[0][0][0].role == "user"


def test_the_public_api_is_the_documented_surface() -> None:
    assert set(nare.__all__) == {
        "CallContext",
        "Event",
        "Message",
        "Policy",
        "Reply",
        "ReplayTransport",
        "Session",
        "Timing",
        "Tool",
        "ToolCall",
        "ToolError",
        "Transport",
        "Usage",
        "append_user_image",
        "approve_all",
        "dumps",
        "fork",
        "loads",
        "make_transport",
        "new_session",
        "run",
        "step",
    }
    for name in nare.__all__:
        assert hasattr(nare, name), name


async def test_a_dying_dispatch_still_answers_every_tool_use() -> None:
    # A transcript ending in an unanswered tool_use is rejected by the vendor
    # on every future resume, so the session would be dead for good.
    session = new_session("go")
    fake = FakeProvider([tool_reply("bash", {"command": "ls"})])

    def explode(tool: str, args: dict[str, object]) -> bool:
        raise ConnectionError("approval service is down")

    await step(session, fake, explode, Policy())
    assert session.messages[-1].role == "user"
    assert [b["type"] for b in session.messages[-1].content] == ["tool_result"]


async def test_a_truncated_turn_is_an_error_not_a_finished_one() -> None:
    # A caller reads done as "the task succeeded", so reporting a cut-off
    # answer as done would tell it something false.
    session = new_session("write an essay")
    fake = FakeProvider([text_reply("half an ans", stop_reason="max_tokens")])
    await step(session, fake, approve_all, Policy())
    assert session.status == "error"
    assert session.stop_reason == "max_tokens"
    assert "max_tokens" in (session.error or "")


async def test_a_refusal_is_an_error_not_a_finished_one() -> None:
    session = new_session("do something dubious")
    fake = FakeProvider([text_reply("", stop_reason="refusal")])
    await step(session, fake, approve_all, Policy())
    assert session.status == "error"
    assert session.stop_reason == "refusal"


async def test_a_thinking_only_reply_is_an_error_not_a_silent_done() -> None:
    # Reasoning with no answer is what a proxy translation failure looks
    # like; reporting done would read as a successful, silent completion.
    session = new_session("write an essay")
    fake = FakeProvider([thinking_reply()])
    await step(session, fake, approve_all, Policy())
    assert session.status == "error"
    assert "reasoning" in (session.error or "")
    assert session.output is None
    assert session.events[-1].type == "error"


async def test_a_truncated_tool_call_is_answered_but_never_run(tmp_path: Path) -> None:
    # A cut-off `write` would overwrite a real file with partial content, but
    # skipping it must not leave a dangling tool_use either.
    target = tmp_path / "keep.txt"
    target.write_text("original")
    session = new_session("write a file")
    fake = FakeProvider(
        [
            tool_reply(
                "write",
                {"path": str(target), "content": "trunc"},
                stop_reason="max_tokens",
            )
        ]
    )
    await step(session, fake, approve_all, Policy())
    assert target.read_text() == "original"
    assert session.status == "error"
    assert session.messages[-1].role == "user"
    assert session.messages[-1].content[0]["is_error"] is True


async def test_max_turns_is_a_budget_for_this_invocation_not_a_lifetime_total() -> None:
    # A caller may resume the same session once per feedback round; a cumulative
    # budget makes every resume past the Nth die before its first call.
    session = new_session("go")
    session.turns = 49
    fake = FakeProvider([text_reply("finished")])
    kinds = await drain(session, fake, max_turns=2)
    assert session.status == "done"
    assert session.turns == 50
    assert "error" not in kinds


async def test_a_transport_failure_does_not_inherit_the_last_turns_stop_reason() -> (
    None
):
    # The previous turn's "tool_use" describes that turn, not this failure.
    session = new_session("go")
    await step(
        session,
        FakeProvider([tool_reply("bash", {"command": "true"})]),
        approve_all,
        Policy(),
    )
    assert session.stop_reason == "tool_use"
    await drain(session, Exploding())
    assert session.status == "error"
    assert session.stop_reason is None


async def test_cancelling_dispatch_answers_the_rest_as_interrupted() -> None:
    session = new_session("go")
    calls = [
        ToolCall(id="c1", name="bash", args={"command": "true"}),
        ToolCall(id="c2", name="bash", args={"command": "true"}),
    ]
    reply = Reply(
        content=[
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.args}
            for c in calls
        ],
        tool_calls=calls,
        usage=Usage(input=10, output=5),
        stop_reason="tool_use",
    )
    asked = asyncio.Event()
    seen: list[str] = []

    async def first_only(tool: str, args: dict[str, Any]) -> bool:
        seen.append(tool)
        if len(seen) == 1:
            return True
        asked.set()
        await asyncio.Event().wait()  # a person who never answers
        return True

    task = asyncio.create_task(
        step(session, FakeProvider([reply]), first_only, Policy())
    )
    await asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Still a transcript a vendor accepts: every tool_use answered, roles alternate.
    assert [m.role for m in session.messages] == ["user", "assistant", "user"]
    answers = session.messages[-1].content
    assert [b["tool_use_id"] for b in answers] == ["c1", "c2"]
    assert answers[0]["content"].startswith("exit 0")
    assert answers[1]["content"] == INTERRUPTED
    assert answers[1]["is_error"] is True


async def test_a_bash_call_that_leaves_a_group_running_is_recorded() -> None:
    command = "(sleep 30 >/dev/null 2>&1 &)"
    session = new_session("start it")
    fake = FakeProvider([tool_reply("bash", {"command": command})])
    await step(session, fake, approve_all, Policy())
    groups = session.process_groups
    try:
        assert [g["command"] for g in groups] == [command]
        assert group_alive(groups[0]["pgid"])
    finally:
        for group in groups:
            stop_group(group["pgid"])


async def test_a_bash_call_that_leaves_nothing_records_nothing() -> None:
    session = new_session("go")
    fake = FakeProvider([tool_reply("bash", {"command": "true"})])
    await step(session, fake, approve_all, Policy())
    assert session.process_groups == []


@pytest.mark.parametrize("streaming", [False, True])
async def test_turn_cap_warns_and_gets_one_tools_disabled_summary(
    streaming: bool,
) -> None:
    from fake_provider import StreamingProvider
    from nare.session import reopen

    session = new_session("keep trying")
    factory = StreamingProvider if streaming else FakeProvider
    fake = factory(
        [
            *[tool_reply("read", {"path": "/missing"}) for _ in range(6)],
            text_reply("Read failed; nothing changed. Continue to retry."),
        ]
    )
    events = [e async for e in run(session, transport=fake, max_turns=6)]
    assert len(fake.calls) == 7
    assert "turns left" not in str(fake.calls[0][0])
    for index, remaining in enumerate(range(5, 0, -1), 1):
        assert f"{remaining} turns left: wrap up and summarise." in str(
            fake.calls[index][0][-1]
        )
    # The summary keeps the turn's tools and forbids calls with tool_choice
    # none (a changed tool set is rejected on signed thinking).
    assert fake.calls[-1][1] == fake.calls[-2][1] != []
    assert fake.choices == [None] * 6 + ["none"]
    assert "summar" in str(fake.calls[-1][0][-1]).lower()
    assert session.messages[-1].content[0]["text"].startswith("Read failed")
    assert any(e.type == "output" and "Read failed" in e.text for e in events)
    assert any("5 turns left" in e.text for e in events)
    assert session.turns == 7
    assert session.status == "error"
    assert session.stop_reason == "max_turns"
    assert (
        session.error
        == "Turn limit reached (6 per run). Type `continue` for up to 6 more."
    )
    reopen(session, "continue")
    await drain(session, FakeProvider([text_reply("done")]), max_turns=6)
    assert loads(dumps(session)).status == "done"


async def test_summary_cannot_execute_a_tool_even_if_model_calls_one(
    tmp_path: Path,
) -> None:
    target = tmp_path / "must-not-exist"
    fake = FakeProvider(
        [
            tool_reply("read", {"path": "/missing"}),
            tool_reply("write", {"path": str(target), "content": "bad"}),
        ]
    )
    session = new_session("go")
    await drain(session, fake, max_turns=1)
    assert not target.exists()
    assert len(fake.calls) == 2
    assert session.stop_reason == "max_turns"
    assert session.messages[-1].content[0]["is_error"] is True


async def test_summary_failure_keeps_max_turns_reason() -> None:
    session = new_session("go")
    fake = FakeProvider([tool_reply("read", {"path": "/missing"})])
    await drain(session, fake, max_turns=1)
    assert session.stop_reason == "max_turns"
    assert "continue" in (session.error or "")
