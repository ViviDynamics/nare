"""Independent recovery, lack of progress, file integrity, and paged output."""

from __future__ import annotations

import json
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
from nare import Policy, Reply, Session, Tool, dumps, loads, new_session, run
from nare.cli import main
from nare.loop import budget_record
from nare.session import reopen


async def play(
    root: Path,
    *replies: Reply,
    session: Session | None = None,
    streaming: bool = False,
    policy: Policy | None = None,
    **options: Any,
) -> Session:
    s = session or new_session("Check the evidence and report.")
    provider = (StreamingProvider if streaming else FakeProvider)(list(replies))
    async for _ in run(
        s, transport=provider, policy=policy or Policy(root=root), **options
    ):
        pass
    return s


def results(s: Session) -> list[dict[str, Any]]:
    return [b for m in s.messages for b in m.content if b["type"] == "tool_result"]


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
async def test_different_corrections_do_not_starve_each_other(
    tmp_path: Path, streaming: bool, reverse: bool
) -> None:
    bad = ["", "{"]
    if reverse:
        bad.reverse()
    args: dict[str, Any] = dict(schema={"type": "integer"}, require_answer=True)
    replies = [text_reply(x) for x in [*bad, "42"]]
    shared = await play(tmp_path, *replies, streaming=streaming, **args)
    assert shared.status == "error" and shared.turns == 2
    s = await play(
        tmp_path, *replies, streaming=streaming, separate_corrections=True, **args
    )
    assert s.status == "done" and s.output == 42
    assert s.schema_corrections == 2
    assert budget_record(s, max_corrections=1)["corrections_by_kind"] == {
        "answer": 1,
        "schema": 1,
    }
    reopen(s, "Again")
    assert not s.schema_correction_log
    assert "corrections_by_kind" not in budget_record(s, max_corrections=1)


@pytest.mark.parametrize("bad", ["", "{"])
async def test_same_kind_is_still_bounded(tmp_path: Path, bad: str) -> None:
    s = await play(
        tmp_path,
        text_reply(bad),
        text_reply(bad),
        text_reply("42"),
        schema={"type": "integer"},
        require_answer=True,
        separate_corrections=True,
    )
    assert s.turns == 2 and s.status == "error" and s.schema_corrections == 1


@pytest.mark.parametrize(
    "tool,args",
    [
        ("bash", {"command": "echo $$ && exit 1"}),
        ("edit", {"path": "a", "old": "abc", "new": "abc"}),
        ("write", {"path": "a", "content": "abc"}),
        ("read", {"path": "a"}),
        ("read", {"path": "missing"}),
    ],
)
async def test_repeats_ignore_chatter_and_skip_later_calls(
    tmp_path: Path, tool: str, args: dict[str, Any]
) -> None:
    (tmp_path / "a").write_text("abc")
    first = tool_reply(tool, args, call_id="changed")
    first.content.insert(0, {"type": "text", "text": "Trying again!"})
    last = calls_reply((tool, args), ("write", {"path": "late", "content": "bad"}))
    s = await play(tmp_path, first, last, text_reply("no"), max_tool_repeats=2)
    assert (s.status, s.stop_reason, s.tool_calls) == ("error", "tool_repetition", 2)
    assert len(results(s)) == 3 and results(s)[-1]["is_error"]
    assert not (tmp_path / "late").exists()
    assert loads(dumps(s)).stop_reason == s.stop_reason


async def test_progress_resets_counts_and_read_ranges_are_distinct(
    tmp_path: Path,
) -> None:
    (tmp_path / "a").write_text("abc\ndef")
    read = tool_reply("read", {"path": "a", "limit": 1})
    page = tool_reply("read", {"path": "a", "limit": 1, "offset": 1})
    edit = tool_reply("edit", {"path": "a", "old": "abc", "new": "xyz"})
    fail = tool_reply("bash", {"command": "exit 1"})
    s = await play(
        tmp_path,
        read,
        page,
        fail,
        edit,
        fail,
        read,
        text_reply("ok"),
        max_tool_repeats=2,
    )
    assert s.status == "done" and s.tool_calls == 6


async def test_interleaved_reads_still_stop(tmp_path: Path) -> None:
    for p in ["a", "b"]:
        (tmp_path / p).write_text(p)
    s = await play(
        tmp_path, *(tool_reply("read", {"path": p}) for p in "abab"), max_tool_repeats=2
    )
    assert s.stop_reason == "tool_repetition" and s.tool_calls == 3


