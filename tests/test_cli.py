import argparse
import io
import json
import re
import sys
from pathlib import Path

import pytest

from fake_provider import (
    Exploding,
    FakeProvider,
    StreamingProvider,
    text_reply,
    tool_reply,
)
from nare.cli import (
    DEFAULT_SYSTEM,
    build_parser,
    main,
    stream_from_env,
    system_from_args,
    transport_from_args,
)
from nare.events import Event
from nare.session import dumps, loads
from nare.transport.anthropic import AnthropicTransport
from test_summary_compaction import WINDOW, at_trigger


def parse(*argv: str) -> argparse.Namespace:
    return build_parser().parse_args(["run", *argv])


def test_defaults_match_the_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    # The defaults are read from the environment, so this test has to state
    # what it means by "default". Without this, anyone with NARE_MODEL
    # exported -- which a .env for a LiteLLM proxy does -- fails here, and
    # the failure reads like a code defect rather than their own shell.
    for var in ("NARE_PROVIDER", "NARE_MODEL", "NARE_BASE_URL", "NARE_STREAM"):
        monkeypatch.delenv(var, raising=False)
    args = parse("do a thing")
    assert args.prompt == "do a thing"
    assert args.provider == "vanik"
    assert args.model == "glm-5.3-flash"
    assert args.base_url is None
    assert args.temperature is None
    assert args.max_tokens is None  # resolved to 8192 inside the transport
    assert args.effort is None
    assert args.system is None
    assert args.append_system is None
    assert args.max_turns == 50
    assert args.jsonl is False
    assert args.yes is False
    assert args.stream is False


def test_environment_supplies_the_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NARE_MODEL", "claude-opus-5")
    monkeypatch.setenv("NARE_BASE_URL", "http://localhost:11434")
    monkeypatch.setenv("NARE_PROVIDER", "anthropic")
    monkeypatch.setenv("NARE_STREAM", "true")
    args = parse("go")
    assert args.model == "claude-opus-5"
    assert args.base_url == "http://localhost:11434"
    assert args.stream is True


def test_a_flag_beats_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NARE_MODEL", "claude-opus-5")
    assert parse("go", "--model", "claude-sonnet-5").model == "claude-sonnet-5"
    monkeypatch.setenv("NARE_STREAM", "false")
    assert parse("go", "--stream").stream is True


def test_there_is_no_api_key_flag() -> None:
    with pytest.raises(SystemExit):
        parse("go", "--api-key", "sk-ant-nope")


def test_an_unknown_provider_flag_is_rejected_by_argparse() -> None:
    # openai became a real arm in #25; gemini stands in for one that has not.
    with pytest.raises(SystemExit):
        parse("go", "--provider", "gemini")


def test_the_openai_provider_is_accepted() -> None:
    assert parse("go", "--provider", "openai").provider == "openai"


