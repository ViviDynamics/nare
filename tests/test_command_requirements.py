"""Opt-in command checks only count real dispatches in the current invocation."""

from __future__ import annotations

import json
from dataclasses import replace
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
from nare import Policy, new_session, run
from nare.cli import main
from nare.session import Session, Usage, dumps, loads, reopen
from nare.transport import Reply

SERIES = (
    "Run echo item N for each N from 1 through 2, one at a time. "
    "Read both results before writing. Record the matching lines."
)
FIRST = "First, run exactly 'echo ready'."
WRITE = ("write", {"path": "answer", "content": "ok"})


async def drive(
    root: Path,
    task: str | Session,
    replies: list[Reply],
    *,
    stream: bool = False,
    **kw: Any,
) -> Session:
    s = new_session(task) if isinstance(task, str) else task
    provider = (StreamingProvider if stream else FakeProvider)(replies)
    policy = kw.pop("policy", Policy(root=root))
    events = [
        e
        async for e in run(
            s, transport=provider, policy=policy, require_commands=True, **kw
        )
    ]
    if s.status != "done":
        assert all(e.type != "output" for e in events)
    return s


def bash(command: str, **args: Any) -> Reply:
    return tool_reply("bash", dict(command=command, **args))


@pytest.mark.parametrize("stream", [True, False])
async def test_series_checked_before_approval_and_raw_results_preserved(
    tmp_path: Path, stream: bool
) -> None:
    approved = []

    def approve(name: str, args: dict[str, Any]) -> bool:
        approved.append(args.get("command", name))
        return True

    one = ("bash", {"command": "echo item 1"})
    two = ("bash", {"command": "echo item 2"})
    s = await drive(
        tmp_path,
        SERIES,
        [
            bash("touch side && echo item 1"),
            bash("echo item 1 | cat"),
            tool_reply(*two),
            calls_reply(one, two),
            tool_reply(*one),
            bash("echo item 2 > redirected"),
            calls_reply(two, WRITE),
            tool_reply(*two),
            tool_reply(*WRITE),
            text_reply("Saved"),
        ],
        stream=stream,
        approve=approve,
    )
    assert s.status == "done" and s.tool_calls == 3
    assert approved == ["echo item 1", "echo item 2", "write"]
    assert [p.name for p in tmp_path.iterdir()] == ["answer"]
    results = [m.content for m in s.messages if m.role == "user"]
    assert "echo item 2" in results[5][-1]["text"]
    assert results[8][0]["content"] == "exit 0\nitem 2"
    assert sum("labels" in b.get("text", "") for blocks in results for b in blocks) == 1


async def test_batch_can_run_separate_calls_but_not_combined_or_out_of_order(
    tmp_path: Path,
) -> None:
    task = "Run `touch part I` separately for each I from 0 to 2."
    cmds = [("bash", {"command": f"touch part {i}"}) for i in range(3)]
    s = await drive(
        tmp_path,
        task,
        [
            bash("touch setup"),
            calls_reply(cmds[0], cmds[2]),
            calls_reply(cmds[0], ("bash", {"command": "touch part 1 && touch side"})),
            calls_reply(*cmds),
            text_reply("done"),
        ],
    )
    assert s.status == "done" and s.tool_calls == 4
    assert {p.name for p in tmp_path.iterdir()} == {"setup", "part", "0", "1", "2"}


@pytest.mark.parametrize("stream", [True, False])
async def test_exact_command_timeout_is_counted_once(
    tmp_path: Path, stream: bool
) -> None:
    command = "echo once >> log; echo waiting; sleep 5"
    task = (
        f"Before changing anything, reproduce this by running exactly '{command}' "
        "with the bash tool's timeout argument set to 1 second."
    )
    s = await drive(
        tmp_path,
        task,
        [
            calls_reply(WRITE, ("bash", {"command": command, "timeout": 1})),
            bash(command + " | tail", timeout=1),
            bash(command, timeout=2),
            bash(command, timeout=1),
            bash("echo verified >> log"),
            text_reply("investigated"),
        ],
        stream=stream,
    )
    assert s.status == "done" and s.tool_calls == 2
    assert "Partial stdout:\nwaiting" in s.messages[8].content[0]["content"]
    assert (tmp_path / "log").read_text() == "once\nverified\n"
    assert not (tmp_path / "answer").exists()


