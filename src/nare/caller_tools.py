"""Tools a caller registers: a Python callable in-process, or a command from the
command line. Both reach the model the way MCP tools do, through the policy's
external tools, so the allowlist, the approval seam, the argument checks and
the events are the same for all three.

A name has no `__`, so it can never equal an MCP tool's `alias__tool` name.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nare.events import redact
from nare.mcp import ExternalTool
from nare.schema import UnsupportedSchema, check_supported
from nare.tool_outcomes import UNKNOWN_EFFECT, CallerResult, ToolOutcome
from nare.tools import TOOLS, _shell_env, check_arguments
from nare.unsupported import refuse_on_windows

# A command tool that does not say how long it may run is stopped after this.
COMMAND_TIMEOUT_DEFAULT = 30.0
# How long a stopped coroutine has to clean up before nare moves on without it.
CLEANUP_WAIT = 1.0

_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_COMMAND_KEYS = frozenset({"description", "input_schema", "command", "timeout"})


class ToolError(Exception):
    """A caller tool's expected failure. Its message is the error result the
    model sees. Any other exception a call raises becomes `Type: message` as an
    error result, so the run never stops on a tool's failure.
    """

    def __init__(self, *args: object, code: str | None = None) -> None:
        if code is not None and (
            not isinstance(code, str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) is None
        ):
            raise ValueError("ToolError code must be a bounded lowercase identifier")
        super().__init__(*args)
        self.code = code


@dataclass(frozen=True, repr=False)
class CallContext:
    """What one call may know about itself, for a `Tool` with `context=True`.

    `call_id` is None when the model sent the turn's only call without an id.
    `deadline` is a `time.monotonic()` time, or None without a time limit.
    """

    session_id: str
    call_id: str | None
    deadline: float | None = None
    _stop: threading.Event = field(
        default_factory=threading.Event, init=False, compare=False
    )

    @property
    def cancelled(self) -> bool:
        """True once the run was cancelled or the deadline passed. Nothing the
        function returns after that is used, so it should stop."""
        return self._stop.is_set() or (
            self.deadline is not None and time.monotonic() >= self.deadline
        )


@dataclass(frozen=True)
class Tool:
    """A tool the caller implements, offered to the model beside the built-ins.

    `call` receives the model's arguments, checked against `input_schema`, and
    returns the result: a str, or any other value, which is sent as JSON. It may
    be a plain function or a coroutine function. A sync call runs in a worker
    thread, so it does not block the event loop; nare cannot stop either kind,
    so a caller bounds its own function.

    With `context=True`, `call` also receives a `CallContext`, and `timeout` may
    limit how many seconds nare waits for the call. The function has to stop
    itself: a stopped call may still have had an effect.
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    call: Callable[..., Any]
    context: bool = False
    timeout: float | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.name, str)
            or not _NAME.fullmatch(self.name)
            or "__" in self.name
        ):
            raise ValueError(
                "tool name must be 1 to 64 letters, digits, _ or -, with no __"
            )
        if self.name in TOOLS:
            raise ValueError(f"{self.name} is a built-in tool name")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError(f"tool {self.name} needs a nonempty description")
        if (
            not isinstance(self.input_schema, dict)
            or self.input_schema.get("type") != "object"
        ):
            raise ValueError(f"tool {self.name} needs an object input_schema")
        if not callable(self.call):
            raise ValueError(f"tool {self.name} needs a callable call")
        if not isinstance(self.context, bool):
            raise ValueError(f"tool {self.name} context must be True or False")
        if self.timeout is not None:
            if not self.context:
                raise ValueError(f"tool {self.name} timeout needs context=True")
            if (
                not isinstance(self.timeout, (int, float))
                or isinstance(self.timeout, bool)
                or not math.isfinite(self.timeout)
                or self.timeout <= 0
            ):
                raise ValueError(
                    f"tool {self.name} timeout must be a positive finite number"
                )
        # Refused now, not at the first call: a schema nare cannot enforce would
        # otherwise fail inside the run.
        try:
            check_supported(self.input_schema)
        except UnsupportedSchema as exc:
            raise ValueError(f"tool {self.name} input_schema: {exc}") from exc


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


async def _invoke(function: Callable[..., Any], *args: Any) -> Any:
    if inspect.iscoroutinefunction(function):
        value = await function(*args)
    else:
        value = await asyncio.to_thread(function, *args)
    if inspect.isawaitable(value):
        value = await value
    return value


# The event loop holds tasks weakly, so a call nare stopped waiting for is kept here.
_calls: set[asyncio.Task[Any]] = set()


