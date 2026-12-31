"""Pure rendering: messages and sessions in, Rich renderables out.

Shared by the interactive view and the attach view. Imports Rich, never
Textual, so it is tested as a plain unit. Nothing here returns a bare str for
display: Textual parses a str as markup, and a transcript is full of brackets.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.rule import Rule
from rich.syntax import Syntax
from rich.text import Text

from nare.session import Message, Session, Usage, unanswered
from nare.tools import Policy, questions_from
from nare.transport import ToolCall
from nare.tui.approve import FILE_WRITES, in_git_dir, risks, scope

RESULT_LINES = 5
DIFF_LINES = 20
# A leading `cd <dir> &&`, the dir bare or quoted.
_CD = re.compile(r"""cd\s+("[^"]*"|'[^']*'|[^\s;&|]+)\s*&&\s*""")


@dataclass(frozen=True)
class Block:
    """One transcript entry. With a title, the view folds the content under it."""

    content: RenderableType
    title: str | None = None


def settled(messages: list[Message]) -> int:
    """How many messages can be drawn. A call is drawn with its result, so an
    assistant turn whose calls are unanswered waits: mid-dispatch, and in a
    file an older `nare run --stream` saved there.
    """
    return len(messages) - 1 if unanswered(messages) else len(messages)


def render_user(text: str) -> list[Block]:
    return [Block(Group(Rule(style="dim"), Text(f"> {text}", style="bold")))]


def render_messages(
    messages: list[Message], start: int, end: int, root: str | None = None
) -> list[Block]:
    """`root` is the run's --root: commands and paths are shown relative to it.
    A relative one is ignored: a saved session can be watched from anywhere.
    """
    if not isinstance(root, str) or not os.path.isabs(root):
        root = None
    blocks: list[Block] = []
    for index in range(start, end):
        message = messages[index]
        if message.role == "user":
            # Tool results are drawn under their calls, not here.
            for block in message.content:
                if block.get("type") == "text":
                    blocks += render_user(str(block.get("text", "")))
            continue
        answers: dict[Any, dict[str, Any]] = {}
        if index + 1 < len(messages):
            answers = {
                b.get("tool_use_id"): b
                for b in messages[index + 1].content
                if b.get("type") == "tool_result"
            }
        for block in _drawn_order(message.content):
            kind = block.get("type")
            if kind == "text":
                markdown = _markdown(str(block.get("text", "")))
                blocks.append(Block(Group(Text(), markdown)))
            elif kind == "thinking":
                thought = Text(str(block.get("thinking", "")), style="dim")
                blocks.append(Block(thought, title="thinking"))
            elif kind == "tool_use":
                answer = answers.get(block.get("id"))
                blocks.append(Block(_call(block, answer, root)))
    return blocks