def test_transport_from_args_binds_every_knob(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    args = parse(
        "go",
        "--provider",
        "anthropic",
        "--model",
        "m",
        "--max-tokens",
        "512",
        "--system",
        "persona",
    )
    transport = transport_from_args(args)
    assert isinstance(transport, AnthropicTransport)
    assert (transport.model, transport.max_tokens) == ("m", 512)
    assert transport.system == "persona"


def test_temperature_is_refused_by_the_anthropic_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    with pytest.raises(ValueError, match="temperature"):
        transport_from_args(
            parse("go", "--provider", "anthropic", "--temperature", "0.2")
        )


def test_an_unknown_provider_from_the_environment_fails_at_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # argparse does not check a default against its choices, so an unknown
    # NARE_PROVIDER reaches the factory and is refused there instead.
    monkeypatch.setenv("NARE_PROVIDER", "gemini")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    with pytest.raises(ValueError, match="anthropic, bedrock, openai"):
        transport_from_args(parse("go"))


@pytest.mark.parametrize(
    ("value", "on"),
    [("1", True), (" TRUE ", True), ("yes", True), ("", False), ("0", False)],
)
def test_stream_from_env_reads_nare_stream(value: str, on: bool) -> None:
    # One reading for the CLI and the benchmark's judge, so the agent and the
    # judge cannot disagree about whether NARE_STREAM is on.
    assert stream_from_env({"NARE_STREAM": value}) is on
    assert stream_from_env({}) is False


def test_a_run_sends_the_default_system_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # nare sent no system prompt, so nothing checked the model's defaults: the
    # practice run installed Postgres from guessed URLs, left it running, and
    # committed under an invented git identity.
    monkeypatch.setenv("NARE_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    transport = transport_from_args(parse("go"))
    assert isinstance(transport, AnthropicTransport)
    assert transport.system == DEFAULT_SYSTEM


def test_the_tui_sends_the_same_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NARE_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    args = build_parser().parse_args(["tui", "--append-system", "be brief", "go"])
    args.stream = True  # tui.app.prepare sets it; the tui has no --stream flag
    transport = transport_from_args(args)
    assert isinstance(transport, AnthropicTransport)
    assert transport.system == f"{DEFAULT_SYSTEM}\n\nbe brief"


def test_system_replaces_the_default() -> None:
    assert system_from_args(parse("go", "--system", "persona")) == "persona"


def test_append_system_extends_the_default() -> None:
    # Appending keeps the rules for a caller that only adds a persona, and
    # puts the caller's text last, where it wins a conflict.
    assert system_from_args(parse("go", "--append-system", "be brief")) == (
        f"{DEFAULT_SYSTEM}\n\nbe brief"
    )


def test_append_system_extends_a_replaced_prompt_too() -> None:
    args = parse("go", "--system", "persona", "--append-system", "be brief")
    assert system_from_args(args) == "persona\n\nbe brief"


@pytest.mark.parametrize("blank", ["", "  \n"])
def test_a_blank_system_sends_no_system_prompt(blank: str) -> None:
    # The opt-out. None, not "": both transports omit a None system, and a
    # blank one is a field a vendor may refuse.
    assert system_from_args(parse("go", "--system", blank)) is None


def test_a_blank_system_still_takes_an_append() -> None:
    args = parse("go", "--system", "", "--append-system", "be brief")
    assert system_from_args(args) == "be brief"


def test_a_blank_append_adds_nothing() -> None:
    assert system_from_args(parse("go", "--append-system", " ")) == DEFAULT_SYSTEM


def test_a_run_with_no_tools_gets_no_default_prompt() -> None:
    # Every rule is about tools: what a run installed, left running or did
    # not test. A caller after one answer would get them back as prose.
    assert system_from_args(parse("go", "--tools", "none")) is None


def test_a_run_with_no_tools_still_takes_a_callers_prompt() -> None:
    args = parse("go", "--tools", "none", "--append-system", "be brief")
    assert system_from_args(args) == "be brief"
    args = parse("go", "--tools", "none", "--system", "persona")
    assert system_from_args(args) == "persona"


def test_a_run_with_some_tools_keeps_the_default() -> None:
    assert system_from_args(parse("go", "--tools", "read")) == DEFAULT_SYSTEM


def test_the_default_prompt_is_short() -> None:
    # Sent on every turn, so it costs per turn, not per run.
    assert len(DEFAULT_SYSTEM.split()) < 200


@pytest.mark.parametrize(
    "rule",
    [
        "Stay in scope.",
        "Do not install system software, download and run executables, or "
        "start long-lived services unless asked.",
        "Claim only what tool output showed, and say what you did not test.",
        "Stop what you start.",
        "Do not commit or push unless asked, and never set a git identity.",
        "Tool calls in one turn run in order",
        "When the task is done, stop",
    ],
)
def test_the_default_prompt_carries_each_rule(rule: str) -> None:
    assert rule in DEFAULT_SYSTEM


TIMESTAMP = re.compile(r'"timestamp": "[^"]+"')


def lines(captured: str) -> list[dict[str, object]]:
    return [
        json.loads(TIMESTAMP.sub('"timestamp": "T"', line))
        for line in captured.strip().splitlines()
    ]


def test_run_refuses_to_start_without_yes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "go"], transport=FakeProvider([])) == 2
    captured = capsys.readouterr()
    assert "--yes" in captured.err
    # A run that never started emits no result line, because the result line
    # implies a session existed.
    assert captured.out == ""


def test_run_needs_a_prompt_or_a_resume(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "--yes"], transport=FakeProvider([])) == 2
    assert "prompt" in capsys.readouterr().err