@pytest.mark.parametrize("bad", [0, 1, True, 2.1])
async def test_repeat_threshold_is_checked(tmp_path: Path, bad: Any) -> None:
    with pytest.raises(ValueError, match="max_tool_repeats"):
        await play(tmp_path, max_tool_repeats=bad)


async def test_test_report_is_based_on_contents_including_shell(tmp_path: Path) -> None:
    (tmp_path / "test_old.py").write_text("old")
    (tmp_path / "fee.spec.ts").write_text("old")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "keep.yml").write_text("same")
    s = await play(
        tmp_path,
        tool_reply(
            "bash",
            {
                "command": "rm test_old.py; echo ok > tests/fixture.yml; "
                "echo same > fee.spec.ts"
            },
        ),
        tool_reply("write", {"path": "app.py", "content": "irrelevant"}),
        text_reply("ok"),
        report_test_changes=True,
    )
    assert s.status == "done"
    assert s.test_changes == [
        {"path": "fee.spec.ts", "change": "modified", "tool_use_ids": ["call_1"]},
        {"path": "test_old.py", "change": "deleted", "tool_use_ids": ["call_1"]},
        {"path": "tests/fixture.yml", "change": "created", "tool_use_ids": ["call_1"]},
    ]
    assert loads(dumps(s)).test_changes == s.test_changes
    reopen(s, "next")
    assert s.test_changes is None


