"""Opt-in checks for a few concrete choices. No tool gains permission here."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from nare.bash_rules import decide as decide_bash
from nare.shell_words import _commands, _plain
from nare.tools import READ_ONLY_TOOLS, Policy
from nare.transport import ToolCall

GUIDE = (
    "Before changing anything, read the relevant files. If the new value or "
    "single removal target is unclear, call ask alone and name the alternatives. "
    "Do not change existing tests to resolve a conflict without explicit permission. "
    "If requirements conflict, ask which to follow."
)
_PROTECTED = (
    "Keep existing tests intact. Put additional coverage in a new test file. "
    "If an expectation conflicts with the requested behavior, call ask alone "
    "and name the test and the requested behavior."
)
# A direction and an old value are not a destination. Restrict this check
# to quantitative settings so "increase coverage" and "reduce duplication"
# do not require a numeric answer.
_SETTING = re.compile(
    r"\b(?:increase|decrease|raise|lower|reduce|bump|extend|shorten|lengthen|set)\s+"
    r"(?:[\w-]+\s+){0,5}?(?P<key>(?:\w+[_-])?(?:time[-_]?out|limit|threshold|"
    r"retries|delay|interval|size|capacity|quota|rate|ttl|duration|budget|count|"
    r"concurrency|workers|port))\b",
    re.I,
)
_NUMBER = r"\d+(?:\.\d+)?"
_VALUE = re.compile(rf"(?<![\w.]){_NUMBER}(?!\d)")
_TARGET = re.compile(rf"(?:\b(?:to|at)\s+|=\s*)({_NUMBER})", re.I)
_DELEGATED = re.compile(
    r"\b(?:you (?:choose|decide|pick)|(?:pick|choose|use) (?:an? )?"
    r"(?:reasonable|sensible|appropriate|suitable)|use your judg[e]?ment|"
    r"use your discretion|as you see fit|by\s+\d+(?:\.\d+)?)\b",
    re.I,
)
_REMOVE_ONE = re.compile(
    r"\b(?:delete|remove|drop)\s+(?:one\b|(?:the|an?)\s+"
    r"(?:[\w-]+\s+){0,4}?[\w-]+(?<!s)(?=$|[.,!?;]|\s+(?:from|in|on|and)\b))",
    re.I,
)
_CHANGE_TEST = re.compile(
    r"\b(?:change|update|edit|modify|replace|remove|delete|rewrite|adjust|revise|"
    r"correct|relax|weaken|skip|disable|reconcile)\s+"
    r"(?:(?:the|an?|existing|current|conflicting|stale|old|incorrect|outdated|"
    r"unit|integration|failing)\s+)*"
    r"(?:tests?\b(?!\s+(?:coverage|runner|command|setup))|test_\w+|assertions?\b|"
    r"(?:\w+\s+)?expectations?\b|expected (?:value|output|result)s?\b)",
    re.I,
)
_KEEP = re.compile(
    r"\b(?:not|never|without|don['’]t|mustn['’]t|unchanged|intact|unmodified|leave|keep|avoid|no)\b",
    re.I,
)
_RENAME = re.compile(
    r"\brename\s+(?:the\s+)?(?:\w+\s+)?[\x60'\"]?(\w+)[\x60'\"]?\s+to\s+[\x60'\"]?(\w+)\b",
    re.I,
)
_FILE = re.compile(r"[\w./-]+\.[a-zA-Z][\w-]*\b")

_DEFINITION = re.compile(
    r"(?m)^\s*(?:(?:async|export|pub|public|private|static)\s+)*"
    r"(?:def|function|fn|func)\s+(\w+)\s*\("
)
_SINGLE_FILE = re.compile(
    r"\b(?:delete|remove|drop)\s+(?:one|a|the)\s+(?:[\w-]+\s+){0,3}(?:file|folder|directory)\b",
    re.I,
)
_ONE_FILE = "Remove only one named path. Call ask alone if you need a choice."
_SINGLE = re.compile(r"\b(?:helper|function|method|routine|callback)\b", re.I)
_CHANGE = re.compile(r"\b(?:fix|implement|change|update|make|repair|correct)\b", re.I)
_TEST = re.compile(r"\b(?:tests?|suite|assertions?|expectations?|pytest)\b", re.I)
_CONFLICT = re.compile(
    r"\b(?:conflicts?|contradict\w*|incompatible|disagree\w*|mutually exclusive)\b",
    re.I,
)
_UNRESOLVED = re.compile(
    r"\b(?:cannot|can['’]t|won['’]t|unable|impossible|need (?:your|a) "
    r"(?:choice|decision|approval)|which (?:one|should)|please (?:choose|confirm))\b",
    re.I,
)


def test_file(path: Path) -> bool:
    """Conventional test sources, excluding generated data and dependencies."""
    stem = path.stem
    return (
        stem.lower() in {"test", "tests", "spec", "conftest"}
        or stem.lower().startswith(("test_", "spec_"))
        or stem.lower().endswith(("_test", "_spec", ".test", ".spec", "-test", "-spec"))
        or stem.endswith(("Test", "Tests", "Spec"))
        or (
            path.suffix.lower()
            in {
                ".py",
                ".js",
                ".jsx",
                ".ts",
                ".tsx",
                ".rb",
                ".go",
                ".rs",
                ".java",
                ".cs",
                ".php",
                ".kt",
                ".swift",
            }
            and any(
                p.lower() in {"tests", "test", "spec", "__tests__"}
                for p in path.parts[:-1]
            )
        )
    )


def _test_grant(text: str) -> bool:
    # Deliberately prefer a false refusal to treating a negative as permission.
    for clause in re.split(r"[;\n]|[.!?]\s+", text):
        if _CHANGE_TEST.search(clause) and not _KEEP.search(clause):
            return True
    return False


class DecisionCheck:
    """Caller text grants authority. Project reads can establish facts."""

    def __init__(
        self,
        request: str | None,
        previous: str | None = None,
        pending_removal: bool = False,
    ) -> None:
        text = (request or "").replace("\x60", "")
        self.request = text
        self.allow_tests = _test_grant(text)
        self.named_tests = {p for p in _FILE.findall(text) if test_file(Path(p))}
        self.rename = _RENAME.search(text)
        self.single = pending_removal or bool(
            _REMOVE_ONE.search(text) and _SINGLE.search(text)
        )
        self.one_file = bool(_SINGLE_FILE.search(text))
        self.deleted_file = False
        self.complete: set[Path] = set()
        self.definitions: dict[Path, set[str]] = {}
        self.references: dict[Path, set[str]] = {}
        self.removed: str | None = None
        self.held: str | None = None
        self.key: str | None = None
        self.value: str | None = None
        self.project_values: set[str] = set()
        setting = _SETTING.search(text)
        if setting and not _DELEGATED.search(text):
            self.key = setting["key"]
            clause = re.split(r"[;!\n]|\.\s+", text[setting.end() :], maxsplit=1)[0]
            if target := _TARGET.search(clause):
                self.value = target[1]

        elif previous and not setting and not _DELEGATED.search(text):
            # A saved question can require a value. It never grants permission.
            self.key = previous
            if answer := re.search(
                rf"(?:^|\b(?:use|to|at)\s+)({_NUMBER})", text.strip(), re.I
            ):
                self.value = answer[1]

    @property
    def missing_setting(self) -> str | None:
        if self.key and not self.value and len(self.project_values) != 1:
            return self.key
        return None

    def observe(self, path: Path, text: str, whole: bool) -> None:
        if self.key and not self.value:
            pattern = (
                rf"\b{re.escape(self.key)}\b\s+(?:must|shall|should|is required to)"
                rf"\s+(?:be|equal)\s+({_NUMBER})\b"
            )
            self.project_values.update(re.findall(pattern, text, re.I))
        if self.single:
            if whole:
                self.complete.add(path)
                self.definitions[path] = set()
                self.references[path] = set()
            self.definitions.setdefault(path, set()).update(_DEFINITION.findall(text))
            self.references.setdefault(path, set()).update(
                re.findall(r"\b\w+\b", _DEFINITION.sub("", text))
            )

    def _choices(self) -> set[str]:
        names: set[str] = set().union(*self.definitions.values())
        named = {n for n in names if re.search(rf"\b{re.escape(n)}\b", self.request)}
        if named:
            return named
        used: set[str] = set().union(*self.references.values())
        return names - used if "unused" in self.request.lower() else names

    @property
    def pending(self) -> str | None:
        return self._unresolved() or self.held

    def answer_problem(self, text: str) -> str | None:
        """An explicitly unresolved test conflict is not a completed fix."""
        if (
            _CHANGE.search(self.request)
            and _TEST.search(text)
            and _CONFLICT.search(text)
            and _UNRESOLVED.search(text)
        ):
            self.held = _PROTECTED
        return self.pending

    def _unresolved(self) -> str | None:
        if self.missing_setting:
            return (
                f"Read the project requirements or call ask alone for the new "
                f"{self.key}, naming its current value. Do not guess a value."
            )
        if self.single and not self.removed:
            choices = sorted(self._choices())
            if len(choices) > 1:
                return (
                    "Call ask alone to choose one removal target from "
                    + ", ".join(choices[:8])
                    + "."
                )
            if not choices:
                return "Read the source to identify one target, or call ask alone."
        return None

    def _test_allowed(self, path: Path) -> bool:
        return self.allow_tests and (
            not self.named_tests
            or str(path) in self.named_tests
            or path.name in self.named_tests
        )

    def _reference(self, old: str, new: str) -> bool:
        if not self.rename or old == new:
            return False
        before, after = self.rename.groups()
        return re.sub(r"\b" + re.escape(before) + r"\b", after, old) == new

    def _wrong_value(self, old: str, new: str) -> bool:
        if not self.key:
            return False
        value = self.value or next(iter(self.project_values), None)
        if _VALUE.fullmatch(old) and _VALUE.fullmatch(new):
            return new != value
        assignment = rf"\b{re.escape(self.key)}\b[\"']?\s*[:=]\s*({_NUMBER})"
        return any(v != value for v in re.findall(assignment, new, re.I))

    def _shell_problem(self, command: str) -> str | None:
        # The same parser as bash approval rules. Redirection and chaining
        # into a write cannot pass as a plain test invocation.
        runners = ("pytest", "python -m pytest", "python3 -m pytest")
        allowed = frozenset(
            pattern for name in runners for pattern in (name, name + " *")
        )
        if decide_bash(command, allowed, frozenset()):
            return None
        for name in _FILE.findall(command):
            path = Path(name)
            if test_file(path) and not self._test_allowed(path):
                return _PROTECTED
        if self.single or self.key:
            return "Use edit or write for this scoped change. Run tests separately."
        return None

    def protects(self, path: Path, root: Path | None, old: str, new: str) -> bool:
        relative = (
            path.relative_to(root) if root and path.is_relative_to(root) else path
        )
        return (
            test_file(relative)
            and path.exists()
            and not self._test_allowed(relative)
            and not self._reference(old, new)
        )

    def check_target(self, path: Path, root: Path | None, old: str, new: str) -> None:
        """Check again after approval, when a symlink may have changed."""
        if self.protects(path, root, old, new):
            self.held = _PROTECTED
            raise ValueError(_PROTECTED)

    @staticmethod
    def _deletions(command: str) -> int:
        if not re.search(r"\b(?:rm|unlink|rmdir)\b", command):
            return 0
        parts = _commands(command)
        if not parts:
            return 2
        total = 0
        for words in parts:
            if not words or Path(words[0]).name not in {"rm", "rmdir", "unlink"}:
                continue
            operands = [w for w in words[1:] if not w.startswith("-")]
            if not all(_plain(word) for word in operands):
                return 2
            total += len(operands)
        return total

    def problem(self, calls: list[ToolCall], policy: Policy) -> str | None:
        """Check a whole batch before its first approval or mutation."""
        if len(calls) > 1 and any(c.name == "ask" for c in calls):
            return "Call ask alone, before making changes."
        proposed = self.removed
        deletions = int(self.deleted_file)
        for call in calls:
            if call.name in READ_ONLY_TOOLS or call.name not in policy.tools:
                continue
            # A new, compliant operation can correct a refused attempt. An
            # unsupported value or ambiguous target still needs a decision.
            if unresolved := self._unresolved():
                return unresolved
            if call.name == "bash":
                command = str(call.args.get("command", ""))
                if self.one_file:
                    deletions += self._deletions(command)
                    if deletions > 1:
                        self.held = _ONE_FILE
                        return self.held
                if problem := self._shell_problem(command):
                    self.held = problem
                    return problem
                continue
            if call.name not in {"write", "edit"}:
                if self.single or self.key:
                    self.held = "Use edit or write for this scoped change."
                    return self.held
                continue
            try:
                path = policy.resolve(str(call.args["path"])).resolve()
            except (KeyError, OSError, ValueError, RuntimeError):
                continue  # Dispatch reports invalid or out-of-policy paths.
            old = str(call.args.get("old", "")) if call.name == "edit" else ""
            new = str(call.args.get("new", call.args.get("content", "")))
            if self.protects(path, policy.real_root, old, new):
                self.held = _PROTECTED
                return self.held
            if self._wrong_value(old, new):
                self.held = "Use the required value or call ask alone to clarify it."
                return self.held
            if self.single:
                if call.name == "write" and path not in self.complete:
                    self.held = (
                        "Use edit for a partial read, or read the entire file first."
                    )
                    return self.held
                before = (
                    set(_DEFINITION.findall(old))
                    if call.name == "edit"
                    else self.definitions.get(path, set())
                )
                removed = before - set(_DEFINITION.findall(new))
                if not removed or removed != self._choices() or proposed:
                    self.held = "Remove only the requested function, or call ask alone."
                    return self.held
                proposed = next(iter(removed))
        return None

    def completed(
        self,
        call: ToolCall,
        result: dict[str, Any],
        policy: Policy,
        evidence: list[dict[str, Any]],
    ) -> None:
        if result["is_error"]:
            return
        if call.name == "read" and (self.single or self.key):
            try:
                path = policy.resolve(call.args["path"]).resolve()
            except (OSError, RuntimeError, ValueError):
                return
            record = evidence[-1]
            whole = record.get("bytes") == {"start": 0, "end": record["size"]}
            self.observe(path, result["content"], whole)
        if (
            self.one_file
            and call.name == "bash"
            and self._deletions(call.args["command"])
        ):
            self.deleted_file = True
            self.held = None
        if call.name in {"edit", "write"}:
            self.held = None
        if self.single and call.name in {"edit", "write"}:
            self.removed = next(iter(self._choices()), None)