def _ended(task: asyncio.Task[Any]) -> None:
    _calls.discard(task)
    if not task.cancelled():
        # Retrieved, or asyncio would log a late failure's text.
        task.exception()


async def _finished(
    tool: Tool, args: dict[str, Any], context: CallContext
) -> asyncio.Task[Any] | None:
    """The call's task once it ended in time, or None when its deadline passed.
    A call that did not end is told to stop, at its deadline or when the run is
    cancelled, and its result is never read.
    """
    task = asyncio.create_task(_invoke(tool.call, args, context))
    _calls.add(task)
    task.add_done_callback(_ended)
    try:
        done, _ = await asyncio.wait({task}, timeout=tool.timeout)
        return task if done and not context.cancelled else None
    finally:
        if not task.done():
            context._stop.set()
            task.cancel()
            await asyncio.wait({task}, timeout=CLEANUP_WAIT)


def as_external(tool: Tool, session_id: str = "") -> ExternalTool:
    """The policy's form of a caller tool: its schema, its call, and its
    argument check, which dispatch runs before approval.
    """

    async def classified_call(
        args: dict[str, Any], call_id: str | None = None
    ) -> CallerResult:
        try:
            if tool.context:
                deadline = (
                    None if tool.timeout is None else time.monotonic() + tool.timeout
                )
                context = CallContext(session_id, call_id or None, deadline)
                task = await _finished(tool, args, context)
                if task is None:
                    return CallerResult(
                        f"timed out after {tool.timeout:g} seconds; {UNKNOWN_EFFECT}",
                        True,
                        ToolOutcome("timed_out"),
                    )
                if task.cancelled():
                    # The function cancelled itself; the run was not cancelled.
                    return CallerResult(
                        "CancelledError: ", True, ToolOutcome("unexpected_error")
                    )
                value = task.result()
            else:
                value = await _invoke(tool.call, args)
        except ToolError as exc:
            return CallerResult(str(exc), True, ToolOutcome("caller_error", exc.code))
        except Exception as exc:
            return CallerResult(
                f"{type(exc).__name__}: {exc}", True, ToolOutcome("unexpected_error")
            )
        return CallerResult(_as_text(value), False, ToolOutcome("ok"))

    async def call(args: dict[str, Any]) -> tuple[str, bool]:
        result = await classified_call(args)
        return result.text, result.failed

    def arguments(args: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        return check_arguments(tool.name, tool.input_schema, args)

    return ExternalTool(
        schema={
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.input_schema,
        },
        call=call,
        source="caller",
        arguments=arguments,
        classified_call=classified_call,
        context=tool.context,
    )


def external_tools(tools: Iterable[Tool], session_id: str) -> dict[str, ExternalTool]:
    """Every caller tool in the policy's form. A name registered twice is
    refused, because the model could not tell the two apart.
    """
    external: dict[str, ExternalTool] = {}
    for tool in tools:
        if not isinstance(tool, Tool):
            raise TypeError("tools must be nare.Tool values")
        if tool.name in external:
            raise ValueError(f"tool {tool.name} is registered twice")
        external[tool.name] = as_external(tool, session_id)
    return external


def _kill_group(process: asyncio.subprocess.Process) -> None:
    # Own group, so a command's children die with it rather than keeping the
    # pipes open.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


async def _run_command(
    command: Sequence[str],
    payload: bytes,
    *,
    timeout: float,
    root: Path | None,
    credentials: bool,
    failure: type[Exception],
) -> tuple[int, bytes, bytes]:
    """Run a caller's argv, no shell, with `payload` on stdin, in `root` when
    there is one, in its own process group, with nare's environment minus the
    provider credentials unless `credentials`. A command that cannot start or
    runs past `timeout` raises `failure`, killed with its group first. A
    cancelled run (a quit, an interrupt, a deadline) kills the group too, so
    the command never outlives it, then passes the cancellation on.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=None if root is None else str(root.resolve()),
            env=_shell_env(credentials),
            start_new_session=True,
        )
    except OSError as exc:
        raise failure(f"cannot start {command[0]}: {exc.strerror}") from None
    try:
        out, err = await asyncio.wait_for(process.communicate(payload), timeout)
    except TimeoutError:
        _kill_group(process)
        await process.wait()
        raise failure(f"timed out after {timeout:g} seconds") from None
    except asyncio.CancelledError:
        _kill_group(process)
        # Reaped, bounded, so the cancellation is not held up by the process.
        with suppress(Exception):
            await asyncio.wait_for(process.wait(), 5)
        raise
    return process.returncode or 0, out, err


def _command_call(
    command: Sequence[str], timeout: float, root: Path | None, credentials: bool
) -> Callable[[dict[str, Any]], Awaitable[str]]:
    """The call a command tool runs: the arguments as JSON on stdin, the result
    on stdout. No shell, so the argv is exactly what the caller wrote. The
    environment is nare's minus the provider credentials, as bash's is.
    """

    async def call(args: dict[str, Any]) -> str:
        code, out, err = await _run_command(
            command,
            json.dumps(args).encode("utf-8"),
            timeout=timeout,
            root=root,
            credentials=credentials,
            failure=ToolError,
        )
        text = out.decode("utf-8", "replace")
        if code != 0:
            detail = err.decode("utf-8", "replace").strip() or text.strip()
            status = f"exit status {code}"
            raise ToolError(f"{status}: {detail}" if detail else status)
        return text

    return call


# What of a failing check command's output its error quotes.
_CHECK_DETAIL_CHARS = 2000


class CheckCommandFailed(Exception):
    """The check command did not give a verdict: it exited non-zero, timed out,
    or printed something other than a JSON list of errors. The run ends as it
    does when a Python check raises (#296)."""


def parse_check_command(text: str, *, flag: str = "--check-command") -> list[str]:
    """The argv `--check-command` names: a JSON array of non-empty strings, run
    without a shell. Anything else is refused before the run starts."""
    try:
        argv = json.loads(text)
    except ValueError:
        argv = None
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(part, str) and part for part in argv)
    ):
        raise ValueError(
            f"{flag} takes a JSON array of non-empty strings, the argv "
            'to run without a shell, such as \'["python3", "check.py"]\''
        )
    return argv


