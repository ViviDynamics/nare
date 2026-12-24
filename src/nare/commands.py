"""Check explicit shell instructions in the caller's current request.

The model still supplies each command. These checks catch common mistakes,
not arbitrary shell rewrites. Permissions and sandboxing remain independent.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from nare.shell_words import _commands
from nare.tools import READ_ONLY_TOOLS
from nare.transport import ToolCall

_RUN = re.compile(
    r"\b(?:run(?:ning)?|execut(?:e|ing))\s+"
    r"(?P<exact>(?:exactly|verbatim|(?:(?:the|this) )?exact command):?\s+)?"
    r"(?P<quote>['`\"])(?P<command>[^\r\n]+?)(?P=quote)(?=[\s.,;!?]|$)"
    r"(?P<suffix>\s+(?:exactly|verbatim)\b(?!\s+(?:once|twice|\d)))?",
    re.I,
)
_BEFORE_EDIT = re.compile(r"\bbefore (?:changing|editing|modifying|writing)\b", re.I)
_INDIRECT = re.compile(
    r"\b(?:not|never|avoid|without|don['’]t|mustn['’]t|instead of|example|optionally|"
    r"if|unless|explain|describe|how to|could|might)\b",
    re.I,
)
_TIMEOUT = re.compile(
    r"\s+with (?:the bash tool['’]s |a )?timeout (?:argument )?(?:set to |of )?"
    r"([1-9][0-9]{0,8}) seconds?\b",
    re.I,
)


@dataclass(frozen=True)
class ExactCommand:
    text: str
    first: bool
    timeout: int | None

    def resembles(self, command: str) -> bool:
        """Catch additions to the requested invocation without blocking setup."""
        target = _commands(self.text)
        proposed = _commands(command)
        if not target:
            return self.text.strip() in command
        # Keep subcommands such as "git status" or "python -m pytest"
        # distinct from unrelated setup using the same executable.
        words = target[0]
        while len(words) > 1 and words[-1].startswith("-"):
            words.pop()

        def contains_invocation(script: str) -> bool:
            # For a nested script or syntax the lexer declines (newlines,
            # brace ranges), match whole words without evaluating the script.
            plain = re.sub(r"[\s;|&()<>]+", " ", script)
            return " " + " ".join(words) + " " in f" {plain} "

        if not proposed:
            return contains_invocation(command)
        for part in proposed:
            start = 0
            while start < len(part) and (
                part[start] == "do" or re.match(r"^[a-zA-Z_]\w*=", part[start])
            ):
                start += 1
            if part[start : start + len(words)] == words:
                return True
            if part[0] in {"timeout", "env", "command"} and words[0] in part[1:]:
                return True
            if Path(part[0]).name in {"sh", "bash", "zsh"} and "-c" in part:
                if contains_invocation(" ".join(part[1:])):
                    return True
        return False

    @property
    def hint(self) -> str:
        order = " before other actions" if self.first else ""
        limit = (
            f' Set the separate bash argument "timeout": {self.timeout}.'
            if self.timeout is not None
            else ""
        )
        return (
            f"Run the user's exact command{order}. Copy the quoted text verbatim "
            "into bash's command argument. Do not add pipes, redirects, flags or "
            "shell wrappers." + limit
        )


def _exact_command(request: str, match: re.Match[str]) -> ExactCommand | None:
    """One explicit quoted instruction from this caller, never from tool output."""
    before = re.split(r"[;\n]|[.!?]\s+", request[: match.start()])[-1]
    after = request[match.end() :]
    limit = _TIMEOUT.match(after)
    rest = after[limit.end() :] if limit else after
    if (
        _INDIRECT.search(before)
        or re.match(r"\s+(?:if|unless|as an example|for each)\b", rest, re.I)
        or (
            not limit
            and re.match(r"\s+with (?:the bash tool['’]s |a )?timeout\b", after, re.I)
        )
        or not match["command"].strip()
    ):
        return None
    first = bool(
        re.search(r"\bfirst,?\s*$", before, re.I)
        or re.match(r"\s+first\b", after, re.I)
        or _BEFORE_EDIT.search(before)
        or _BEFORE_EDIT.match(after.lstrip())
    )
    return ExactCommand(match["command"], first, int(limit[1]) if limit else None)


# Only a plain command with a single, final argument varying over a range.
# The explicit separation request is what rules out a pipeline or shell loop.
_SEPARATE = r"(?:separately|individually|one at a time|one by one)"
_SERIES = re.compile(
    r"\b(?:run|execute)\s+(?:exactly\s+)?(?P<quote>['`\"]?)"
    r"(?P<prefix>[\w./-]+(?:[ \t]+[\w./%:+-]+){0,12}?)[ \t]+"
    r"(?P<variable>[a-z])(?P=quote)"
    rf"(?:\s+(?P<mode>{_SEPARATE}))?\s+for each\s+(?P=variable)"
    r"\s+from\s+(?P<start>0|[1-9][0-9]{0,8})"
    r"\s+(?:through|to)\s+(?P<end>0|[1-9][0-9]{0,8})"
    rf"(?:,?\s+(?P<suffix>{_SEPARATE}))?(?=[.:!?;]\s|\s*$|[.:!?;]$)",
    re.I,
)


@dataclass(frozen=True)
class CommandSeries:
    prefix: str
    number: int
    last: int
    sequential: bool
    before_write: bool

    @property
    def text(self) -> str:
        return f"{self.prefix} {self.number}"

    @property
    def hint(self) -> str:
        wait = " Wait for each result before the next call." if self.sequential else ""
        write = " Read all results before writing." if self.before_write else ""
        return (
            f"Use a separate bash call for each number through {self.last}. "
            f"Next command: `{self.text}`. Use the command alone, with no setup, "
            f"pipes, redirects, loops or extra flags.{wait}{write}"
        )

    def advance(self) -> CommandSeries | None:
        return (
            replace(self, number=self.number + 1) if self.number < self.last else None
        )


def _command_series(request: str, match: re.Match[str]) -> CommandSeries | None:
    before = re.split(r"[;\n]|[.!?]\s+", request[: match.start()])[-1]
    mode = match["suffix"] or match["mode"]
    start, end = int(match["start"]), int(match["end"])
    prefix = " ".join(match["prefix"].split())
    if (
        not mode
        or _INDIRECT.search(before)
        or start >= end
        or match["variable"] in prefix.split()
    ):
        return None
    return CommandSeries(
        prefix,
        start,
        end,
        mode.lower().startswith("one "),
        bool(re.search(r"\bread\b[^.!?;\n]{0,100}\bbefore writing\b", request, re.I)),
    )


@dataclass
class CommandCheck:
    """Progress belongs to one invocation, never to the transcript."""

    pending: ExactCommand | CommandSeries | None
    # References to actual blocks, since providers may reuse tool call IDs.
    results: list[dict[str, Any]] = field(default_factory=list, repr=False)

    @classmethod
    def build(cls, request: str | None, *, bash: bool) -> CommandCheck:
        if not bash:
            raise ValueError("--require-commands needs the bash tool")
        text = request or ""
        # An exactly quoted command ending in a variable may itself
        # introduce a range. Count a directive only once at its start.
        ranges = list(_SERIES.finditer(text))
        starts = {m.start() for m in ranges}
        exact = [
            m
            for m in _RUN.finditer(text)
            if (m["exact"] or m["suffix"]) and m.start() not in starts
        ]
        requirement: CommandSeries | ExactCommand | None = None
        if len(ranges) + len(exact) == 1:
            requirement = (
                _command_series(text, ranges[0])
                if ranges
                else _exact_command(text, exact[0])
            )
        if requirement is None:
            raise ValueError(
                "--require-commands needs one exact command or numbered series "
                "in the current prompt"
            )
        return cls(requirement)

    def ran(self, command: str) -> None:
        """Only an actual dispatch consumes a requested command."""
        if self.pending and command == self.pending.text:
            self.pending = (
                self.pending.advance()
                if isinstance(self.pending, CommandSeries)
                else None
            )

    def update(self, previous: ExactCommand | CommandSeries | None) -> str:
        """One instruction after the whole batch, separate from shell output."""
        if not isinstance(previous, CommandSeries) or self.pending is previous:
            return ""
        if self.pending:
            return self.pending.hint
        if previous.before_write:
            return (
                "The command sequence has run. Check the requested output format "
                "before writing. If asked to record lines, copy each entire line "
                "verbatim, including labels, separators and values. Extract a "
                "field alone only when requested."
            )
        return ""

    @staticmethod
    def _series_problem(series: CommandSeries, calls: list[ToolCall]) -> str | None:
        # Simulate the batch without consuming any steps. Even its final
        # result cannot have been read by a write in this same turn.
        step: CommandSeries | None = series
        target = ExactCommand(series.prefix, False, None)
        for call in calls:
            if series.before_write and call.name in ("write", "edit"):
                return series.hint
            if call.name != "bash":
                continue
            command = call.args.get("command")
            if not isinstance(command, str) or not target.resembles(command):
                continue
            if (
                not step
                or command != step.text
                or (series.sequential and step != series)
            ):
                return series.hint
            step = step.advance()
        return None

    def problem(self, calls: list[ToolCall]) -> str | None:
        """Refuse drift before approval. Never substitute a command for the model."""
        expected = self.pending
        if not expected:
            return None
        if isinstance(expected, CommandSeries):
            return self._series_problem(expected, calls)
        for call in calls:
            if call.name in READ_ONLY_TOOLS:
                continue
            if call.name == "bash":
                command = call.args.get("command")
                if command == expected.text:
                    if (
                        expected.timeout is None
                        or call.args.get("timeout") == expected.timeout
                    ):
                        # Later actions in the batch depend on this call running.
                        return None
                elif not expected.first and (
                    not isinstance(command, str) or not expected.resembles(command)
                ):
                    continue  # Unrelated setup may precede an unordered command.
            elif not expected.first:
                continue
            return expected.hint
        return None
