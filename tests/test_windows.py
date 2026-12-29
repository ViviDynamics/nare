"""The part of the library that works on Windows, and the refusals for the rest.

The Windows CI job runs this file. On Linux and macOS the same tests run with
`sys.platform` changed, and one runs a session in an interpreter without the
Unix-only modules and names.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

import nare
from nare import caller_tools, mcp_auth, tools
from nare.capacity import SharedStore
from nare.mcp import Server
from nare.verification import current_digest

NUMBER = {
    "type": "object",
    "properties": {"n": {"type": "integer"}},
    "required": ["n"],
}


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")


def number_tool(name: str, call: Callable[[dict[str, Any]], Any]) -> nare.Tool:
    return nare.Tool(name=name, description="x", input_schema=NUMBER, call=call)


def policy_for(*names: str) -> nare.Policy:
    return nare.Policy(tools=frozenset(names), pending=frozenset(names))


def calls(*names: str) -> dict[str, Any]:
    return {
        "tool_calls": [
            {"id": f"c{i}", "name": name, "args": {"n": i}}
            for i, name in enumerate(names)
        ]
    }


def results(session: nare.Session) -> list[tuple[str, bool]]:
    return [
        (block["content"], block["is_error"])
        for message in session.messages
        for block in message.content
        if block.get("type") == "tool_result"
    ]


async def finish(session: nare.Session, **options: Any) -> None:
    async for _ in nare.run(session, **options):
        pass


# -- what works ----------------------------------------------------------------


async def test_run_calls_a_sync_and_an_async_tool() -> None:
    async def triple(args: dict[str, Any]) -> int:
        await asyncio.sleep(0)
        return int(args["n"]) * 3

    session = nare.new_session("go")
    await finish(
        session,
        transport=nare.ReplayTransport(
            {"replies": [calls("double", "triple"), {"text": "done"}]}
        ),
        policy=policy_for("double", "triple"),
        tools=[
            number_tool("double", lambda args: f"doubled {args['n'] * 2}"),
            number_tool("triple", triple),
        ],
    )
    assert session.status == "done", session.error
    assert results(session) == [("doubled 0", False), ("3", False)]


async def test_step_calls_a_tool() -> None:
    session = nare.new_session("go")
    await nare.step(
        session,
        nare.ReplayTransport({"replies": [calls("double")]}),
        nare.approve_all,
        policy_for("double"),
        tools=[number_tool("double", lambda args: args["n"] * 2)],
    )
    assert results(session) == [("0", False)]


async def test_cancelling_a_run_cancels_its_async_tool() -> None:
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def wait(args: dict[str, Any]) -> str:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "finished"

    session = nare.new_session("go")
    task = asyncio.create_task(
        finish(
            session,
            transport=nare.ReplayTransport({"replies": [calls("wait")]}),
            policy=policy_for("wait"),
            tools=[number_tool("wait", wait)],
        )
    )
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, list[Any]]]:
    """A Chat Completions server on loopback, and the request bodies it got."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    bodies: list[Any] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            size = int(self.headers["Content-Length"])
            bodies.append(json.loads(self.rfile.read(size)))
            reply = json.dumps(
                {
                    "id": "chatcmpl-1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hello"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1", bodies
    server.shutdown()
    thread.join()
    server.server_close()


async def test_a_turn_completes_over_http(provider: tuple[str, list[Any]]) -> None:
    url, bodies = provider
    session = nare.new_session("say hello")
    await finish(
        session,
        transport=nare.make_transport(
            "openai", model="m", api_key="k", base_url=url, max_tokens=100
        ),
        policy=nare.Policy(tools=frozenset()),
        context_window=32000,
    )
    assert session.status == "done", session.error
    assert session.usage.output == 5
    assert [body["model"] for body in bodies] == ["m"]


async def test_the_file_tools_and_a_read_requirement(
    windows: None, tmp_path: Path
) -> None:
    spec = tmp_path / "spec.md"
    spec.write_text("old\n", encoding="utf-8")
    replies = [
        {"text": "answered before any read"},
        {"tool_calls": [{"name": "read", "args": {"path": "spec.md"}}]},
        {
            "tool_calls": [
                {"name": "edit", "args": {"path": "spec.md", "old": "old", "new": "é"}},
                {"name": "search", "args": {"pattern": "é"}},
            ]
        },
        {"tool_calls": [{"name": "read", "args": {"path": "spec.md"}}]},
        {"text": "done"},
    ]
    session = nare.new_session("go")
    await finish(
        session,
        transport=nare.ReplayTransport({"replies": replies}),
        policy=nare.Policy(
            tools=frozenset({"read", "search", "write", "edit"}), root=tmp_path
        ),
        require_read=["spec.md"],
        max_tool_repeats=2,
    )
    assert session.status == "done", session.error
    assert [failed for _, failed in results(session)] == [False] * 4
    assert "spec.md:1: é" in results(session)[2][0]
    assert spec.read_text(encoding="utf-8") == "é\n"


async def test_an_edit_of_a_changed_file_is_refused(
    windows: None, tmp_path: Path
) -> None:
    spec = tmp_path / "spec.md"
    spec.write_text("one", encoding="utf-8")

    def change(args: dict[str, Any]) -> str:
        spec.write_text("one, changed elsewhere", encoding="utf-8")
        return "changed"

    edit = {"name": "edit", "args": {"path": "spec.md", "old": "one", "new": "two"}}
    session = nare.new_session("go")
    await finish(
        session,
        transport=nare.ReplayTransport(
            {
                "replies": [
                    {"tool_calls": [{"name": "read", "args": {"path": "spec.md"}}]},
                    calls("change"),
                    {"tool_calls": [edit]},
                    {"text": "done"},
                ]
            }
        ),
        policy=nare.Policy(
            tools=frozenset({"read", "edit", "change"}),
            pending=frozenset({"change"}),
            root=tmp_path,
        ),
        tools=[number_tool("change", change)],
    )
    text, failed = results(session)[-1]
    assert failed and "changed since the last read" in text
    assert spec.read_text(encoding="utf-8") == "one, changed elsewhere"


def test_a_digest_is_of_a_regular_file_only(windows: None, tmp_path: Path) -> None:
    folder = tmp_path.resolve()
    (folder / "a.txt").write_bytes(b"a")
    assert current_digest(folder / "a.txt") == (
        "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb"
    )
    assert current_digest(folder) is None
    assert current_digest(folder / "missing") is None


def test_a_digest_never_follows_a_link(windows: None, tmp_path: Path) -> None:
    folder = tmp_path.resolve()
    (folder / "real").mkdir()
    (folder / "real" / "a.txt").write_bytes(b"a")
    (folder / "file").symlink_to(folder / "real" / "a.txt")
    (folder / "linked").symlink_to(folder / "real", target_is_directory=True)
    assert current_digest(folder / "file") is None
    assert current_digest(folder / "linked" / "a.txt") is None


# -- what is refused -----------------------------------------------------------


def refused(feature: str) -> AbstractContextManager[Any]:
    return pytest.raises(ValueError, match=f"^{feature}.* not supported on Windows$")


def test_the_bash_tool_is_refused_when_the_policy_is_built(windows: None) -> None:
    with refused("the bash tool"):
        nare.Policy()
    with refused("the bash tool"):
        nare.Policy(tools=frozenset({"read", "bash"}))


def test_the_bash_sandbox_is_refused(windows: None, tmp_path: Path) -> None:
    with refused("the bash sandbox"):
        nare.Policy(tools=frozenset({"bash"}), root=tmp_path, bash_sandbox=True)


async def test_no_shell_starts(
    windows: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def spawned(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a process was started")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawned)
    with refused("the bash tool"):
        await tools.run_bash("echo hello", cwd=str(tmp_path))


def test_command_tools_are_refused(windows: None) -> None:
    entry = {"description": "x", "input_schema": NUMBER, "command": ["lookup"]}
    with refused("command tools"):
        caller_tools.command_tools({"lookup": entry})


def test_a_check_command_is_refused(windows: None) -> None:
    with refused("a check command"):
        caller_tools.command_check(["check"], timeout=1, root=None)


def test_a_verify_command_is_refused(windows: None, tmp_path: Path) -> None:
    with refused("a verify command"):
        caller_tools.command_verifier(
            ["verify"], timeout=1, root=tmp_path, extra_roots=[]
        )


def test_mcp_sign_in_is_refused_when_the_server_is_named(windows: None) -> None:
    with refused("MCP sign-in"):
        Server(url="https://mcp.example.com/mcp", auth=mcp_auth.OAuthSettings())


async def test_mcp_sign_in_never_touches_the_token_folder(
    windows: None, tmp_path: Path
) -> None:
    with refused("MCP sign-in"):
        mcp_auth.build_provider(
            "docs", "https://mcp.example.com/mcp", mcp_auth.OAuthSettings(), None
        )
    with refused("MCP sign-in"):
        await mcp_auth.logout("docs")
    assert not (tmp_path / "nare-home").exists()


def test_the_shared_capacity_queue_is_refused(windows: None, tmp_path: Path) -> None:
    with refused("the shared capacity queue"):
        SharedStore(tmp_path / "capacity", 8)
    assert not (tmp_path / "capacity").exists()


@pytest.mark.parametrize(
    ("options", "feature"),
    [
        ({"require_unchanged": ["a.txt"]}, "require_unchanged"),
        ({"report_test_changes": True}, "test file monitoring"),
        ({"protect_tests": True}, "test file monitoring"),
    ],
)
async def test_file_snapshots_are_refused_before_a_model_call(
    windows: None, tmp_path: Path, options: dict[str, Any], feature: str
) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    session = nare.new_session("go")
    with refused(feature):
        await finish(
            session,
            transport=nare.ReplayTransport({"replies": [{"text": "done"}]}),
            policy=nare.Policy(tools=frozenset({"read"}), root=tmp_path),
            **options,
        )
    assert session.turns == 0


# -- the import path -----------------------------------------------------------

# The dependencies and the event loop are loaded first, as the platform's own,
# then nare again with the platform changed and the Unix-only modules and names gone.
WITHOUT_UNIX = """
import asyncio, os, signal, sys
modules = [
    "nare", "nare.transport.anthropic", "nare.transport.bedrock",
    "nare.transport.openai", "nare.transport.replay", "nare.transport.vanik",
]
for name in modules:
    __import__(name)
asyncio.run(asyncio.sleep(0))
for name in [m for m in sys.modules if m.split(".")[0] == "nare"]:
    del sys.modules[name]
sys.platform = "win32"
for name in (
    "crypt", "fcntl", "grp", "nis", "ossaudiodev", "posix", "pty", "pwd",
    "readline", "resource", "spwd", "syslog", "termios", "tty",
):
    sys.modules[name] = None
for module, names in (
    (os, "O_CLOEXEC O_DIRECTORY O_NOFOLLOW O_NONBLOCK chown fork fwalk getegid "
         "geteuid getgid getpgid getpgrp getuid killpg mkfifo openpty setsid uname"),
    (signal, "SIGALRM SIGHUP SIGKILL SIGUSR1 SIGUSR2 alarm pthread_sigmask"),
):
    for name in names.split():
        if hasattr(module, name):
            delattr(module, name)
for name in modules:
    __import__(name)
"""

SESSION = """
import nare
async def main():
    schema = {"type": "object", "properties": {}}
    session = nare.new_session("go")
    async for _ in nare.run(
        session,
        transport=nare.ReplayTransport({"replies": [
            {"tool_calls": [
                {"name": "read", "args": {"path": "a.txt"}},
                {"name": "list", "args": {}},
                {"name": "search", "args": {"pattern": "a"}},
                {"name": "edit", "args": {"path": "a.txt", "old": "a", "new": "b"}},
                {"name": "lookup", "args": {}},
            ]},
            {"text": "done"},
        ]}),
        policy=nare.Policy(
            tools=frozenset({"read", "list", "search", "edit", "lookup"}),
            pending=frozenset({"lookup"}),
        ),
        tools=[nare.Tool("lookup", "x", schema, lambda args: "found")],
        verify=lambda answer: [],
    ):
        pass
    failed = [b["content"] for m in session.messages for b in m.content
              if b.get("is_error")]
    assert session.status == "done" and not failed, (session.error, failed)
asyncio.run(main())
print("ok")
"""


def test_nothing_unix_only_is_needed_to_import_and_run(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-c", WITHOUT_UNIX + SESSION],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