def test_golden_jsonl(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "out.txt"
    fake = FakeProvider(
        [
            tool_reply("write", {"path": str(target), "content": "hi"}),
            text_reply("finished"),
        ]
    )
    code = main(["run", "--yes", "--jsonl", "write a file"], transport=fake)
    assert code == 0
    assert target.read_text() == "hi"

    emitted = lines(capsys.readouterr().out)
    usage = {
        "input": 10,
        "output": 5,
        "cache_read": 0,
        "cache_write": 0,
        "cost": None,
        "estimated": False,
        "total": 15,
        # A transport that measures no timing reports it as null.
        "timing": None,
    }
    assert emitted[0]["detail"] == {
        "context_window": {
            "tokens": 32000,
            "source": "default",
        }
    }
    assert emitted[1:7] == [
        {
            "timestamp": "T",
            "type": "cost",
            "text": "10 in / 5 out, cost unknown",
            "detail": usage,
        },
        {
            "timestamp": "T",
            "type": "tool_use",
            "text": "write",
            "detail": {"path": str(target), "content": "hi"},
            "tool_use_id": "call_1",
        },
        {
            "timestamp": "T",
            "type": "progress",
            "text": "write result: ok",
            "detail": {
                "tool": "write",
                "tool_result": {
                    "tool_use_id": "call_1",
                    "is_error": False,
                    "chars": len(f"wrote 2 characters to {target}"),
                },
            },
            "tool_use_id": "call_1",
        },
        {"timestamp": "T", "type": "progress", "text": "finished", "detail": {}},
        {
            "timestamp": "T",
            "type": "cost",
            "text": "10 in / 5 out, cost unknown",
            "detail": usage,
        },
        {"timestamp": "T", "type": "output", "text": "finished", "detail": {}},
    ]
    result = emitted[7]
    assert result["type"] == "result"
    assert result["status"] == "done"
    assert result["stop_reason"] == "end_turn"
    assert result["questions"] == []
    assert result["turns"] == 2
    assert result["usage"] == {
        "input": 20,
        "output": 10,
        "cache_read": 0,
        "cache_write": 0,
        "cost": None,
        "estimated": False,
        "total": 30,
    }
    assert result["text"] == "finished"
    assert len(emitted) == 8


def test_every_line_is_json_and_the_result_is_last(
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["run", "--yes", "--jsonl", "go"], transport=FakeProvider([text_reply("ok")]))
    emitted = lines(capsys.readouterr().out)
    assert [e["type"] for e in emitted].count("result") == 1
    assert emitted[-1]["type"] == "result"


def test_blocked_exits_zero_with_questions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeProvider([tool_reply("ask", {"questions": ["which file?"]})])
    assert main(["run", "--yes", "--jsonl", "go"], transport=fake) == 0
    result = lines(capsys.readouterr().out)[-1]
    assert result["status"] == "blocked"
    assert result["questions"] == ["which file?"]


def test_an_errored_run_exits_one(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["run", "--yes", "--jsonl", "go"], transport=Exploding())
    assert code == 1
    assert lines(capsys.readouterr().out)[-1]["status"] == "error"


def test_max_turns_is_honoured(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeProvider(
        [tool_reply("bash", {"command": "true"}) for _ in range(2)]
        + [text_reply("Turn limit summary")]
    )
    code = main(["run", "--yes", "--jsonl", "--max-turns", "2", "loop"], transport=fake)
    assert code == 1
    result = lines(capsys.readouterr().out)[-1]
    assert result["stop_reason"] == "max_turns"
    assert result["turns"] == 3
    # The summary keeps the turn's tools and forbids calls.
    assert fake.calls[-1][1] == fake.calls[-2][1] != []
    assert fake.choices[-1] == "none"
    assert "continue" in str(result["error"])


def test_without_jsonl_the_output_is_plain_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["run", "--yes", "go"], transport=FakeProvider([text_reply("ok")]))
    out = capsys.readouterr().out
    assert "[progress] ok" in out
    assert "{" not in out


def test_session_file_is_written_and_resumable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "s.json"
    fake = FakeProvider([tool_reply("ask", {"questions": ["which file?"]})])
    main(["run", "--yes", "--jsonl", "--session", str(path), "go"], transport=fake)
    assert json.loads(path.read_text())["status"] == "blocked"

    resumed = FakeProvider([text_reply("finished")])
    code = main(
        ["run", "--yes", "--jsonl", "--resume", str(path), "use bar.py"],
        transport=resumed,
    )
    assert code == 0
    result = lines(capsys.readouterr().out)[-1]
    assert result["status"] == "done"
    assert result["turns"] == 2
    # The feedback merged into the trailing user turn rather than following it.
    sent = resumed.calls[0][0]
    assert sent[-1].role == "user"
    assert sent[-1].content[-1] == {"type": "text", "text": "use bar.py"}


def test_a_session_file_is_written_even_when_the_run_fails(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    main(["run", "--yes", "--session", str(path), "go"], transport=Exploding())
    assert json.loads(path.read_text())["status"] == "error"


def test_a_construction_failure_exits_two_with_no_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # No transport= here on purpose: this exercises main()'s own
    # construction path, which every other test bypasses.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    code = main(
        [
            "run",
            "--provider",
            "anthropic",
            "--yes",
            "--jsonl",
            "--temperature",
            "0.2",
            "go",
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "temperature" in captured.err


def test_a_missing_api_key_exits_two_with_no_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("VANIK_API_KEY", raising=False)
    code = main(["run", "--yes", "--jsonl", "go"])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "VANIK_API_KEY" in captured.err


def test_an_unreadable_resume_path_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(
        ["run", "--yes", "--resume", str(tmp_path / "missing.json")],
        transport=FakeProvider([]),
    )
    assert code == 2
    assert capsys.readouterr().out == ""


def test_a_malformed_resume_file_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "s.json"
    main(
        ["run", "--yes", "--jsonl", "--session", str(path), "go"],
        transport=FakeProvider([text_reply("ok")]),
    )
    capsys.readouterr()
    raw = json.loads(path.read_text())
    raw["unexpected_field"] = 1
    path.write_text(json.dumps(raw))
    code = main(
        ["run", "--yes", "--jsonl", "--resume", str(path)],
        transport=FakeProvider([]),
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "malformed session file" in captured.err


def test_a_failed_session_write_still_emits_the_result_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Losing the result line would break the consumer's parser. But the run
    # is not `done` either: a caller may decide from the four-value
    # status alone, so a `done` line beside a non-zero exit still reads as finished
    # work, and its next --resume would fail far from the cause.
    unwritable = tmp_path / "missing" / "deep" / "s.json"
    code = main(
        ["run", "--yes", "--jsonl", "--session", str(unwritable), "go"],
        transport=FakeProvider([text_reply("ok")]),
    )
    captured = capsys.readouterr()
    emitted = lines(captured.out)
    assert code == 1
    assert emitted[-1]["type"] == "result"
    assert emitted[-1]["status"] == "error"
    assert "--session" in str(emitted[-1]["error"])
    # logging output is observed via caplog, not capsys: pytest's own logging
    # plugin pre-populates the root logger's handlers, which makes
    # logging.basicConfig() a no-op and means log records never reach the
    # real stderr stream that capsys inspects.
    assert "--session" in caplog.text


def test_resume_clears_the_previous_stop_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "s.json"
    main(
        ["run", "--yes", "--jsonl", "--session", str(path), "go"],
        transport=FakeProvider([tool_reply("ask", {"questions": ["which?"]})]),
    )
    capsys.readouterr()
    code = main(
        ["run", "--yes", "--jsonl", "--resume", str(path), "keep going"],
        transport=Exploding(),
    )
    result = lines(capsys.readouterr().out)[-1]
    assert code == 1
    assert result["status"] == "error"
    # Not the pre-resume "tool_use": a stale stop_reason on a new error lies.
    assert result["stop_reason"] is None


def test_resume_writes_the_session_back_without_an_explicit_session_flag(
    tmp_path: Path,
) -> None:
    # Without this the whole resumed run is discarded and the next --resume
    # replays the stale prefix.
    path = tmp_path / "s.json"
    fake = FakeProvider([tool_reply("ask", {"questions": ["which file?"]})])
    main(["run", "--yes", "--jsonl", "--session", str(path), "go"], transport=fake)
    assert json.loads(path.read_text())["turns"] == 1

    main(
        ["run", "--yes", "--jsonl", "--resume", str(path), "use bar.py"],
        transport=FakeProvider([text_reply("finished")]),
    )
    saved = json.loads(path.read_text())
    assert saved["status"] == "done"
    assert saved["turns"] == 2


def test_a_failed_session_write_leaves_the_previous_file_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The adapter SIGTERMs mid-run and resumes the same path, so a torn write
    # would strand the run with no backup. The rename is what prevents it.
    path = tmp_path / "s.json"
    main(
        ["run", "--yes", "--session", str(path), "go"],
        transport=FakeProvider([tool_reply("ask", {"questions": ["which file?"]})]),
    )
    good = path.read_text()

    def boom(src: object, dst: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr("nare.session.os.replace", boom)
    code = main(
        ["run", "--yes", "--resume", str(path), "keep going"],
        transport=FakeProvider([text_reply("finished")]),
    )
    assert path.read_text() == good
    assert code == 1
    # And no half-written temp file left beside it in the workdir.
    assert [f.name for f in tmp_path.iterdir()] == ["s.json"]


def test_the_session_is_written_after_every_turn_not_just_at_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A supervising caller SIGTERMs a slow run, and SIGTERM's default handler exits
    # without unwinding, so `finally` never runs. A run persisted only at the
    # end is not resumable after a kill -- which is the whole claim.
    path = tmp_path / "s.json"
    seen: list[int] = []

    def watch(tool: str, args: dict[str, object]) -> bool:
        # Runs mid-run, inside a turn: whatever is on disk here is what a kill
        # at this instant would leave behind.
        seen.append(json.loads(path.read_text())["turns"] if path.exists() else 0)
        return True

    monkeypatch.setattr("nare.cli.approve_all", watch)
    main(
        ["run", "--yes", "--jsonl", "--session", str(path), "go"],
        transport=FakeProvider(
            [
                tool_reply("bash", {"command": "true"}, call_id="c1"),
                tool_reply("bash", {"command": "true"}, call_id="c2"),
                text_reply("finished"),
            ]
        ),
    )

    # Every completed turn is durable before the next one starts work: turn 2
    # runs its tool with turn 1 already on disk. The turn in flight is the only
    # thing a kill can cost, instead of the whole run.
    assert seen == [0, 1]
    assert json.loads(path.read_text())["turns"] == 3


def test_the_session_file_is_readable_only_by_its_owner(tmp_path: Path) -> None:
    # It holds the full transcript, including whatever `read` and `bash`
    # returned, and it lands in the workdir, which is a git checkout.
    path = tmp_path / "s.json"
    main(
        ["run", "--yes", "--session", str(path), "go"],
        transport=FakeProvider([text_reply("ok")]),
    )
    assert path.stat().st_mode & 0o777 == 0o600


class FakeStdin:
    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


class FakeStdout:
    def __init__(self) -> None:
        self.buffer = io.BytesIO()


def test_redact_pipes_stdin_through_the_event_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # capsys cannot see writes to sys.stdout.buffer, so the tests substitute
    # their own stdin and stdout. The expected output is the event's own
    # text field: the pipe has to match what an event carries, byte for byte.
    payload = (
        "Authorization: Bearer abc123xyz789secretvalue, token=hunter2\r\n"
        "señor 東京, no trailing newline"
    ).encode()
    stdin, stdout = FakeStdin(payload), FakeStdout()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)

    assert main(["redact"]) == 0
    expected = Event("progress", payload.decode("utf-8")).text
    assert stdout.buffer.getvalue() == expected.encode("utf-8")


def test_redact_on_empty_stdin_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin, stdout = FakeStdin(b""), FakeStdout()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)

    assert main(["redact"]) == 0
    assert stdout.buffer.getvalue() == b""


def test_unreadable_stdin_exits_nonzero_writing_nothing_to_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A caller piping megabytes must learn the bytes were unreadable before a
    # partial result reaches its consumer: nothing goes to stdout, and the
    # explanation goes to stderr.
    stdin, stdout = FakeStdin(b"token=ok\xff"), FakeStdout()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)

    assert main(["redact"]) == 1
    assert stdout.buffer.getvalue() == b""
    assert "utf-8" in capsys.readouterr().err.lower()


SHARED = [
    "--provider", "openai", "--model", "m", "--base-url", "http://x",
    "--temperature", "0.5", "--max-tokens", "100", "--context-window", "9000",
    "--budget-tokens", "500", "--budget-usd", "1.5", "--effort", "low",
    "--system", "be brief", "--append-system", "and terse",
    "--tools", "read,bash", "--root", ".",
    "--resume", "r.json", "--mcp-config", "m.json", "--image-input",
    "--session", "s.json", "--max-turns", "7",
]  # fmt: skip


def test_tui_takes_the_same_run_flags() -> None:
    run_args = vars(build_parser().parse_args(["run", *SHARED, "go"]))
    tui_args = vars(build_parser().parse_args(["tui", *SHARED, "go"]))
    for name in (
        "provider", "model", "base_url", "temperature", "max_tokens",
        "context_window", "budget_tokens", "budget_usd", "effort", "system",
        "append_system",
        "tools", "root", "resume", "mcp_config", "image_input", "session",
        "max_turns", "prompt",
    ):  # fmt: skip
        assert tui_args[name] == run_args[name], name
    assert tui_args["attach"] is None


@pytest.mark.parametrize(
    "flag", ["--yes", "--jsonl", "--stream", "--contract=1", "--schema=x"]
)
def test_tui_refuses_machine_flags(flag: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["tui", flag])


def test_tui_without_the_extra_exits_two(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
    monkeypatch.setattr("nare.cli.__version__", "2026.11.9")
    assert main(["tui"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    # nare is not on PyPI, so the hint names this release's own installer,
    # which brings the extra and keeps the version the caller has. latest
    # would move a pinned install to another release.
    assert captured.err.strip() == (
        "nare tui needs the tui extra. Reinstall this release with it: curl "
        "-fsSL https://github.com/ViviDynamics/nare/releases/download/2026.11.9/"
        "install.sh | sh"
    )


@pytest.mark.parametrize("version", ["2026.11.10.dev3+g989636b", "0.0.0"])
def test_tui_without_the_extra_from_source_suggests_the_extra(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: str,
) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
    monkeypatch.setattr("nare.cli.__version__", version)
    assert main(["tui"]) == 2
    err = capsys.readouterr().err
    assert "releases" not in err
    assert "uv sync --extra tui" in err


def test_a_streamed_turn_is_saved_only_once_its_calls_have_results(
    tmp_path: Path,
) -> None:
    # A streamed turn yields events after step() commits its calls, and each
    # saved the file mid-dispatch. The command copies the file at that moment:
    # it is what a SIGTERM leaves, and vendors reject a call with no result.
    fake = StreamingProvider(
        [
            tool_reply("bash", {"command": "true"}, call_id="c1"),
            tool_reply(
                "bash", {"command": "sleep 0.2; cp s.json snap.json"}, call_id="c2"
            ),
            text_reply("ok"),
        ]
    )
    session = str(tmp_path / "s.json")
    argv = ["run", "--yes", "--root", str(tmp_path), "--session", session, "go"]
    assert main(argv, transport=fake) == 0
    snap = loads((tmp_path / "snap.json").read_text())
    assert [m.role for m in snap.messages] == ["user", "assistant", "user"]


def test_compaction_is_elide_unless_the_environment_or_the_flag_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NARE_COMPACTION", raising=False)
    assert parse("go").compaction == "elide"
    monkeypatch.setenv("NARE_COMPACTION", "")  # empty is unset
    assert parse("go").compaction == "elide"
    monkeypatch.setenv("NARE_COMPACTION", "summary")
    assert parse("go").compaction == "summary"
    assert parse("go", "--compaction", "elide").compaction == "elide"


def test_an_unknown_compaction_flag_exits_2() -> None:
    with pytest.raises(SystemExit) as exited:
        parse("go", "--compaction", "hybrid")
    assert exited.value.code == 2


def test_an_unknown_compaction_from_the_environment_never_starts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("NARE_COMPACTION", "hybrid")
    fake = FakeProvider([text_reply("done")])
    assert main(["run", "--yes", "--jsonl", "go"], transport=fake) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "--compaction must be one of elide, summary, not 'hybrid'" in err
    assert fake.calls == []


def test_the_compaction_flag_reaches_the_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "s.json"
    path.write_text(dumps(at_trigger()), encoding="utf-8")
    fake = FakeProvider([text_reply("S"), text_reply("done")])
    argv = ["run", "--yes", "--jsonl", "--compaction", "summary"]
    argv += ["--context-window", str(WINDOW), "--resume", str(path)]
    assert main(argv, transport=fake) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [
        line["detail"]["compaction_summary"]["status"]
        for line in lines
        if "compaction_summary" in line.get("detail", {})
    ] == ["applied"]
    assert loads(path.read_text(encoding="utf-8")).summaries[0]["summary"] == "S"


def test_redact_filters_legacy_session_json(monkeypatch: pytest.MonkeyPatch) -> None:
    pem = "-----BEGIN PRIVATE KEY-----\nZmFrZQ==\n-----END PRIVATE KEY-----"
    prior = {
        "redaction": {"version": 2},
        "messages": [{"text": pem}, {"text": "Bearer value-12345"}],
    }
    stdin, stdout = FakeStdin(json.dumps(prior).encode()), FakeStdout()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    assert main(["redact"]) == 0
    assert (
        json.loads(stdout.buffer.getvalue())["messages"] == [{"text": "[redacted]"}] * 2
    )