def _drawn_order(content: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The order to draw a message's blocks in. Some routes store a reply's
    thinking after its text (a translated reasoning model), though the model
    thought first. A thinking block that directly follows a text block is drawn
    above it. Every other order is drawn as stored. The stored list is not
    changed: signed thinking must go back to the provider as it came.
    """
    ordered: list[dict[str, Any]] = []
    index = 0
    while index < len(content):
        block = content[index]
        following = content[index + 1] if index + 1 < len(content) else None
        if (
            block.get("type") == "text"
            and following
            and following.get("type") == "thinking"
        ):
            ordered += [following, block]
            index += 2
        else:
            ordered.append(block)
            index += 1
    return ordered


def _markdown(text: str) -> Markdown:
    """Markdown that keeps single newlines. CommonMark joins them into a
    space, so a model's line-per-item list read as one paragraph. The parser
    leaves code blocks alone: their newlines are not breaks.
    """
    markdown = Markdown(text)
    for token in markdown.parsed:
        for child in token.children or []:
            if child.type == "softbreak":
                child.type = "hardbreak"
    return markdown


def _head(text: str, keep: int = RESULT_LINES) -> str:
    lines = text.splitlines()
    if len(lines) <= keep:
        return text
    return "\n".join(lines[:keep] + [f"… {len(lines) - keep} more lines"])


def _cut(line: str) -> str:
    line = " ".join(line.split())
    return line if len(line) <= 100 else line[:99] + "..."


def _relative(path: str, root: str | None) -> str:
    if root is None or not os.path.isabs(path):
        return path
    rel = os.path.relpath(path, root)
    return path if rel == os.pardir or rel.startswith(os.pardir + os.sep) else rel


def _command(command: str, root: str | None) -> str:
    """The command without the model's `cd <root> &&`, which every call
    repeats, and one line of it: a heredoc says how long it is instead.
    """
    command = command.strip()
    cd = _CD.match(command)
    if cd and root is not None:
        target = os.path.join(root, cd.group(1).strip("'\""))
        if os.path.normpath(target) == os.path.normpath(root):
            command = command[cd.end() :]
    first, *rest = command.splitlines() or [""]
    return _cut(first) + (f" (+{len(rest)} lines)" if rest else "")


def _summary(name: str, args: dict[str, Any], root: str | None) -> str:
    if name == "bash":
        return _command(str(args.get("command", "")), root)
    if name == "search":
        where = _relative(str(args.get("path") or "."), root)
        pattern, glob = args.get("pattern"), args.get("glob")
        if pattern:
            what = f"{pattern} in {where}" + (f" ({glob})" if glob else "")
        else:
            what = f"{glob or 'all files'} in {where}"
        return _cut(what)
    if name == "list":
        return _cut(_relative(str(args.get("path") or "."), root))
    if "path" in args:
        return _cut(_relative(str(args["path"]), root))
    return _cut(json.dumps(args, ensure_ascii=False))


def _failed(name: str, answer: dict[str, Any]) -> bool:
    if answer.get("is_error"):
        return True
    if name != "bash":
        return False
    first = str(answer.get("content", "")).split("\n")[0]
    code = re.fullmatch(r"exit (-?\d+)", first)
    # Negative is a signal: the shell itself was killed.
    return code is not None and int(code[1]) != 0


def _done(
    name: str, args: dict[str, Any], answer: dict[str, Any], root: str | None
) -> str:
    """A successful result, in one line where the call already says the rest."""
    path = _relative(str(args.get("path", "")), root)
    content = str(answer.get("content", ""))
    if name == "write":
        return f"wrote {path} ({len(str(args.get('content', '')).splitlines())} lines)"
    if name == "read" and "image" not in answer:
        return f"read {path} ({len(content.splitlines())} lines)"
    if name == "edit":
        return f"edited {path}"
    if name in ("list", "search"):
        # The header counts what came back; the call line says where.
        return content.split("\n", 1)[0]
    return _head(content)


def _call(
    block: dict[str, Any], answer: dict[str, Any] | None, root: str | None
) -> RenderableType:
    name = str(block.get("name", ""))
    args = block.get("input") or {}
    failed = answer is not None and _failed(name, answer)
    if name == "ask":
        # Listed, not left to the outcome panel: it goes once they are answered.
        questions = questions_from([ToolCall("", name, args)])
        n = len(questions)
        header = Text(
            f"? asked {n} question{'' if n == 1 else 's'}", style="bold yellow"
        )
        listed = [f"  {i}. {q}" for i, q in enumerate(questions, 1)]
        if not failed:
            return Group(header, Text("\n".join(listed), style="yellow"))
    else:
        if name == "read" and answer and not failed and "image" not in answer:
            return Text(f"● {_done(name, args, answer, root)}", style="cyan")
        header = Text(f"● {name} {_summary(name, args, root)}", style="bold cyan")
    parts: list[RenderableType] = [header]
    if name == "edit":
        diff = unified(
            str(args.get("old", "")),
            str(args.get("new", "")),
            _relative(str(args.get("path", "")), root),
        )
        parts.append(Syntax(_head(diff, DIFF_LINES), "diff"))
    elif name == "write":
        parts.append(Text(_head(str(args.get("content", ""))), style="dim"))
    if answer is not None:
        if failed:
            parts.append(Text(_head(str(answer.get("content", ""))), style="red"))
        else:
            parts.append(Text(_done(name, args, answer, root), style="dim"))
    return Group(*parts)


def unified(before: str, after: str, path: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(), after.splitlines(), f"a/{path}", f"b/{path}", lineterm=""
    )
    return "\n".join(lines)


def approval_text(tool: str, args: dict[str, Any], policy: Policy) -> tuple[str, str]:
    """What a person approves, and the lexer to colour it with.

    Anything that cannot be previewed honestly falls back to the raw
    arguments: dispatch() refuses or fails such a call itself, and the person
    should still be asked, not handed an exception.
    """
    raw = (json.dumps(args, indent=2, ensure_ascii=False), "json")
    if tool == "bash":
        return _bash_preview(str(args.get("command", ""))), "bash"
    if tool not in ("edit", "write"):
        return raw
    try:
        path = policy.resolve(str(args["path"]))
        display_path = _relative(
            str(path), str(policy.real_root) if policy.real_root else None
        )
        if tool == "write":
            content = str(args["content"])
            if not path.exists():
                return (
                    f"new file {display_path}\n\n{content}",
                    Syntax.guess_lexer(str(path), content),
                )
            return _rewrite(
                path.read_bytes().decode("utf-8"),
                content,
                display_path,
            )
        # Bytes, not read_text: universal newlines would hide the CRLF to LF
        # rewrite edit_file makes. Its match is on the translated text.
        before = path.read_bytes().decode("utf-8")
        text = before.replace("\r\n", "\n").replace("\r", "\n")
        old = str(args["old"])
        if not old or text.count(old) != 1:
            return raw
        return _rewrite(
            before,
            text.replace(old, str(args["new"])),
            display_path,
        )
    except (KeyError, ValueError, OSError):
        # ValueError covers a path outside --root and a file that is not UTF-8.
        return raw


def _bash_preview(command: str) -> str:
    """Display-only line breaks, retaining operators and quoted/nested text.

    This is deliberately not a shell parser. Heredocs and unbalanced input
    stay verbatim rather than suggesting a different command.
    """
    if "<<" in command:
        return command
    quote = ""
    depth = 0
    escaped = False
    breaks: list[int] = []
    i = 0
    while i < len(command):
        char = command[i]
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in ("'", '"', "`"):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return command
        elif depth == 0:
            operator = command[i : i + 2]
            if operator in ("&&", "||"):
                i += 1
                breaks.append(i + 1)
            elif char == ";":
                breaks.append(i + 1)
        i += 1
    if quote or depth or escaped or not breaks:
        return command
    parts: list[str] = []
    start = 0
    for end in breaks:
        parts.append(command[start:end].strip())
        start = end
    parts.append(command[start:].strip())
    return "\n".join(part for part in parts if part)


def approval_header(tool: str, args: dict[str, Any], policy: Policy) -> Text:
    """Fixed identity, answer keys, size and warnings above the preview."""
    text, lexer = approval_text(tool, args, policy)
    root = str(policy.real_root) if policy.real_root else None
    details = tool
    path = str(args.get("path", ""))
    always = " · a always"
    if tool == "bash":
        command = str(args.get("command", ""))
        cd = _CD.match(command.strip())
        cwd = Path(root).name if root else Path.cwd().name
        if cd:
            cwd = _relative(cd.group(1).strip("'\""), root)
        elif root:
            cwd = Path(root).name
        details += f" · in {cwd.rstrip('/')}/"
        badges = risks(command, policy)
        # What a grants on this line. Where it can't be scoped, it acts as y.
        programs = scope(command, policy)
        always = f" · a always {', '.join(sorted(programs))}" if programs else ""
    else:
        badges = []
        if tool in FILE_WRITES and in_git_dir(path, policy):
            # Asked about every time, so `a always` would promise what it cannot.
            badges.append(".git")
            always = ""
        if path:
            try:
                path = _relative(str(policy.resolve(path)), root)
            except (ValueError, OSError):
                badges.append("outside root")
            details += f" · {path}"
        if tool == "write" and text.startswith("new file "):
            details += (
                f" · new file · {len(str(args.get('content', '')).splitlines())} lines"
            )
        elif lexer == "diff":
            # Only hunk bodies carry additions/removals. A content line
            # beginning with ++ or -- is not a filename header.
            lines = re.split(r"(?m)^@@[^\n]*\n", text)[1:]
            changes = [line for hunk in lines for line in hunk.splitlines()]
            added = sum(line.startswith("+") for line in changes)
            removed = sum(line.startswith("-") for line in changes)
            details = f"{tool} · +{added} −{removed}" + (f" · {path}" if path else "")
    header = Text(
        f"{tool}   y allow · n deny{always} · esc deny · ctrl+c stop run\n",
        style="bold",
    )
    header.append(details)
    for badge in badges:
        header.append(f" [{badge}]", style="bold yellow")
    return header


def _rewrite(before: str, after: str, path: str) -> tuple[str, str]:
    """The diff of a file's exact contents. splitlines() treats CRLF and LF
    alike and drops a final newline, so a change to those is named instead.
    """
    if before == after:
        return f"{path}: no change", "diff"
    diff = unified(before, after, str(path))
    if "\r" in before and "\r" not in after:
        return f"{path}: line endings change to LF\n{diff}".rstrip(), "diff"
    return diff or f"{path}: line endings or trailing newline change", "diff"


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
HINTS = "enter send · esc interrupt · pgup scroll · ctrl+q quit"
# Internal state names, as the plain words a person reads them.
_PLAIN_STATE = {
    "idle": "ready",
    "awaiting approval": "approve?",
    "blocked": "waiting for your answer",
}


def _tokens(n: int) -> str:
    return f"{n} tok" if n < 1000 else f"{n / 1000:.1f}k tok"


def _total(usage: Usage) -> str:
    return f"{_tokens(usage.total_tokens)} total"


def _cost(usage: Usage, limit: float | None) -> str:
    if usage.cost is None:
        return "cost unknown"
    spent = ("~" if usage.estimated else "") + f"${usage.cost:.2f}"
    return spent if limit is None else f"{spent} / ${limit:.2f}"


def _state_word(state: str, reason: str | None = None) -> str:
    if state == "error":
        return f"error: {_cut(reason)}" if reason else "error"
    return _PLAIN_STATE.get(state, state)


def clock(seconds: float) -> str:
    """0:12, 1:05, or 1:02:05 past the hour."""
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def activity_of(tool: str, args: dict[str, Any]) -> tuple[str, str]:
    """What a tool call is doing, as the status line says it: the label and the
    command or path it works on.
    """
    return f"running {tool}", _cut(str(args.get("command") or args.get("path") or ""))


def live_for(
    state: str,
    busy_for: float | None,
    activity: tuple[str, str, float] | None,
    activity_for: float | None,
) -> str | None:
    """The working segment: a spinner and the turn's elapsed time, or what the
    current call runs and for how long. None outside `working`.
    """
    if state != "working" or busy_for is None:
        return None
    frame = SPINNER[int(busy_for) % len(SPINNER)]
    if activity is None or activity_for is None:
        return f"working {frame} {clock(busy_for)}"
    label, detail, _since = activity
    text = f"{frame} {label} {clock(activity_for)}"
    return f"{text} · {detail}" if detail else text


def placeholder(state: str) -> str:
    """The prompt box's hint, by what the run is doing."""
    if state == "working":
        return "working · enter queues a message · esc to interrupt"
    if state == "awaiting approval":
        return "answer the prompt above"
    if state == "blocked":
        return "answer the questions above"
    if state == "interrupted":
        return "interrupted · type to continue"
    return "what should nare do?"


def _turn_style(turns: int, max_turns: int) -> str | None:
    # Integer comparisons, so 40 of 50 is exactly 80% and 45 is exactly 90%.
    if turns * 10 >= max_turns * 9:
        return "red"
    if turns * 10 >= max_turns * 8:
        return "yellow"
    return None


def workspace_line(root: str, provider: str, model: str, width: int) -> Text:
    """Reserve space for the model even in a narrow split terminal."""
    width = max(1, width)
    title = Text().append("nare", style="bold cyan")
    name = Path(root).name or root
    model_text = Text().append(model, style="bold")
    model_text.truncate(max(1, width - 6), overflow="ellipsis")
    if provider == "vanik-staging" and width < model_text.cell_len + 30:
        provider = "staging"
    provider_text = Text().append(f"{provider}  ", style="dim")
    if width >= model_text.cell_len + provider_text.cell_len + 6:
        model_text = provider_text + model_text
    left = width - model_text.cell_len - 2
    if left >= 10:
        title.append(" / ", style="dim")
        title.append(name, style="bold default")
    title.truncate(max(0, left), overflow="ellipsis")
    title.append(" " * max(0, width - title.cell_len - model_text.cell_len))
    return title + model_text


def _compact_status(
    width: int,
    state: str,
    activity: str,
    note: str | None,
    turns: int,
    max_turns: int,
    usage: Usage,
    limit: float | None,
) -> Text:
    """Activity and any save failure come before meters and key hints."""
    width = max(1, width)
    style = (
        "bold yellow"
        if note or state in ("blocked", "interrupted", "awaiting approval")
        else "bold cyan"
    )
    if state == "error":
        style = "bold red"
    text = Text().append(note or activity, style=style)
    text.truncate(width, overflow="ellipsis")
    right = Text()
    extras: list[tuple[str, str | None]] = []
    if state == "working":
        extras.append(("Esc stop", None))
    elif state != "awaiting approval":
        extras.append(("F1 help", None))
    if state == "idle":
        extras += [
            ("Enter send", None),
            ("Ctrl+G compose", None),
            ("Ctrl+Q quit", None),
        ]
    else:
        extras += [
            (f"turn {turns}/{max_turns}", _turn_style(turns, max_turns)),
            (_total(usage), None),
        ]
        if usage.cost is not None or limit is not None:
            extras.append((_cost(usage, limit), None))
    for segment, segment_style in extras:
        if text.cell_len + right.cell_len + 6 + len(segment) <= width:
            if right:
                right.append("   ")
            right.append(segment, style=segment_style)
    if right:
        text.append(" " * (width - text.cell_len - right.cell_len))
        text.append_text(right)
    return text


def status_line(
    model: str,
    turns: int,
    max_turns: int,
    usage: Usage,
    limit: float | None,
    state: str,
    note: str | None = None,
    *,
    reason: str | None = None,
    live: str | None = None,
    hints: bool = False,
    width: int | None = None,
) -> Text:
    """`live` replaces the state word while a turn runs. `hints` appends the
    keys, for an idle prompt.
    """
    if width is not None:
        return _compact_status(
            width,
            state,
            live or _state_word(state, reason),
            note,
            turns,
            max_turns,
            usage,
            limit,
        )
    parts: list[tuple[str, str | None]] = [
        (model, None),
        (f"turn {turns}/{max_turns}", _turn_style(turns, max_turns)),
        (_total(usage), None),
        (_cost(usage, limit), None),
        (live or _state_word(state, reason), None),
    ]
    if note:
        parts.append((note, None))
    if hints:
        parts.append((HINTS, "dim"))
    text = Text()
    for index, (part, style) in enumerate(parts):
        if index:
            text.append(" · ")
        text.append(part, style=style)
    return text


def render_outcome(session: Session | None) -> Text:
    if session is None:
        return Text()
    if session.status == "blocked":
        lines = [f"  {n}. {q}" for n, q in enumerate(session.questions, 1)]
        return Text("\n".join(["nare is asking:", *lines]), style="bold yellow")
    if session.status == "error" and session.error:
        return Text(session.error, style="red")
    return Text()


def _ago(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s ago"
    if seconds < 3600:
        return f"{seconds // 60:.0f}m ago"
    return f"{seconds // 3600:.0f}h ago"


def _interrupted(stamp: str | None) -> str | None:
    if stamp is None:
        return None
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):  # hand-edited or foreign
        return "interrupted"
    return f"interrupted {_ago(time.time() - when.timestamp())}"


def attach_status(
    session: Session | None, problem: str | None, age: float | None
) -> Text:
    """`working` in a file can mean the process died, so the age is shown. The
    labels are the status line's: the same words for the same numbers.
    """
    parts: list[str] = []
    if session is not None:
        parts += [
            f"{session.turns} turns",
            _total(session.usage),
            _cost(session.usage, None),
            _interrupted(session.interrupted_at)
            or _state_word(session.status, session.error),
        ]
    if age is not None:
        parts.append(f"last write {_ago(age)}")
    if problem:
        parts.append(problem)
    return Text(" · ".join(parts))
