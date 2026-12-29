"""What a caller tool learns about its call, and how a stopped one ends (#420).

A tool that asks for a context can match nare's ids, see how long it has, and
notice that nare stopped waiting. Stopping is cooperative, so a call that was
stopped is always reported as one that may have had an effect.
"""

from __future__ import annotations

import asyncio
import gc
import math
import threading
import time
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from fake_provider import FakeProvider, StreamingProvider, calls_reply, text_reply
from nare import CallContext, Event, Policy, Tool, new_session, run, step
from nare.session import Session, dumps, loads, reopen
from nare.transport import Transport
from test_check_calls import results, well_formed, with_ids

SCHEMA = {"type": "object", "properties": {"title": {"type": "string"}}}
POLICY = Policy(tools=frozenset({"draw"}), pending=frozenset({"draw"}))
CHART = {"title": "Sales"}
LIMIT = 0.05
UNKNOWN = "it may still be running and may have had an effect"
TIMED_OUT = f"timed out after 0.05 seconds; {UNKNOWN}"
CANCELLED = f"cancelled while it was running; {UNKNOWN}"

rails = pytest.mark.parametrize("rail", [FakeProvider, StreamingProvider])


def draw_tool(call: Any, **options: Any) -> Tool:
    options.setdefault("context", True)
    return Tool("draw", "Draw one chart.", SCHEMA, call, **options)


async def collect(
    session: Session, transport: Transport, tool: Tool, **options: Any
) -> list[Event]:
    return [
        event
        async for event in run(
            session, transport=transport, policy=POLICY, tools=[tool], **options
        )
    ]


def outcomes(events: list[Event]) -> list[str]:
    return [
        e.detail["tool_result"]["outcome"]["kind"]
        for e in events
        if "tool_result" in e.detail
    ]


async def until(flag: threading.Event) -> None:
    for _ in range(500):
        if flag.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the tool never got there")


async def resumes(session: Session) -> None:
    session.events.clear()
    resumed = loads(dumps(session))
    reopen(resumed, "carry on")
    await collect(resumed, FakeProvider([text_reply("fine")]), draw_tool(print))
    assert resumed.status == "done"
    assert well_formed(resumed)


class Function:
    """A tool function that waits, in each of the ways one can meet a stop."""

    def __init__(self, kind: str) -> None:
        self.started = threading.Event()
        self.saw_stop = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.call: Callable[..., Any] = getattr(self, kind)

    async def coroutine_stops(self, args: Any, context: CallContext) -> str:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if context.cancelled:
                self.saw_stop.set()
            raise
        finally:
            await asyncio.sleep(0)
            self.finished.set()
        return "late"

    def thread_stops(self, args: Any, context: CallContext) -> str:
        self.started.set()
        while not context.cancelled:
            time.sleep(0.001)
        self.saw_stop.set()
        self.finished.set()
        return "late"

    async def coroutine_ignores(self, args: Any, context: CallContext) -> str:
        self.started.set()
        while not self.release.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                continue
        self.finished.set()
        return "late"

    def thread_ignores(self, args: Any, context: CallContext) -> str:
        self.started.set()
        self.release.wait(10)
        self.finished.set()
        return "late"


stops = pytest.mark.parametrize("kind", ["coroutine_stops", "thread_stops"])
ignores = pytest.mark.parametrize("kind", ["coroutine_ignores", "thread_ignores"])


@pytest.fixture(autouse=True)
def short_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nare.caller_tools.CLEANUP_WAIT", 0.05)


@rails
@pytest.mark.parametrize("later", [False, True])
async def test_a_tool_that_asks_gets_its_context(
    rail: type[FakeProvider], later: bool
) -> None:
    seen: list[tuple[dict[str, Any], CallContext]] = []

    def sync(args: dict[str, Any], context: CallContext) -> str:
        assert not context.cancelled
        seen.append((args, context))
        return "drawn"

    async def coroutine(args: dict[str, Any], context: CallContext) -> str:
        return sync(args, context)

    session = new_session("draw both")
    fake = rail([calls_reply(("draw", CHART), ("draw", CHART)), text_reply("done")])
    events = await collect(session, fake, draw_tool(coroutine if later else sync))

    used = [e.tool_use_id for e in events if e.type == "tool_use"]
    assert [args for args, _ in seen] == [CHART, CHART]
    assert [context.call_id for _, context in seen] == used
    assert {context.session_id for _, context in seen} == {session.id}
    assert [context.deadline for _, context in seen] == [None, None]
    assert [r["content"] for r in results(session)] == ["drawn", "drawn"]
    assert outcomes(events) == ["ok", "ok"]


async def test_step_gives_the_context_too() -> None:
    seen: list[CallContext] = []
    session = new_session("draw it")
    tool = draw_tool(lambda args, context: seen.append(context))

    await step(
        session,
        FakeProvider([with_ids("c7")]),
        lambda name, args: True,
        POLICY,
        tools=[tool],
    )

    assert [(c.session_id, c.call_id) for c in seen] == [(session.id, "c7")]