async def test_denial_does_not_release_following_actions_or_accept_schema(
    tmp_path: Path,
) -> None:
    s = await drive(
        tmp_path,
        FIRST,
        [
            calls_reply(("bash", {"command": "echo ready"}), WRITE),
            text_reply('{"ok":true}'),
            text_reply('{"ok":true}'),
        ],
        policy=Policy(root=tmp_path, bash_deny=frozenset({"echo ready"})),
        schema={"type": "object"},
    )
    assert s.status == "error" and s.stop_reason == "commands_required"
    assert s.output is None and s.schema_corrections == 1
    assert not (tmp_path / "answer").exists()


async def test_nonzero_exit_counts_and_early_answer_gets_one_repair(
    tmp_path: Path,
) -> None:
    s = await drive(
        tmp_path,
        "Run exactly 'exit 124'.",
        [text_reply("done"), bash("exit 124"), text_reply("Reported")],
    )
    assert s.status == "done" and s.tool_calls == 1 and s.schema_corrections == 1
    assert s.schema_correction_log[0]["kind"] == "commands"


async def test_resume_needs_new_caller_request_and_clears_old_output(
    tmp_path: Path,
) -> None:
    s = new_session(FIRST)
    s.output = {"old": True}
    raw = json.loads(dumps(s))
    assert "request" not in raw
    raw["request"] = FIRST
    loaded = loads(json.dumps(raw))
    reopen(loaded)
    with pytest.raises(ValueError, match="require-commands"):
        await drive(tmp_path, loaded, [])
    reopen(loaded, "Run exactly 'echo other'.")
    s = await drive(
        tmp_path, loaded, [text_reply("early"), text_reply("done")], max_corrections=1
    )
    assert s.stop_reason == "commands_required" and s.output is None


def test_cli_unchanged_by_default_and_opt_in_holds_completion(
    tmp_path: Path, capsys: Any
) -> None:
    args = [
        "run",
        FIRST,
        "--yes",
        "--jsonl",
        "--tools",
        "bash",
        "--root",
        str(tmp_path),
    ]
    assert main(args, transport=FakeProvider([text_reply("done")])) == 0
    capsys.readouterr()
    assert (
        main(
            [*args, "--require-commands", "--max-corrections", "1"],
            transport=FakeProvider([text_reply("early"), text_reply("done")]),
        )
        != 0
    )
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["stop_reason"] == "commands_required"
    assert all(e["type"] != "output" for e in events)


@pytest.mark.parametrize(
    "task",
    [
        "Never run exactly 'touch forbidden'.",
        "For example, run exactly 'touch optional'.",
        "Run exactly 'touch x' if needed.",
        "Run exactly 'touch a'. Run exactly 'touch b'.",
        "Explain how to run echo N separately for each N from 1 through 2.",
        "Run echo N separately for each K from 1 through 2.",
        "Run echo N for each N from 1 through 2.",
        "Run echo N separately for each N from 3 through 2.",
        SERIES + SERIES,
    ],
)
async def test_unsupported_requests_fail_before_model_call(
    tmp_path: Path, task: str
) -> None:
    with pytest.raises(ValueError, match="require-commands"):
        await drive(tmp_path, task, [])


@pytest.mark.parametrize("stream", [False, True])
async def test_separate_series_stops_when_middle_call_denied(
    tmp_path: Path, stream: bool
) -> None:
    def approve(name: str, args: dict[str, Any]) -> bool:
        return args.get("command") != "touch part 1"

    s = await drive(
        tmp_path,
        "Run touch part N separately for each N from 0 to 2.",
        [
            calls_reply(*[("bash", {"command": f"touch part {n}"}) for n in range(3)]),
            text_reply("done"),
            text_reply("done"),
        ],
        stream=stream,
        approve=approve,
    )
    assert s.stop_reason == "commands_required"
    assert {p.name for p in tmp_path.iterdir()} == {"part", "0"}


async def test_denied_step_is_still_required_before_writes(tmp_path: Path) -> None:
    s = await drive(
        tmp_path,
        SERIES,
        [
            bash("echo item 1"),
            bash("echo item 2"),
            tool_reply(*WRITE),
            text_reply("done"),
            text_reply("done"),
        ],
        policy=Policy(root=tmp_path, bash_deny=frozenset({"echo item 2"})),
    )
    assert s.stop_reason == "commands_required"
    assert not (tmp_path / "answer").exists()