def check_file_in_roots(
    argv: Sequence[str], *, cwd: Path, roots: Sequence[Path], path: str | None
) -> tuple[str, Path] | None:
    """The first argv word that names an existing file inside one of `roots`,
    with that file's path, or None (#344).

    A word names a file the way the check would use it: a first word without a
    slash is the program found on `path` (a PATH value, its relative entries
    taken in `cwd`), any other word is a path relative to `cwd`, where the check
    runs, and an option's `--name=value` names its value too. A file counts when
    it is in a root with links followed, or when its own spelling is: a link in
    a root can be replaced by the model, so a script it reaches is no safer.
    Roots are compared by identity, not spelling, so a case-insensitive file
    system or a linked root cannot hide one. A word that names no file is not a
    path here.
    """
    base = cwd.absolute()
    root_ids = {_file_id(root) for root in roots} - {None}
    for n, word in enumerate(argv):
        for named in _named_files(word, program=n == 0, base=base, path=path):
            inside = _inside(named, root_ids)
            if inside is not None:
                return word, inside
    return None


def _named_files(
    word: str, *, program: bool, base: Path, path: str | None
) -> Iterator[Path]:
    """The existing files one argv word can name, as absolute paths."""
    if program and os.sep not in word:
        entries = (path if path is not None else os.defpath).split(os.pathsep)
        # An empty or relative PATH entry is taken in the check's directory,
        # as the program is looked up there.
        search = os.pathsep.join(str(base / entry) for entry in entries)
        found = shutil.which(word, path=search)
        spellings = [] if found is None else [found]
    else:
        spellings = [word]
        if word.startswith("-") and "=" in word:
            spellings.append(word.split("=", 1)[1])
    for spelling in spellings:
        named = Path(spelling)
        if not named.is_absolute():
            named = base / named
        try:
            if named.is_file():
                yield Path(os.path.abspath(named))
        except (OSError, ValueError):
            # A word no file system path can be (a NUL, a name too long).
            continue


def _inside(named: Path, root_ids: set[tuple[int, int] | None]) -> Path | None:
    """`named`, links followed or as spelled, when it lies under a root."""
    try:
        reached = named.resolve()
    except (OSError, RuntimeError):
        reached = named
    for candidate in (reached, named):
        if any(_file_id(folder) in root_ids for folder in candidate.parents):
            return candidate
    return None


def _file_id(path: Path) -> tuple[int, int] | None:
    """The device and inode `path` reaches, or None when it reaches nothing."""
    try:
        found = path.stat()
    except (OSError, ValueError):
        return None
    return found.st_dev, found.st_ino


def _check_error_shape(n: int, item: Any) -> None:
    """Refuse an item of a check command's list that is not an error, so a
    malformed verdict ends the run with a reason, not a mangled correction."""
    if isinstance(item, str):
        return
    if not isinstance(item, dict):
        raise CheckCommandFailed(f"error {n} is not a string or an object")
    for key in ("code", "message"):
        if not isinstance(item.get(key), str):
            raise CheckCommandFailed(f"error {n} has no string {key}")
    location = item.get("location", [])
    if not isinstance(location, list) or not all(
        isinstance(part, (str, int)) and not isinstance(part, bool) for part in location
    ):
        raise CheckCommandFailed(
            f"error {n} location is not a list of keys and indexes"
        )
    if item.get("guidance") is not None and not isinstance(item["guidance"], str):
        raise CheckCommandFailed(f"error {n} guidance is not a string")