@pytest.mark.parametrize("missing", ["", None])
async def test_a_lone_call_without_an_id_has_none_in_its_context(
    missing: str | None,
) -> None:
    seen: list[CallContext] = []
    session = new_session("draw it")
    fake = FakeProvider([with_ids(missing), text_reply("done")])

    await collect(session, fake, draw_tool(lambda args, c: seen.append(c)))

    assert session.status == "done"
    assert [context.call_id for context in seen] == [None]


async def test_a_context_is_read_only() -> None:
    context = CallContext(session_id="s", call_id="c")
    with pytest.raises(FrozenInstanceError):
        context.call_id = "other"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        context.cancelled = True  # type: ignore[misc]


async def test_a_context_changes_nothing_on_the_wire() -> None:
    offered = []
    for tool in (
        draw_tool(lambda args: "drawn", context=False),
        draw_tool(lambda args, context: "drawn", timeout=30),
    ):
        fake = FakeProvider([calls_reply(("draw", CHART)), text_reply("done")])
        session = new_session("draw it")
        await collect(session, fake, tool)
        offered.append((fake.calls[0][1], results(session)))
    assert offered[0] == offered[1]


@pytest.mark.parametrize(
    "options",
    [
        {"timeout": 0},
        {"timeout": -1},
        {"timeout": math.inf},
        {"timeout": math.nan},
        {"timeout": True},
        {"timeout": "5"},
        {"context": "yes"},
        {"context": False, "timeout": 5},
    ],
)
def test_a_bad_context_or_timeout_is_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="draw"):
        draw_tool(print, **options)


async def test_the_time_limit_starts_after_approval() -> None:
    seen: list[tuple[float, float]] = []

    async def approve(name: str, args: dict[str, Any]) -> bool:
        await asyncio.sleep(0.3)
        return True

    def draw(args: dict[str, Any], context: CallContext) -> str:
        assert context.deadline is not None
        seen.append((time.monotonic(), context.deadline))
        return "drawn"

    session = new_session("draw it")
    fake = FakeProvider([calls_reply(("draw", CHART)), text_reply("done")])
    before = time.monotonic()
    await collect(session, fake, draw_tool(draw, timeout=20), approve=approve)

    ((ran, deadline),) = seen
    assert before + 20.3 <= deadline + 0.01
    assert ran < deadline <= ran + 20
    assert results(session)[0]["content"] == "drawn"


@rails
@stops
async def test_a_function_sees_its_deadline_and_the_run_goes_on(
    rail: type[FakeProvider], kind: str
) -> None:
    function = Function(kind)
    session = new_session("draw it")
    fake = rail([calls_reply(("draw", CHART)), text_reply("done")])

    events = await collect(session, fake, draw_tool(function.call, timeout=LIMIT))

    await until(function.finished)
    assert function.saw_stop.is_set()
    assert session.status == "done"
    assert [(r["content"], r["is_error"]) for r in results(session)] == [
        (TIMED_OUT, True)
    ]
    assert outcomes(events) == ["timed_out"]


@ignores
async def test_a_late_result_after_the_deadline_is_dropped(kind: str) -> None:
    function = Function(kind)
    session = new_session("draw it")
    fake = FakeProvider([calls_reply(("draw", CHART)), text_reply("done")])

    events = await collect(session, fake, draw_tool(function.call, timeout=LIMIT))

    assert not function.finished.is_set()
    assert outcomes(events) == ["timed_out"]
    saved = dumps(session)
    function.release.set()
    await until(function.finished)
    await asyncio.sleep(0.02)
    assert dumps(session) == saved
    assert [r["content"] for r in results(session)] == [TIMED_OUT]
    assert session.events == []


async def test_a_coroutine_that_blocks_past_its_deadline_timed_out() -> None:
    seen: list[bool] = []

    async def block(args: dict[str, Any], context: CallContext) -> str:
        time.sleep(LIMIT * 2)
        seen.append(context.cancelled)
        return "late"

    session = new_session("draw it")
    fake = FakeProvider([calls_reply(("draw", CHART)), text_reply("done")])
    events = await collect(session, fake, draw_tool(block, timeout=LIMIT))

    assert seen == [True]
    assert [r["content"] for r in results(session)] == [TIMED_OUT]
    assert outcomes(events) == ["timed_out"]


@rails
@pytest.mark.parametrize(
    "kind",
    ["coroutine_stops", "thread_stops", "coroutine_ignores", "thread_ignores"],
)
async def test_cancelling_the_run_during_a_call(
    rail: type[FakeProvider], kind: str
) -> None:
    function = Function(kind)
    session = new_session("draw both")
    fake = rail([calls_reply(("draw", CHART), ("draw", CHART))])
    task = asyncio.create_task(
        collect(session, fake, draw_tool(function.call, timeout=30))
    )
    await until(function.started)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    # The second call never started, so nothing says it may have had an effect.
    assert [(r["content"], r["is_error"]) for r in results(session)] == [
        (CANCELLED, True),
        ("interrupted by the user", True),
    ]
    assert outcomes(session.events) == ["cancelled", "tool_error"]
    assert session.tool_calls == 1
    if kind == "coroutine_stops":
        assert function.finished.is_set()
    if kind.endswith("ignores"):
        assert not function.finished.is_set()
    saved = dumps(session)
    function.release.set()
    await until(function.finished)
    await asyncio.sleep(0.02)
    assert function.saw_stop.is_set() is kind.endswith("stops")
    assert dumps(session) == saved
    assert well_formed(session)
    await resumes(session)