async def test_exact_unordered_allows_setup_but_refuses_a_wrapper(
    tmp_path: Path,
) -> None:
    s = await drive(
        tmp_path,
        "Run exactly 'echo ready | cat'.",
        [
            bash("touch setup"),
            bash("timeout 5 echo ready > stray"),
            bash("echo ready | cat"),
            text_reply("done"),
        ],
    )
    assert s.status == "done" and s.tool_calls == 2
    assert {p.name for p in tmp_path.iterdir()} == {"setup"}


async def test_cut_off_turn_does_not_count(tmp_path: Path) -> None:
    reply = tool_reply("bash", {"command": "echo ready"}, stop_reason="max_tokens")
    s = await drive(
        tmp_path, FIRST, [reply, text_reply("done"), text_reply("done")], max_cutoffs=1
    )
    assert s.stop_reason == "commands_required" and s.tool_calls == 0


async def test_check_shares_read_budget_and_withholds_unchecked_output(
    tmp_path: Path,
) -> None:
    (tmp_path / "data").write_text("value")
    s = await drive(
        tmp_path,
        FIRST,
        [text_reply("{}"), bash("echo ready"), text_reply("{}")],
        schema={"type": "object"},
        require_read=["data"],
    )
    assert s.stop_reason == "reads_required" and s.schema_corrections == 1
    assert s.output is None


def test_cli_rejects_missing_tool_and_bad_prompt_before_start(capsys: Any) -> None:
    for tools, task in [("read", FIRST), ("bash", "No instruction here.")]:
        assert (
            main(
                ["run", task, "--yes", "--tools", tools, "--require-commands"],
                transport=FakeProvider([]),
            )
            == 2
        )
        assert "--require-commands" in capsys.readouterr().err


def test_extra_stdin_cannot_impose_a_command(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr("nare.person.stdin_piped", lambda: True)
    monkeypatch.setattr("nare.person.read_optional_stdin", lambda: FIRST)
    assert (
        main(
            ["-p", "Read the input.", "--require-commands", "--yes"],
            transport=FakeProvider([]),
        )
        == 2
    )
    assert "--require-commands" in capsys.readouterr().err


@pytest.mark.parametrize(
    "task",
    [
        "Run exactly 'echo x' for each x from 1 to 2.",
        "Run exactly 'echo first'. Run exactly 'echo next'. " + SERIES,
        "Run exactly 'echo x' with a timeout of 0 seconds.",
        "Run exactly 'echo x' with a timeout of 1.5 seconds.",
        "Run exactly 'echo x' with a timeout of 3 seconds if needed.",
    ],
)
async def test_ambiguous_or_invalid_requirements_never_silently_downgrade(
    tmp_path: Path, task: str
) -> None:
    with pytest.raises(ValueError, match="require-commands"):
        await drive(tmp_path, task, [])


@pytest.mark.parametrize("stream", [False, True])
async def test_numbered_results_keep_edges_inside_tool_blocks_when_elided(
    tmp_path: Path, stream: bool
) -> None:
    (tmp_path / "log.py").write_text(
        "import sys\nn = sys.argv[1]\nprint('FIRST-' + n)\n"
        "print('API_KEY=syntheticfixture987654321')\n"
        "print('x' * 4900)\nprint('LAST-' + n)\n"
    )
    task = (
        "Run python3 log.py N for each N from 1 through 6, one at a time. "
        "Read all results before writing."
    )
    # Reused tool IDs must not turn unrelated output into a selected result.
    (tmp_path / "other.py").write_bytes((tmp_path / "log.py").read_bytes())
    steps = [
        bash("python3 other.py setup"),
        *[bash(f"python3 log.py {i}") for i in range(1, 7)],
    ]
    s = await drive(
        tmp_path,
        task,
        [*[replace(step, usage=Usage()) for step in steps], text_reply("Saved")],
        stream=stream,
        context_window=5500,
    )
    assert s.status == "done"
    results = [
        b["content"]
        for m in s.messages
        for b in m.content
        if b["type"] == "tool_result"
    ]
    assert results[0].startswith("[elided by nare:") and "LAST-setup" not in results[0]
    assert results[1].startswith("[elided by nare:")
    assert "syntheticfixture" not in results[1]
    assert len(results[1]) < 512
    for i, text in enumerate(results[1:], 1):
        assert f"FIRST-{i}" in text and f"LAST-{i}" in text
    assert all("LAST-" not in b.get("text", "") for m in s.messages for b in m.content)
