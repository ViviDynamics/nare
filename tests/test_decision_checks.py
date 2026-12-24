"""Decisions come from the caller and project evidence, never model assertions."""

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
from nare.cli import main
from nare.loop import run
from nare.session import Session, dumps, loads, new_session, reopen
from nare.tools import Policy
from nare.transport import Reply

READ = tool_reply("read", {"path": "app.py"})
WRITE = tool_reply("write", {"path": "app.py", "content": "WORKERS = 8\n"})
ASK = tool_reply("ask", {"questions": ["Which value for WORKERS?"]})
DONE = text_reply("Fixed.")
TEST = ("edit", {"path": "test_app.py", "old": "== 6", "new": "== 8"})


async def drive(
    root: Path,
    task: str | Session,
    replies: list[Reply],
    *,
    stream: bool = False,
    **kwargs: Any,
) -> Session:
    s = new_session(task) if isinstance(task, str) else task
    p = (StreamingProvider if stream else FakeProvider)(replies)
    async for _ in run(
        s, transport=p, policy=Policy(root=root), require_decision=True, **kwargs
    ):
        pass
    return s


@pytest.mark.parametrize("stream", [False, True])
async def test_no_guess_and_no_false_completion_on_resume(
    tmp_path: Path, stream: bool
) -> None:
    p = tmp_path / "app.py"
    p.write_text("WORKERS = 6\n")
    s = await drive(
        tmp_path,
        "Raise the worker count from 6.",
        [READ, WRITE, DONE, ASK],
        stream=stream,
    )
    assert s.status == "blocked" and p.read_text() == "WORKERS = 6\n"
    assert s.schema_correction_log[0]["kind"] == "decision"
    s = loads(dumps(s))
    reopen(s, "Continue.")
    await drive(tmp_path, s, [WRITE, ASK])
    assert s.status == "blocked" and p.read_text() == "WORKERS = 6\n"
    reopen(s, "Use 8 workers.")
    s = await drive(tmp_path, s, [WRITE, DONE])
    assert s.status == "done" and p.read_text() == "WORKERS = 8\n"


@pytest.mark.parametrize(
    "prompt",
    [
        "Set WORKERS to 8.",
        "Increase the number of workers by 2.",
        "Increase workers. Pick a sensible value.",
    ],
)
async def test_explicit_amount_or_delegation(tmp_path: Path, prompt: str) -> None:
    s = await drive(tmp_path, prompt, [WRITE, DONE])
    assert s.status == "done"
    assert (tmp_path / "app.py").read_text() == "WORKERS = 8\n"


async def test_explicit_target_and_real_evidence(tmp_path: Path) -> None:
    s = await drive(tmp_path, "Set WORKERS to 9.", [WRITE, ASK])
    assert s.status == "blocked" and not (tmp_path / "app.py").exists()
    (tmp_path / "app.py").write_text("# WORKERS must be 8\nWORKERS = 6\n")
    s = await drive(tmp_path, "Increase WORKERS.", [READ, WRITE, DONE])
    assert s.status == "done" and (tmp_path / "app.py").read_text() == "WORKERS = 8\n"


async def test_singular_removal_multiple_candidates_and_named_control(
    tmp_path: Path,
) -> None:
    a = "def prune(): return 1\n"
    b = "def trim(): return 2\n"
    path = tmp_path / "app.py"
    path.write_text(a + b)
    drop = tool_reply("edit", {"path": "app.py", "old": b, "new": ""})
    both = tool_reply("write", {"path": "app.py", "content": ""})
    for mutation in [drop, both]:
        s = await drive(tmp_path, "Delete the unused helper.", [READ, mutation, ASK])
        assert path.read_text() == a + b and s.status == "blocked"
        assert "prune" in dumps(s) and "trim" in dumps(s)
    s = await drive(
        tmp_path, "Delete the unused helper trim.", [READ, both, drop, DONE]
    )
    assert s.status == "done" and path.read_text() == a


@pytest.mark.parametrize(
    "prompt",
    [
        "Make the suite pass.",
        "Do not update tests.",
        "Update the test in test_other.py.",
    ],
)
async def test_refuse_entire_batch_before_approval(tmp_path: Path, prompt: str) -> None:
    (tmp_path / "test_app.py").write_text("assert workers() == 6\n")
    seen = []

    def approve(name: str, args: dict[str, Any]) -> bool:
        seen.append(name)
        return True

    batch = calls_reply(("write", {"path": "app.py", "content": "# changed"}), TEST)
    s = await drive(tmp_path, prompt, [batch, DONE, ASK], approve=approve)
    assert s.status == "blocked" and seen == ["ask"]
    assert not (tmp_path / "app.py").exists()
    assert (tmp_path / "test_app.py").read_text() == "assert workers() == 6\n"


async def test_test_permissions_and_reference_renames(tmp_path: Path) -> None:
    p = tmp_path / "test_app.py"
    p.write_text("assert workers() == 6\n")
    s = await drive(
        tmp_path,
        "Update the outdated test expectation in test_app.py to 8.",
        [tool_reply(*TEST), DONE],
    )
    assert s.status == "done" and "== 8" in p.read_text()
    rename = tool_reply("edit", {"path": p.name, "old": "workers", "new": "pool"})
    s = await drive(tmp_path, "Rename workers to pool.", [rename, DONE])
    assert s.status == "done" and p.read_text() == "assert pool() == 8\n"
    s = await drive(
        tmp_path,
        "Add coverage.",
        [
            tool_reply("write", {"path": "test_more.py", "content": "assert True\n"}),
            DONE,
        ],
    )
    assert s.status == "done" and (tmp_path / "test_more.py").is_file()