@rails
async def test_cancelling_the_run_during_approval_runs_nothing(
    rail: type[FakeProvider],
) -> None:
    asked = threading.Event()
    ran: list[Any] = []

    async def approve(name: str, args: dict[str, Any]) -> bool:
        asked.set()
        await asyncio.Event().wait()
        return True

    session = new_session("draw it")
    fake = rail([calls_reply(("draw", CHART))])
    tool = draw_tool(lambda args, context: ran.append(args), timeout=30)
    task = asyncio.create_task(collect(session, fake, tool, approve=approve))
    await until(asked)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert ran == []
    assert [r["content"] for r in results(session)] == ["interrupted by the user"]
    assert outcomes(session.events) == ["tool_error"]
    await resumes(session)


async def test_cancelling_just_after_a_call_does_not_say_it_never_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checking = threading.Event()

    async def hang(*args: Any) -> None:
        checking.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("nare.loop.TestMonitor.check", hang)
    session = new_session("draw both")
    fake = FakeProvider([calls_reply(("draw", CHART), ("draw", CHART))])
    tool = draw_tool(lambda args, context: "drawn")
    policy = Policy(tools=POLICY.tools, pending=POLICY.pending, root=tmp_path)

    async def drain() -> None:
        async for _ in run(
            session,
            transport=fake,
            policy=policy,
            tools=[tool],
            report_test_changes=True,
        ):
            pass

    task = asyncio.create_task(drain())
    await until(checking)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert [r["content"] for r in results(session)] == [
        CANCELLED,
        "interrupted by the user",
    ]
    assert outcomes(session.events) == ["cancelled", "tool_error"]


async def test_a_tool_without_a_context_is_interrupted_as_before() -> None:
    started = threading.Event()

    async def hang(args: dict[str, Any]) -> str:
        started.set()
        await asyncio.Event().wait()
        return "late"

    session = new_session("draw it")
    fake = FakeProvider([calls_reply(("draw", CHART))])
    task = asyncio.create_task(collect(session, fake, draw_tool(hang, context=False)))
    await until(started)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert [r["content"] for r in results(session)] == ["interrupted by the user"]
    assert outcomes(session.events) == ["tool_error"]


@pytest.mark.parametrize("error", [TimeoutError("slow"), asyncio.CancelledError()])
async def test_a_function_that_stops_itself_failed(error: BaseException) -> None:
    async def fail(args: dict[str, Any], context: CallContext) -> str:
        raise error

    session = new_session("draw it")
    fake = FakeProvider([calls_reply(("draw", CHART)), text_reply("done")])
    events = await collect(session, fake, draw_tool(fail, timeout=30))

    assert session.status == "done"
    assert outcomes(events) == ["unexpected_error"]
    assert results(session)[0]["content"] == f"{type(error).__name__}: {error}"


@pytest.mark.parametrize("raises", [False, True])
async def test_the_context_stays_out_of_what_nare_records(raises: bool) -> None:
    seen: list[CallContext] = []

    def leak(args: dict[str, Any], context: CallContext) -> Any:
        seen.append(context)
        if raises:
            raise RuntimeError(context)
        return {"context": context}

    session = new_session("draw it")
    fake = FakeProvider([calls_reply(("draw", CHART)), text_reply("done")])
    events = await collect(session, fake, draw_tool(leak, timeout=30))

    recorded = results(session)[0]["content"] + "".join(map(repr, events))
    assert session.id not in recorded
    for text in (recorded, dumps(session)):
        assert str(seen[0].deadline) not in text
        assert "deadline" not in text
        assert "session_id=" not in text


async def test_a_late_failure_is_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    release = asyncio.Event()

    async def fail_late(args: dict[str, Any], context: CallContext) -> str:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        raise RuntimeError("record 7 belongs to a customer")

    session = new_session("draw it")
    fake = FakeProvider([calls_reply(("draw", CHART)), text_reply("done")])
    await collect(session, fake, draw_tool(fail_late, timeout=LIMIT))
    release.set()
    await asyncio.sleep(0.02)

    gc.collect()
    assert "customer" not in caplog.text


def test_contract_describes_the_call_context() -> None:
    from nare.contract import describe

    assert describe()["caller_tools"]["context"] == {
        "type": "nare.CallContext",
        "opt_in": "Tool.context",
        "time_limit": "Tool.timeout",
        "stopped_outcomes": ["timed_out", "cancelled"],
    }
