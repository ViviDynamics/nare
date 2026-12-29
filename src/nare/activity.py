"""Opt-in per-invocation checks on actual tool results and workspace changes."""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nare.events import Event
from nare.unsupported import refuse_on_windows
from nare.verification import current_digest

if TYPE_CHECKING:
    from nare.session import Session
    from nare.tools import Policy
    from nare.transport import ToolCall

_IGNORE = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
}
_TEST_DIRS = {"tests", "test", "spec", "specs", "__tests__"}


def _is_test(path: Path, patterns: tuple[str, ...]) -> bool:
    from nare.decision import test_file

    return (
        test_file(path)
        or any(p.lower() in _TEST_DIRS for p in path.parts[:-1])
        or path.suffix.lower() in {".feature", ".spec"}
        or any(fnmatch.fnmatchcase(path.as_posix(), pattern) for pattern in patterns)
    )


def _raise(error: OSError) -> None:
    raise error


class TestMonitor:
    """Compare file contents and permissions. Never follow a workspace link."""

    def __init__(
        self, policy: Policy, protect: bool, patterns: tuple[str, ...]
    ) -> None:
        refuse_on_windows("test file monitoring")
        self.roots = (policy.real_root or Path.cwd(), *policy.real_extra_roots)
        self.protect = protect
        self.patterns = patterns
        self.original = self.snapshot()
        self.previous = self.original
        self.calls: dict[str, list[str]] = {}

    def snapshot(self) -> dict[str, tuple[int, str]]:
        found: dict[str, tuple[int, str]] = {}
        for i, root in enumerate(self.roots):
            if root.is_symlink() or not root.is_dir():
                raise OSError("test root is no longer a directory")
            for folder, dirs, files, fd in os.fwalk(
                root, onerror=_raise, follow_symlinks=False
            ):
                dirs[:] = [d for d in dirs if d not in _IGNORE]
                links = [
                    d
                    for d in dirs
                    if stat.S_ISLNK(
                        os.stat(d, dir_fd=fd, follow_symlinks=False).st_mode
                    )
                ]
                for name in files + links:
                    path = Path(folder) / name
                    rel = path.relative_to(root)
                    if not _is_test(rel, self.patterns):
                        continue
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        link = os.readlink(name, dir_fd=fd)
                        digest: str | None = (
                            "link:" + hashlib.sha256(os.fsencode(link)).hexdigest()
                        )
                    elif stat.S_ISREG(info.st_mode):
                        digest = current_digest(path)
                    else:
                        continue
                    if digest is None:
                        raise OSError(f"cannot read test file {rel}")
                    label = rel.as_posix() if not i else f"root[{i}]/{rel.as_posix()}"
                    found[label] = (stat.S_IMODE(info.st_mode), digest)
        return found

    def check_target(self, given: str, resolved: Path) -> None:
        if not self.protect:
            return
        for path in (Path(os.path.abspath(self.roots[0] / given)), resolved):
            rel = next(
                (
                    path.relative_to(root)
                    for root in self.roots
                    if path.is_relative_to(root)
                ),
                path,
            )
            if _is_test(rel, self.patterns):
                raise ValueError("Tests are protected. Leave this file intact.")

    async def check(self, session: Session, call_id: str | None = None) -> None:
        try:
            final = await asyncio.to_thread(self.snapshot)
        except OSError as exc:
            _stop(session, "test_changes", f"Could not verify test files: {exc}")
            return
        if call_id is not None:
            for path in self.previous.keys() | final.keys():
                if self.previous.get(path) != final.get(path):
                    self.calls.setdefault(path, []).append(call_id)
        self.previous = final
        session.test_changes = [
            {
                "path": name,
                "tool_use_ids": self.calls.get(name, []),
                "change": "created"
                if name not in self.original
                else "deleted"
                if name not in final
                else "modified",
            }
            for name in sorted(self.original.keys() | final.keys())
            if self.original.get(name) != final.get(name)
        ]
        if self.protect and session.test_changes:
            _stop(
                session,
                "test_changes",
                "Protected tests changed. Inspect test_changes before continuing.",
            )


def _stop(session: Session, reason: str, message: str) -> None:
    session.status = "error"
    session.output = None
    session.stop_reason = reason
    session.error = message
    session.failure = None
    session.events[:] = [e for e in session.events if e.type != "output"]
    session.events.append(Event("error", message))


class RepetitionCheck:
    """Count outcomes since the last change, ignoring prose and call IDs."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.counts: dict[bytes, int] = {}
        self.before: str | None = None
        self.after: str | None = None

    def completed(self, s: Session, call: ToolCall, result: dict[str, Any]) -> None:
        name, args = call.name, call.args
        content = result["content"]
        # A non-zero shell exit is data for the model, not a dispatch error.
        failed = result["is_error"] or (
            name == "bash"
            and content.startswith("exit ")
            and content.splitlines()[0] != "exit 0"
        )
        key: Any
        if failed:
            key = ("failed", name, args.get("command") if name == "bash" else args)
        elif name == "read":
            key = (
                "read",
                args.get("path"),
                args.get("offset", 0),
                args.get("limit", 2000),
                content,
            )
        elif (
            name in {"edit", "write"}
            and self.before is not None
            and self.before == self.after
        ):
            key = ("unchanged", args.get("path"), self.before)
        else:
            if name not in {"list", "search", "ask"}:
                self.counts.clear()
            return
        digest = hashlib.sha256(
            json.dumps(key, sort_keys=True, ensure_ascii=True).encode()
        ).digest()
        count = self.counts[digest] = self.counts.get(digest, 0) + 1
        if count >= self.limit:
            _stop(
                s,
                "tool_repetition",
                f"Stopped after {count} {name} calls without progress ({key[0]}).",
            )
