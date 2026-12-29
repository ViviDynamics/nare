"""Optional final-state checks. No verifier or file snapshot is resumed."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from io import BufferedReader
from pathlib import Path
from typing import TYPE_CHECKING

from nare.unsupported import refuse_on_windows

if TYPE_CHECKING:
    from nare.loop import Check


@contextmanager
def _regular_file(root: Path, name: str) -> Iterator[BufferedReader]:
    """Open each component relative to its parent without following symlinks."""
    if not isinstance(name, str):
        raise ValueError("expected a relative filename")
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("expected a relative file below the root")
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, directory)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, directory, dir_fd=parent)
            os.close(parent)
            parent = child
        # A pipe in place of a file must not hang the final check.
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
    finally:
        os.close(parent)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _fingerprint(root: Path, name: str) -> tuple[int, bytes]:
    with _regular_file(root, name) as stream:
        mode = os.fstat(stream.fileno()).st_mode
        return stat.S_IMODE(mode), hashlib.file_digest(stream, "sha256").digest()


def current_digest(path: Path) -> str | None:
    """Hash a resolved absolute file. Missing files, links and pipes fail closed."""
    if sys.platform == "win32":
        # No O_NOFOLLOW there: a path that resolves elsewhere holds a link.
        try:
            if path.resolve() != path or not path.is_file():
                return None
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except (ValueError, OSError, RuntimeError):
            return None
    try:
        return _fingerprint(Path(path.anchor), str(path.relative_to(path.anchor)))[
            1
        ].hex()
    except (ValueError, OSError):
        return None


def validate_files(root: Path, names: Sequence[str]) -> None:
    """Reject bad CLI paths before constructing a transport. Hash only at run."""
    for name in names:
        try:
            with _regular_file(root, name):
                pass
        except (ValueError, OSError) as exc:
            raise ValueError(f"--require-unchanged {name}: {exc}") from exc


@dataclass(frozen=True)
class WorkCheck:
    root: Path
    identity: os.stat_result
    before: dict[str, tuple[int, bytes]]
    verify: Check | None

    @classmethod
    def start(cls, root: Path, names: Sequence[str], verify: Check | None) -> WorkCheck:
        if verify is not None and not callable(verify):
            raise ValueError("verify must be a callable")
        if names:
            refuse_on_windows("require_unchanged")
        identity = root.lstat()
        before = {}
        for name in names:
            try:
                before[name] = _fingerprint(root, name)
            except (ValueError, OSError) as exc:
                raise ValueError(f"--require-unchanged {name}: {exc}") from exc
        return cls(root, identity, before, verify)

    def check_root(self) -> None:
        # Also cover an implicit working directory and a different directory
        # put back at the same path. Neither should supply a passing verdict.
        if not os.path.samestat(self.identity, self.root.lstat()):
            raise ValueError("verification root changed during the run")

    def changed(self) -> list[str]:
        self.check_root()
        changed = []
        for name, original in self.before.items():
            try:
                if _fingerprint(self.root, name) == original:
                    continue
            except (ValueError, OSError):
                pass
            changed.append(name)
        self.check_root()
        return changed
