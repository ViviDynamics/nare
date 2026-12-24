"""One-time tool output during context elision."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from fake_provider import FakeProvider, StreamingProvider, text_reply, tool_reply
from nare import Tool, Usage, new_session, run
from nare.compact import PREFIX, compact, estimate
from nare.session import Session, dumps, loads
from test_compact import read_turns


def feed(turns: int = 3) -> Session:
    s = new_session("Check the feed")
    s.messages.extend(read_turns(1, turns))
    for m in s.messages[1::2]:
        m.content[0]["name"] = "next_page"
    return s


def page(n: int) -> str:
    return (
        f"batch {n}\n"
        + "2026-08-01T09:00:00Z progress ready\n" * 140
        + "2026-08-01T09:01:00Z alert queue full\n"
        + "2026-08-01T09:01:05Z token API_KEY=secretfixture987654321\n"
        + "2026-08-01T09:01:10Z notice check inbox\n"
        + "2026-08-01T09:02:00Z progress pending\n" * 140
        + f"receipt {n}"
    )


@pytest.mark.parametrize("stream", [False, True])
async def test_single_use_result_survives_in_the_original_tool_block(
    stream: bool,
) -> None:
    seen = []

    def fetch(args: dict[str, int]) -> str:
        seen.append(args["n"])
        return page(args["n"])

    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    tool = Tool("next_page", "Fetch one page", schema, fetch)
    replies = [
        replace(tool_reply(tool.name, {"n": n}), usage=Usage()) for n in range(3)
    ]
    fake = (StreamingProvider if stream else FakeProvider)([*replies, text_reply("ok")])
    s = new_session("Read the feed")
    events = [
        event
        async for event in run(s, transport=fake, tools=[tool], context_window=8000)
    ]
    assert s.status == "done" and seen == [0, 1, 2]
    assert any("compaction" in e.detail for e in events)
    block = fake.calls[-1][0][2].content[0]
    assert block == loads(dumps(s)).messages[2].content[0]
    assert block["tool_use_id"] == "call_1" and block["type"] == "tool_result"
    text = block["content"]
    assert text.startswith(PREFIX) and len(text) < 1200
    assert "batch 0" in text and "receipt 0" in text
    assert text.index("alert queue full") < text.index("notice check inbox")
    assert "[redacted]" in text and "secretfixture" not in text
    assert "Rerun" not in text
    assert all(
        "queue full" not in b.get("text", "") for m in s.messages for b in m.content
    )
    assert s.messages[4].content[0]["content"] == page(1)


@pytest.mark.parametrize("name", ["feed__fetch", "mcp_call"])
def test_redact_before_cutting_a_secret_that_spans_the_excerpt_boundary(
    name: str,
) -> None:
    s = feed()
    s.messages[1].content[0]["name"] = name
    s.messages[2].content[0]["content"] = (
        "first\n" + "x" * 5000 + "\nsk-ant-" + "AbCd1234" * 1300
    )
    report = compact(s, 4000)
    assert report and report.elided == 1
    text = s.messages[2].content[0]["content"]
    assert "first" in text and "[redacted]" in text and "AbCd" not in text


def test_reused_ids_do_not_turn_an_ask_or_shell_call_into_a_page() -> None:
    s = feed(5)
    for m in s.messages[1::2]:
        m.content[0]["id"] = "same"
    for m in s.messages[2::2]:
        m.content[0]["tool_use_id"] = "same"
    s.messages[1].content[0]["name"] = "ask"
    s.messages[3].content[0]["name"] = "bash"
    report = compact(s, 4700)
    assert report and report.elided == 2
    assert s.messages[2].content[0]["content"] == "x" * 4000
    assert "Rerun the tool" in s.messages[4].content[0]["content"]
    assert "xxxx" in s.messages[6].content[0]["content"]


def test_long_pages_give_way_before_short_receipts() -> None:
    s = feed(4)
    receipt = "The cursor is valid for one minute. " + "x" * 170
    s.messages[2].content[0]["content"] = receipt
    s.messages[4].content[0]["content"] = page(1)
    report = compact(s, 5000)
    assert report and report.elided == 1
    assert s.messages[2].content[0]["content"] == receipt
    assert "receipt 1" in s.messages[4].content[0]["content"]


def test_numbered_command_gets_first_use_of_limited_space() -> None:
    s = feed(4)
    s.messages[1].content[0]["name"] = "bash"
    command = s.messages[2].content[0]
    command["content"] = "first" + "x" * 4000 + "last"
    result = s.messages[4].content[0]
    result["content"] = page(2)
    # The unabridged last two results nearly fill this window. Either
    # excerpt fits on its own, but keeping both would spend the reserve.
    report = compact(s, 2500, command_results=[command])
    assert report and report.elided == 2 and report.after < 2500
    assert command["content"].endswith("last")
    assert result["content"].endswith("Output omitted.]")


def test_failures_and_deferred_tool_definitions_are_not_page_excerpts() -> None:
    s = feed(5)
    s.messages[1].content[0]["name"] = "mcp_load"
    s.messages[3].content[0]["name"] = "mcp_search"
    s.messages[6].content[0]["is_error"] = True
    report = compact(s, 5000)
    assert report and report.elided == 2
    for i in (2, 4):
        assert "Rerun the tool" in s.messages[i].content[0]["content"]
    assert s.messages[6].content[0]["content"] == "x" * 4000


def test_receipts_alone_cannot_force_an_avoidable_context_stop() -> None:
    s = feed(12)
    for m in s.messages[2::2]:
        m.content[0]["content"] = "receipt " + "k" * 180
    window = int(estimate(s)) - 100
    report = compact(s, window)
    assert report and report.after == estimate(s) < window
    assert "Rerun" not in s.messages[2].content[0]["content"]


def test_json_budget_survives_repeated_elision_and_a_smaller_window() -> None:
    s = feed(12)
    for m in s.messages[2::2]:
        m.content[0]["content"] = "🐍" * 100 + "z" * 4000 + "🐍" * 100
    report = compact(s, 16000)
    assert report and report.after == estimate(s)
    s = loads(dumps(s))
    again = compact(s, 9800)
    assert again and again.after == estimate(s)
    texts = [m.content[0]["content"] for m in s.messages[2::2]]
    previews = [t for t in texts if t.startswith(PREFIX) and "🐍" in t]
    assert previews and sum(len(json.dumps(t)) for t in previews) <= 8192
    assert all("Rerun" not in t for t in texts)

    # An earlier excerpt must still be expendable after saving and loading.
    compact(s, 4350)
    assert estimate(s) < 4350
    assert all("🐍" not in m.content[0]["content"] for m in s.messages[2:-4:2])