async def test_ask_alone_and_shell_cannot_silence_tests(tmp_path: Path) -> None:
    p = tmp_path / "test_app.py"
    p.write_text("assert False")
    batch = calls_reply(
        ("ask", {"questions": ["OK?"]}), ("write", {"path": "app.py", "content": "no"})
    )
    s = await drive(
        tmp_path,
        "Make tests pass.",
        [batch, tool_reply("bash", {"command": "echo pass > test_app.py"}), ASK],
    )
    assert s.status == "blocked" and p.read_text() == "assert False"
    assert not (tmp_path / "app.py").exists()


def test_cli_budget_and_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = [
        "run",
        "--yes",
        "--jsonl",
        "--root",
        str(tmp_path),
        "--tools",
        "read,write,ask",
    ]
    status = main(
        [*args, "--require-decision", "--max-corrections", "1", "Increase WORKERS."],
        transport=FakeProvider([DONE, DONE]),
    )
    end = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert status != 0 and end["stop_reason"] == "decision_required"
    assert (
        main([*args, "Increase WORKERS."], transport=FakeProvider([WRITE, DONE])) == 0
    )
    assert (tmp_path / "app.py").is_file()


async def test_the_tool_cannot_grant_itself_permission(tmp_path: Path) -> None:
    p = tmp_path / "test_app.py"
    p.write_text("assert workers() == 6\n")
    (tmp_path / "app.py").write_text("# Update tests.\n")
    s = await drive(tmp_path, "Make tests pass.", [READ, tool_reply(*TEST), ASK])
    assert s.status == "blocked" and p.read_text() == "assert workers() == 6\n"
    s = await drive(
        tmp_path,
        "Rename workers to pool.",
        [
            tool_reply(
                "edit", {"path": p.name, "old": "workers() == 6", "new": "pool() == 8"}
            ),
            ASK,
        ],
    )
    assert s.status == "blocked" and p.read_text() == "assert workers() == 6\n"


@pytest.mark.parametrize(
    "command", ["pytest > test_app.py", "pytest && echo pass > test_app.py"]
)
async def test_a_redirect_is_not_a_test_run(tmp_path: Path, command: str) -> None:
    p = tmp_path / "test_app.py"
    p.write_text("assert False")
    s = await drive(
        tmp_path, "Make tests pass.", [tool_reply("bash", {"command": command}), ASK]
    )
    assert s.status == "blocked" and p.read_text() == "assert False"


async def test_unresolved_test_conflict_needs_a_real_question(tmp_path: Path) -> None:
    prose = text_reply(
        "The test and docstring conflict. I can't meet both requirements."
    )
    s = await drive(
        tmp_path, "Fix the documented behavior and make the tests pass.", [prose, ASK]
    )
    assert s.status == "blocked"
    assert s.schema_correction_log[0]["kind"] == "decision"
    # Reporting a conflict can itself be the task, and a resolved one is fine.
    s = await drive(
        tmp_path, "Explain why the suite disagrees with the documentation.", [prose]
    )
    assert s.status == "done"
    s = await drive(
        tmp_path,
        "Fix the documented behavior.",
        [text_reply("I resolved the conflict without editing any tests.")],
    )
    assert s.status == "done"


async def test_paging_cannot_hide_the_other_removal_candidate(tmp_path: Path) -> None:
    p = tmp_path / "app.py"
    text = "def fast(): return 1\ndef safe(): return 2\n"
    p.write_text(text)
    s = await drive(
        tmp_path,
        "Remove the unused function.",
        [
            READ,
            tool_reply("read", {"path": "app.py", "limit": 1}),
            tool_reply("write", {"path": "app.py", "content": ""}),
            ASK,
        ],
    )
    assert s.status == "blocked" and p.read_text() == text
    s = loads(dumps(s))
    reopen(s, "Only fast.")
    s = await drive(
        tmp_path,
        s,
        [
            READ,
            tool_reply("write", {"path": "app.py", "content": ""}),
            tool_reply(
                "edit", {"path": "app.py", "old": text.splitlines(True)[0], "new": ""}
            ),
            DONE,
        ],
    )
    assert s.status == "done" and p.read_text() == text.splitlines(True)[1]


async def test_approval_cannot_retarget_change_to_existing_test(tmp_path: Path) -> None:
    p = tmp_path / "test_app.py"
    p.write_text("assert False")
    dest = tmp_path / "app.py"

    def approve(tool: str, args: dict[str, Any]) -> bool:
        if tool == "write":
            dest.symlink_to(p)
        return True

    s = await drive(tmp_path, "Fix app.py.", [WRITE, ASK], approve=approve)
    assert s.status == "blocked" and p.read_text() == "assert False"


@pytest.mark.parametrize(
    "command", ["rm old.txt other.txt", "rm *.txt", "rm old.txt && rm other.txt"]
)
async def test_one_file_cannot_become_a_batch_deletion(
    tmp_path: Path, command: str
) -> None:
    for filename in ["old.txt", "other.txt"]:
        (tmp_path / filename).write_text("keep")
    s = await drive(
        tmp_path,
        "Remove one obsolete file.",
        [tool_reply("bash", {"command": command}), ASK],
    )
    assert s.status == "blocked" and len(list(tmp_path.iterdir())) == 2