async def test_protection_denies_real_and_aliased_targets_and_extra_roots(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    extra = tmp_path / "other"
    extra.mkdir()
    spec = root / "a.spec.ts"
    spec.write_text("original")
    (root / "alias.ts").symlink_to(spec)
    paths = ["a.spec.ts", "alias.ts", "spec/new.dat", str(extra / "test_new.py")]
    s = await play(
        root,
        *(tool_reply("write", {"path": p, "content": "bad"}) for p in paths),
        tool_reply("write", {"path": "app.ts", "content": "good"}),
        text_reply("done"),
        policy=Policy(root=root, extra_roots=(extra,)),
        protect_tests=True,
    )
    assert spec.read_text() == "original" and not (extra / "test_new.py").exists()
    assert (
        s.status == "done"
        and s.test_changes == []
        and (root / "app.ts").read_text() == "good"
    )
    assert all(r["is_error"] for r in results(s)[:-1])


async def test_indirect_change_fails_before_followup(tmp_path: Path) -> None:
    s = await play(
        tmp_path,
        calls_reply(
            ("bash", {"command": "echo new > test_app.py"}),
            ("write", {"path": "late", "content": "bad"}),
        ),
        text_reply("ok"),
        protect_tests=True,
    )
    assert s.stop_reason == "test_changes" and s.status == "error" and s.output is None
    assert s.test_changes == [
        {"path": "test_app.py", "change": "created", "tool_use_ids": ["call_1"]}
    ]
    assert not (tmp_path / "late").exists()


async def test_without_opt_in_no_tracking(tmp_path: Path) -> None:
    call = tool_reply("read", {"path": "missing"})
    s = await play(tmp_path, call, call, call, text_reply("ok"))
    assert s.status == "done"
    for key in ("tool_outputs", "test_changes", "separate_corrections"):
        assert key not in json.loads(dumps(s))


async def test_saved_output_survives_resume_but_is_not_file_evidence(
    tmp_path: Path,
) -> None:
    secret = "sk-" + "x" * 32
    text = "line\n" * 5000 + "the needle " + secret + "\n" + "tail\n" * 5000
    log = Tool("log", "fetch", {"type": "object", "properties": {}}, lambda _: text)
    s = await play(
        tmp_path,
        tool_reply("log", {}),
        text_reply("ok"),
        tools=[log],
        mcp_allow_all=True,
        save_tool_output=True,
    )
    [ref] = list(s.tool_outputs)
    r = results(s)[0]["content"]
    assert ref in r and "needle" not in r and len(r) <= 30000
    assert secret not in dumps(s) and secret not in s.tool_outputs[ref]
    restored = loads(dumps(s))
    reopen(restored, "find the needle")
    read = tool_reply("read", {"path": ref, "offset": 5000, "limit": 1})
    search = tool_reply("search", {"path": ref, "pattern": "needle"})
    s = await play(
        tmp_path,
        read,
        search,
        text_reply("ok"),
        session=restored,
        require_decision=True,
        save_tool_output=True,
    )
    assert s.status == "done" and not s.evidence
    assert all("the needle" in r["content"] for r in results(s)[-2:])
    foreign = await play(tmp_path, read, text_reply("ok"), save_tool_output=True)
    assert results(foreign)[0]["is_error"]


async def test_bash_result_combines_streams_and_pages_a_single_long_line(
    tmp_path: Path,
) -> None:
    command = """awk 'BEGIN {for(i=0;i<42000;i++) printf "a"; print "NEEDLE"}'"""
    command += "; echo stderr >&2"
    s = await play(
        tmp_path,
        tool_reply("bash", {"command": command}),
        text_reply("ok"),
        save_tool_output=True,
    )
    [ref] = list(s.tool_outputs)
    assert "stderr" in s.tool_outputs[ref] and ref in results(s)[0]["content"]
    reopen(s, "read it")
    s = await play(
        tmp_path,
        tool_reply("read", {"path": ref, "offset": 20, "limit": 3}),
        text_reply("ok"),
        session=s,
        save_tool_output=True,
    )
    assert "NEEDLE" in results(s)[-1]["content"]


def test_cli_report_and_limits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = [
        "run",
        "--yes",
        "--root",
        str(tmp_path),
        "--jsonl",
        "--report-test-changes",
        "--max-tool-repeats",
        "2",
        "--save-tool-output",
        "--separate-corrections",
        "go",
    ]
    code = main(args, transport=FakeProvider([text_reply("ok")]))
    assert code == 0
    data = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert data["test_changes"] == []
    assert (
        main(
            ["run", "--yes", "--max-tool-repeats", "1", "go"],
            transport=FakeProvider([]),
        )
        == 2
    )


async def test_custom_specs_and_direct_attribution(tmp_path: Path) -> None:
    path = "acceptance/pricing.golden"
    write = tool_reply("write", {"path": path, "content": "one"}, call_id="initial")
    edit = tool_reply(
        "edit", {"path": path, "old": "one", "new": "two"}, call_id="revision"
    )
    patterns = ["acceptance/*.golden"]
    denied = await play(
        tmp_path, write, text_reply("ok"), protect_tests=True, test_patterns=patterns
    )
    assert denied.test_changes == [] and not (tmp_path / path).exists()
    allowed = await play(
        tmp_path, write, edit, text_reply("ok"), test_patterns=patterns
    )
    expected = [
        {"path": path, "change": "created", "tool_use_ids": ["initial", "revision"]}
    ]
    assert allowed.test_changes == expected
    assert loads(dumps(allowed)).test_changes == expected


async def test_protection_catches_new_symlinks_without_following_them(
    tmp_path: Path,
) -> None:
    s = await play(
        tmp_path,
        tool_reply("bash", {"command": "ln -s /no/such/file test_alias.py"}),
        text_reply("done"),
        protect_tests=True,
    )
    assert s.stop_reason == "test_changes" and s.test_changes
    assert s.test_changes[0]["path"] == "test_alias.py"


async def test_output_storage_cap_and_retrieval_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("nare.tools.MAX_SAVED_CHARS", 40_000)
    chunks = iter(["a" * 32_000, "b" * 33_000])
    log = Tool(
        "fetch", "fetch", {"type": "object", "properties": {}}, lambda _: next(chunks)
    )
    call = tool_reply("fetch", {})
    s = await play(
        tmp_path,
        call,
        call,
        text_reply("ok"),
        tools=[log],
        mcp_allow_all=True,
        save_tool_output=True,
    )
    [ref] = list(s.tool_outputs)
    assert "storage full" in results(s)[-1]["content"]
    reopen(s, "read it")
    s = await play(
        tmp_path,
        tool_reply("read", {"path": ref}),
        text_reply("ok"),
        session=s,
        policy=Policy(root=tmp_path, tools=frozenset()),
        save_tool_output=True,
    )
    assert results(s)[-1]["is_error"] and "aaaa" not in results(s)[-1]["content"]


async def test_search_in_saved_output_resumes_with_cursor(tmp_path: Path) -> None:
    import re

    ref = "nare-output:example"
    session = new_session("Retrieve")
    session.tool_outputs = {ref: "MATCH 1\nMATCH 2\n"}
    args = {"path": ref, "pattern": "MATCH", "limit": 1}
    await play(
        tmp_path,
        tool_reply("search", args),
        text_reply("ok"),
        session=session,
        save_tool_output=True,
    )
    page = results(session)[-1]["content"]
    assert "MATCH 1" in page and "MATCH 2" not in page
    [cursor] = re.findall('cursor "([^"]+)"', page)
    reopen(session, "next")
    await play(
        tmp_path,
        tool_reply("search", {**args, "cursor": cursor}),
        text_reply("ok"),
        session=session,
        save_tool_output=True,
    )
    assert "MATCH 2" in results(session)[-1]["content"]