def command_check(
    command: Sequence[str], *, timeout: float, root: Path | None
) -> Callable[[Any, list[dict[str, Any]]], Awaitable[list[Any]]]:
    """A caller check the command line runs (#296), with the two-argument shape
    of a Python check.

    The command gets one JSON object on stdin, `{"answer": ..., "reads": [...]}`,
    and prints a JSON list of errors: mappings with `code` and `message`, and
    optional `location` and `guidance`, or plain strings. An empty list passes.
    It runs in `root` when there is one, in its own process group, with nare's
    environment minus the provider credentials, as a command tool does. A
    non-zero exit, a timeout or output that is not a list raises
    CheckCommandFailed; a cancellation kills the group and passes through.
    """
    refuse_on_windows("a check command")
    argv = list(command)

    async def check(answer: Any, reads: list[dict[str, Any]]) -> list[Any]:
        code, out, err = await _run_command(
            argv,
            json.dumps({"answer": answer, "reads": reads}).encode("utf-8"),
            timeout=timeout,
            root=root,
            credentials=False,
            failure=CheckCommandFailed,
        )
        if code != 0:
            detail = err.decode("utf-8", "replace").strip()[:_CHECK_DETAIL_CHARS]
            status = f"exit status {code}"
            raise CheckCommandFailed(f"{status}: {detail}" if detail else status)
        try:
            found = json.loads(out.decode("utf-8", "replace"))
        except ValueError:
            raise CheckCommandFailed("stdout is not JSON") from None
        if not isinstance(found, list):
            raise CheckCommandFailed("stdout is not a JSON list of errors")
        for n, item in enumerate(found):
            _check_error_shape(n, item)
        return found

    return check


def command_verifier(
    command: Sequence[str], *, timeout: float, root: Path, extra_roots: Sequence[Path]
) -> Callable[[Any, list[dict[str, Any]]], Awaitable[list[str]]]:
    """Exit zero passes. A normal nonzero exit requests a repair."""
    refuse_on_windows("a verify command")
    argv = list(command)
    if any("\x00" in arg for arg in argv):
        raise ValueError("--verify-command arguments cannot contain NUL")

    def validate_location() -> None:
        found = check_file_in_roots(
            argv, cwd=root, roots=[root, *extra_roots], path=os.environ.get("PATH")
        )
        if found:
            raise ValueError(
                f"--verify-command names {found[1]} inside the workspace. "
                "Keep the verifier outside the working roots."
            )

    validate_location()

    async def verify(answer: Any, reads: list[dict[str, Any]]) -> list[str]:
        # The model may have created a file or replaced a link since setup.
        validate_location()
        code, out, err = await _run_command(
            argv,
            json.dumps({"answer": answer, "reads": reads}).encode("utf-8"),
            timeout=timeout,
            root=root,
            credentials=False,
            failure=CheckCommandFailed,
        )
        if code == 0:
            return []
        if code < 0:
            raise CheckCommandFailed(f"verifier killed by signal {-code}")
        # Redact before clipping so the cut cannot remove a key's prefix.
        detail = redact((err or out).decode("utf-8", "replace").strip())
        return [f"verifier exited {code}: {detail[-_CHECK_DETAIL_CHARS:]}"]

    return verify


def command_tools(
    value: Any, *, root: Path | None = None, credentials: bool = False
) -> list[Tool]:
    """The tools a command-line file declares: an object keyed by tool name.

    Each entry has `description`, `input_schema`, `command` (an argv) and an
    optional `timeout` in seconds. Raises ValueError for anything malformed,
    before any run starts.
    """
    refuse_on_windows("command tools")
    if not isinstance(value, dict):
        raise ValueError("command tools must be an object keyed by tool name")
    tools: list[Tool] = []
    for name, config in value.items():
        if not isinstance(config, dict) or set(config) - _COMMAND_KEYS:
            raise ValueError(f"invalid command tool configuration for {name}")
        command = config.get("command")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) and part for part in command)
        ):
            raise ValueError(f"command for {name} must be a nonempty list of strings")
        timeout = config.get("timeout", COMMAND_TIMEOUT_DEFAULT)
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError(f"timeout for {name} must be a positive finite number")
        tools.append(
            Tool(
                name=name,
                description=config.get("description", ""),
                input_schema=config.get("input_schema", {}),
                call=_command_call(command, float(timeout), root, credentials),
            )
        )
    return tools
