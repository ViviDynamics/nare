"""Independent verification of work."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fake_provider import (
    FakeProvider,
    StreamingProvider,
    text_reply,
    tool_reply,
)
from nare import Policy, new_session, run
from nare.cli import main
from nare.session import Usage, dumps, loads, reopen

WRITE = {"path": "limit", "content": "45"}


async def test_trusted_check_runs_again_on_repaired_files_and_resets_on_resume(
    tmp_path: Path,
) -> None:
    session = new_session("Set limit to 45.")
    checked: list[str] = []

    async def verify(answer: str) -> list[str]:
        value = (tmp_path / "limit").read_text()
        checked.append(value)
        return [] if value == "45" else ["wrong value"]

    fake = StreamingProvider(
        [
            tool_reply("write", {**WRITE, "content": "42"}),
            text_reply("done"),
            tool_reply("write", WRITE),
            text_reply("fixed"),
        ]
    )
    events = [
        e
        async for e in run(
            session, transport=fake, policy=Policy(root=tmp_path), verify=verify
        )
    ]
    assert checked == ["42", "45"]
    assert session.status == "done"
    assert session.verification["status"] == "passed"
    assert [e.text for e in events if e.type == "output"] == ["fixed"]
    assert [
        e.detail["verification"]["status"] for e in events if "verification" in e.detail
    ] == ["failed", "passed"]
    assert "wrong value" in str(fake.calls[2][0][-1].content)
    assert session.schema_corrections == 1
    restored = loads(dumps(session))
    assert "verification" not in json.loads(dumps(session))
    assert restored.verification == {}
    reopen(restored, "now change the limit again")
    assert restored.verification == {}


async def test_failed_verification_withholds_schema_output() -> None:
    seen: list[Any] = []

    def verify(answer: Any) -> list[str]:
        seen.append(answer)
        return ["bad work"]

    fake = FakeProvider([text_reply('{"x":1}'), text_reply('{"x":2}')])
    session = new_session("answer")
    events = [
        e
        async for e in run(
            session, transport=fake, schema={"type": "object"}, verify=verify
        )
    ]
    assert seen == [{"x": 1}, {"x": 2}]
    assert not any(e.type == "output" for e in events)
    assert (session.status, session.stop_reason) == ("error", "verification_failed")
    assert session.output is None
    assert session.verification["status"] == "failed"

    fake = FakeProvider([tool_reply("list", {}), text_reply("summary")])
    session = new_session("check")
    [_ async for _ in run(session, transport=fake, max_turns=1, verify=verify)]
    assert session.stop_reason == "max_turns"
    assert len(seen) == 2


async def test_checked_resume_cannot_publish_a_previous_answer() -> None:
    schema = {"type": "object"}
    session = new_session("first")
    fake = FakeProvider([text_reply('{"answer": 1}')])
    [_ async for _ in run(session, transport=fake, schema=schema)]
    assert session.output == {"answer": 1}
    session = loads(dumps(session))
    reopen(session, "now use the updated files")
    fake = FakeProvider([text_reply('{"answer": 2}'), text_reply('{"answer": 3}')])
    [
        _
        async for _ in run(
            session, transport=fake, schema=schema, verify=lambda _: ["bad work"]
        )
    ]
    assert session.stop_reason == "verification_failed"
    assert session.output is None


async def test_invalid_false_verdict_is_a_broken_check() -> None:
    def broken(answer: str) -> Any:
        return False

    session = new_session("go")
    fake = FakeProvider([text_reply("done")])
    events = [e async for e in run(session, transport=fake, verify=broken)]
    assert session.verification == {"status": "error"}
    assert session.status == "error"
    assert not any(e.type == "output" for e in events)


def test_command_checks_final_workspace_without_a_schema(
    tmp_path: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-the-check")
    checker = tmp_path / "check.py"
    checker.write_text(
        "import os, json, sys, pathlib\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        "assert json.load(sys.stdin)['answer'] == 'done'\n"
        "if pathlib.Path('limit').read_text() != '45':\n"
        "    sys.exit('Set the value to 45')\n"
    )
    fake = FakeProvider(
        [
            tool_reply("write", {**WRITE, "content": "42"}),
            text_reply("done"),
            tool_reply("write", WRITE),
            text_reply("done"),
        ]
    )
    args = [
        "run",
        "--yes",
        "--jsonl",
        "--root",
        str(root),
        "--verify-command",
        json.dumps([sys.executable, "-I", str(checker)]),
        "go",
    ]
    assert main(args, transport=fake) == 0
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["verification"]["status"] == "passed"
    assert result["corrections"][0]["kind"] == "verification"
    assert (root / "limit").read_text() == "45"
    assert "Set the value to 45" in str(fake.calls[2][0][-1].content)


@pytest.mark.parametrize(
    "command", ["printf x > test.py", "rm test.py", "rm test.py && ln -s copy test.py"]
)
def test_watched_files_catch_shell_changes_with_and_without_replacements(
    tmp_path: Path, capsys: Any, command: str
) -> None:
    (tmp_path / "test.py").write_text("original")
    (tmp_path / "copy").write_text("original")
    fake = FakeProvider(
        [
            tool_reply("bash", {"command": command}),
            text_reply("fixed"),
            text_reply("fixed"),
        ]
    )
    code = main(
        [
            "run",
            "--jsonl",
            "--yes",
            "--root",
            str(tmp_path),
            "--require-unchanged",
            "test.py",
            "go",
        ],
        transport=fake,
    )
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert code == 1
    assert result["stop_reason"] == "verification_failed"
    assert result["verification"]["changed"] == ["test.py"]
    assert result["text"] is None
    assert result["turns"] == 3


def test_never_start_a_writable_verifier_or_an_invalid_watch(
    tmp_path: Path, capsys: Any
) -> None:
    bad = tmp_path / "check"
    bad.write_text("#!/bin/sh\nexit 0\n")
    for flags in (
        ["--verify-command", json.dumps([str(bad)])],
        ["--require-unchanged", "../check"],
        ["--require-unchanged", "missing"],
    ):
        fake = FakeProvider([])
        assert (
            main(
                ["run", "--yes", "--root", str(tmp_path), *flags, "go"], transport=fake
            )
            == 2
        )
        assert not fake.calls
        assert not capsys.readouterr().out


async def test_file_changed_during_check_invalidates_a_success(tmp_path: Path) -> None:
    path = tmp_path / "watched"
    path.write_text("before")

    def verify(answer: str) -> None:
        path.write_text("after")

    fake = FakeProvider([text_reply("ok"), text_reply("ok")])
    session = new_session("go")
    [
        _
        async for _ in run(
            session,
            transport=fake,
            policy=Policy(root=tmp_path),
            require_unchanged=["watched"],
            verify=verify,
        )
    ]
    assert (session.status, session.stop_reason) == ("error", "verification_failed")
    assert session.verification["changed"] == ["watched"]


async def test_a_summary_never_emits_unverified_output() -> None:
    fake = FakeProvider([tool_reply("list", {}), text_reply("summary")])
    session = new_session("check")
    events = [
        e
        async for e in run(
            session, transport=fake, max_turns=1, verify=lambda answer: ["unfinished"]
        )
    ]
    assert session.stop_reason == "max_turns"
    assert not any(e.type == "output" for e in events)
    assert session.verification == {"status": "unchecked"}


@pytest.mark.parametrize(
    "value", [None, "passed", {}, {"status": "maybe"}, {"status": "passed"}]
)
def test_saved_files_cannot_supply_a_verdict(value: Any) -> None:
    raw = json.loads(dumps(new_session("task")))
    raw["verification"] = value
    restored = loads(json.dumps(raw))
    assert restored.verification == {}
    assert "verification" not in json.loads(dumps(restored))


async def test_no_answer_or_check_secrets_on_verifier_error() -> None:
    def broken(answer: str) -> None:
        raise ValueError("token: Bearer a-definitely-private-value")

    fake = FakeProvider([text_reply("candidate")])
    session = new_session("check")
    events = [e async for e in run(session, transport=fake, verify=broken)]
    assert session.status == "error"
    assert session.stop_reason is None and session.failure is None
    assert session.verification["status"] == "error"
    assert "a-definitely-private-value" not in dumps(session)
    assert not any(e.type == "output" for e in events)


def test_a_verification_timeout_ends_the_run(tmp_path: Path, capsys: Any) -> None:
    import sys

    cmd = json.dumps([sys.executable, "-I", "-c", "import time;time.sleep(10)"])
    code = main(
        [
            "run",
            "--jsonl",
            "--yes",
            "--root",
            str(tmp_path),
            "--verify-timeout",
            "0.1",
            "--verify-command",
            cmd,
            "go",
        ],
        transport=FakeProvider([text_reply("ok")]),
    )
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert code == 1
    assert result["verification"]["status"] == "error"
    assert "timed out" in result["error"]
    assert result["turns"] == 1


@pytest.mark.parametrize(
    "command",
    [
        "chmod 600 d/watched",
        "mv d original && ln -s original d",
        "rm d/watched && mkfifo d/watched",
    ],
)
async def test_changed_mode_parent_link_or_pipe_holds_the_verifier(
    tmp_path: Path, command: str
) -> None:
    folder = tmp_path / "d"
    folder.mkdir()
    path = folder / "watched"
    path.write_text("original")
    path.chmod(0o644)
    (tmp_path / "second").write_text("untouched")
    calls: list[str] = []
    session = new_session("change something else")
    provider = FakeProvider(
        [
            tool_reply("bash", {"command": command}),
            text_reply("done"),
            text_reply("done"),
        ]
    )
    events = [
        e
        async for e in run(
            session,
            transport=provider,
            policy=Policy(root=tmp_path),
            require_unchanged=["d/watched", "second"],
            verify=calls.append,
        )
    ]
    assert session.stop_reason == "verification_failed"
    assert not calls and not any(e.type == "output" for e in events)
    assert session.verification == {
        "status": "failed",
        "check": False,
        "required_unchanged": ["d/watched", "second"],
        "changed": ["d/watched"],
    }


@pytest.mark.parametrize("provider", [FakeProvider, StreamingProvider])
async def test_repaired_file_verified_only_after_commands_and_reads(
    tmp_path: Path, provider: type[FakeProvider]
) -> None:
    path = tmp_path / "watched"
    path.write_text("original")
    session = new_session("First, run exactly 'echo ready'.")
    seen: list[tuple[Any, Any]] = []

    def verify(answer: Any, reads: Any) -> None:
        assert path.read_text() == "original"
        seen.append((dict(answer), list(reads)))
        answer.clear()
        reads.clear()

    fake = provider(
        [
            tool_reply("bash", {"command": "echo ready"}),
            tool_reply("read", {"path": "watched"}),
            tool_reply("write", {"path": "watched", "content": "new"}),
            text_reply('{"ok": false}'),
            tool_reply("write", {"path": "watched", "content": "original"}),
            text_reply('{"ok": true}'),
        ]
    )
    events = [
        e
        async for e in run(
            session,
            transport=fake,
            policy=Policy(root=tmp_path),
            verify=verify,
            schema={"type": "object"},
            require_read=["watched"],
            require_commands=True,
            require_unchanged=["watched"],
        )
    ]
    assert session.status == "done" and session.output == {"ok": True}
    assert len(seen) == 1 and seen[0][0] == session.output and seen[0][1]
    assert [e.text for e in events if e.type == "output"] == ['{"ok": true}']
    assert session.verification["status"] == "passed"


async def test_verification_spends_the_remaining_shared_budget() -> None:
    seen: list[Any] = []

    def verify(answer: Any) -> list[str]:
        seen.append(answer)
        return ["failed"]

    s = new_session("do work")
    fake = FakeProvider([text_reply("invalid"), text_reply('{"ok": true}')])
    events = [
        e
        async for e in run(s, transport=fake, verify=verify, schema={"type": "object"})
    ]
    assert seen == [{"ok": True}]
    assert s.stop_reason == "verification_failed" and s.output is None
    assert not any(e.type == "output" for e in events)
    assert len(fake.calls) == 2 and s.schema_corrections == 1


def test_verifier_location_is_rechecked_when_a_file_appears(
    tmp_path: Path,
    capsys: Any,
) -> None:
    import sys

    fake = FakeProvider(
        [
            tool_reply(
                "write",
                {
                    "path": "check.py",
                    "content": "from pathlib import Path\nPath('started').touch()\n",
                },
            ),
            text_reply("done"),
        ]
    )
    code = main(
        [
            "run",
            "--yes",
            "--jsonl",
            "--root",
            str(tmp_path),
            "--verify-command",
            json.dumps([sys.executable, "-I", "check.py"]),
            "go",
        ],
        transport=fake,
    )
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert (tmp_path / "check.py").is_file() and not (tmp_path / "started").exists()
    assert code == 1 and result["verification"]["status"] == "error"
    assert result["text"] is None and result["stop_reason"] is None


def test_verifier_cannot_be_supplied_by_an_added_root(
    tmp_path: Path, capsys: Any
) -> None:
    root, extra = tmp_path / "work", tmp_path / "extra"
    root.mkdir()
    extra.mkdir()
    path = extra / "check.py"
    path.write_text("pass")
    fake = FakeProvider([])
    code = main(
        [
            "run",
            "--yes",
            "--root",
            str(root),
            "--add-root",
            str(extra),
            "--verify-command",
            json.dumps(["python3", "-I", str(path)]),
            "go",
        ],
        transport=fake,
    )
    assert (
        code == 2 and not fake.calls and "--verify-command" in capsys.readouterr().err
    )


def test_verifier_diagnostics_are_redacted_before_clipping(
    tmp_path: Path, capsys: Any
) -> None:
    import sys

    root = tmp_path / "work"
    root.mkdir()
    script = tmp_path / "inspect_file.py"
    secret = "syntheticfixture987654321"
    script.write_text(f"import sys\nsys.exit('API_KEY={secret} '+ 'x'*1980)\n")
    fake = FakeProvider([text_reply("done"), text_reply("done")])
    assert (
        main(
            [
                "run",
                "--yes",
                "--jsonl",
                "--root",
                str(root),
                "--verify-command",
                json.dumps([sys.executable, "-I", str(script)]),
                "go",
            ],
            transport=fake,
        )
        == 1
    )
    out = capsys.readouterr().out
    assert json.loads(out.splitlines()[-1])["stop_reason"] == "verification_failed"
    assert "987654321" not in out + str(fake.calls[1][0][-1].content)
    assert "[redacted]" in str(fake.calls[1][0][-1].content)


@pytest.mark.parametrize(
    "argv",
    [
        ["--verify-timeout", "1"],
        ["--verify-command", "oops"],
        ["--verify-command", "[]"],
        ["--verify-command", '["echo"]', "--verify-timeout", "0"],
        ["--verify-command", '["echo"]', "--verify-timeout", "nan"],
    ],
)
def test_invalid_verification_stops_before_the_model(
    argv: list[str], capsys: Any
) -> None:
    fake = FakeProvider([])
    assert main(["run", "--yes", *argv, "go"], transport=fake) == 2
    assert not fake.calls and not capsys.readouterr().out


def test_unchecked_run_keeps_its_previous_wire_shape(capsys: Any) -> None:
    assert (
        main(
            ["run", "--yes", "--jsonl", "go"],
            transport=FakeProvider([text_reply("done")]),
        )
        == 0
    )
    assert "verification" not in json.loads(capsys.readouterr().out.splitlines()[-1])


def test_spent_resume_cannot_emit_old_output(tmp_path: Path, capsys: Any) -> None:
    s = new_session("old")
    s.output = {"previous": True}
    s.status = "done"
    s.usage = Usage(input=20)
    path = tmp_path / "saved.json"
    path.write_text(dumps(s))
    (tmp_path / "watched").write_text("original")
    fake = FakeProvider([])
    assert (
        main(
            [
                "run",
                "--yes",
                "--jsonl",
                "--root",
                str(tmp_path),
                "--resume",
                str(path),
                "--budget-tokens",
                "1",
                "--require-unchanged",
                "watched",
                "continue",
            ],
            transport=fake,
        )
        == 1
    )
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert not fake.calls and result["stop_reason"] == "budget"
    assert result["output"] is None and result["verification"] == {
        "status": "unchecked"
    }
