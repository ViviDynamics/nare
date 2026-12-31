"""The Textual app. The only module in nare that imports Textual.

In-process on purpose (spec section 3): a subprocess cannot stop mid-turn to
ask a person about a tool call. The run is a Textual worker; cancelling it is
the interrupt, and step() turns that into `interrupted by the user` results.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import shlex
import sys
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.await_remove import AwaitRemove
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.selection import Selection
from textual.strip import Strip
from textual.theme import Theme
from textual.timer import Timer
from textual.visual import Visual
from textual.widgets import Collapsible, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option
from textual.worker import Worker, WorkerCancelled

from nare.accounting import Prices
from nare.cli import (
    add_instructions_event,
    adopt_system,
    capacity_for_run,
    fork_with_note,
    policy_from_args,
    transport_from_args,
    validate_run_args,
)
from nare.contract import NARE_VERSION, NEVER_STARTED
from nare.events import Event, redact
from nare.loop import configure_budgets, run
from nare.session import (
    SavedSession,
    Session,
    Usage,
    legacy_sessions_dir,
    loads,
    nare_home,
    new_session,
    private_folder,
    reopen,
    resumable_in,
    save,
    sessions_dir,
    started_now,
    unanswered,
)
from nare.tools import Policy, group_alive, stop_group
from nare.transport import Transport
from nare.tui.approve import Approver
from nare.tui.attach import Watcher
from nare.tui.render import (
    Block,
    activity_of,
    approval_header,
    approval_text,
    attach_status,
    live_for,
    placeholder,
    render_messages,
    render_outcome,
    render_user,
    settled,
    status_line,
    workspace_line,
)

CSS = """
#workspace, #picker-title {
    height: 1; padding: 0 2; background: $surface; color: $text;
}
#transcript { height: 1fr; padding: 0 2; scrollbar-size: 1 1; }
#transcript.starting { align: center middle; }
#intro { width: 40; height: auto; max-width: 100%; }
#wordmark { color: $primary; text-style: bold; text-align: center; }
#suggestions { text-align: center; margin-top: 1; color: $text-muted; }
#live, #outcome-scroll { height: auto; padding: 0 2; scrollbar-size: 1 1; }
#live { max-height: 35vh; color: $text-muted; }
#outcome-scroll { max-height: 25vh; }
#queued { height: auto; max-height: 2; padding: 0 2; color: $accent; }
#status { height: 1; padding: 0 2; background: $background; color: $text-muted; }
#input, #filter {
    height: 3; padding: 1 1; border: none; border-left: thick $panel;
    background: $surface; color: $text;
}
#input:focus, #filter:focus { border-left: thick $primary; }
#sessions { height: 1fr; border: none; padding: 0 1; }
#matches { height: 1; color: $text-muted; padding: 0 2; }
ComposeScreen, HelpScreen { align: center middle; }
#compose-box, #help {
    width: 86%; max-width: 92; border: round $primary;
    padding: 0 2; background: $surface;
}
#compose-box { height: 70%; }
#compose-box TextArea { height: 1fr; padding: 0; border: none; background: $surface; }
#help { height: auto; max-height: 90%; }
.dialog-title { color: $primary; text-style: bold; height: 2; }
.dialog-keys { color: $text-muted; height: 1; }
ApprovalScreen { align: center middle; }
#approval-box {
    width: 90%; height: auto; max-height: 80%;
    border: thick $accent; background: $surface;
}
#approval-header { height: auto; }
#approval-scroll { height: auto; max-height: 100%; }
#preview { height: auto; }
GroupsScreen { align: center middle; }
GroupsScreen > VerticalScroll {
    width: 90%; height: auto; max-height: 80%;
    border: thick $warning; background: $surface;
}
"""


def workspace_theme(app: App[Any]) -> None:
    theme = Theme(
        name="nare",
        primary="#68d9c2",
        secondary="#92bcff",
        accent="#92bcff",
        foreground="#e2edf5",
        background="#101923",
        surface="#1a2939",
        panel="#294259",
        warning="#efbe77",
    )
    app.register_theme(theme)
    app.theme = theme.name


# A message submitted in one of these states waits for the current step.
BUSY = ("working", "awaiting approval")


class SelectableStatic(Static):
    """A transcript line that copies as the text you see. Textual takes the
    text of a selection only from a plain Text, so a Rich group (a prompt, an
    answer rendered as Markdown) would copy as nothing. Here the text comes
    from the lines the widget draws, so the selection offsets match them.
    """

    def render_line(self, y: int) -> Strip:
        # The compositor finds where a mouse press lands from each segment's
        # "offset" meta, which Textual writes only for Text. Writing it here
        # lets a drag start and end inside the block, not select all of it.
        # The meta counts characters, not cells: the compositor adds it to a
        # character count within the segment.
        strip = super().render_line(y)
        segments: list[Segment] = []
        character = 0
        for segment in strip:
            style = (segment.style or Style()) + Style(meta={"offset": (character, y)})
            segments.append(Segment(segment.text, style, segment.control))
            character += len(segment.text)
        return Strip(segments, strip.cell_length)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        visual = self._render()
        if isinstance(visual, (Text, Content)):
            return super().get_selection(selection)
        width, height = self.size
        strips = Visual.to_strips(
            self, visual, width, height, self.visual_style, apply_selection=False
        )
        text = "\n".join(strip.text.rstrip() for strip in strips)
        return selection.extract(text), "\n"


class PromptInput(Input):
    """The prompt box. Its Ctrl+V pastes what nare itself copied, never the
    system clipboard, so a stale copy would go in unnoticed. The terminal's
    paste key sends the system clipboard as a paste, which Input inserts.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "recall(-1)", "previous prompt", show=False),
        Binding("down", "recall(1)", "next prompt", show=False),
        Binding("ctrl+g", "compose_prompt", "multiline prompt", show=False),
    ]

    class Compose(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    def __init__(self) -> None:
        super().__init__(id="input", select_on_focus=False)
        self.history: list[str] = []
        self.index = 0
        self.draft = ""

    def remember(self, text: str) -> None:
        # Never squeeze a multiline prompt into the single-line editor.
        if "\n" not in text and self.history[-1:] != [text]:
            self.history.append(text)
        self.index = len(self.history)
        self.draft = ""

    def action_recall(self, direction: int) -> None:
        if self.index == len(self.history):
            self.draft = self.value
        self.index = max(0, min(len(self.history), self.index + direction))
        self.value = (
            self.draft if self.index == len(self.history) else self.history[self.index]
        )
        self.cursor_position = len(self.value)

    def action_compose_prompt(self) -> None:
        self.post_message(self.Compose(self.value))

    def on_paste(self, event: events.Paste) -> None:
        # Input's default paste silently discards everything past line one.
        if "\n" in event.text or "\r" in event.text:
            event.stop()
            event.prevent_default()
            start, end = sorted(self.selection)
            text = event.text.replace("\r\n", "\n").replace("\r", "\n")
            self.post_message(
                self.Compose(self.value[:start] + text + self.value[end:])
            )

    def action_paste(self) -> None:
        self.app.notify(
            "ctrl+v does not read the system clipboard. Paste with your "
            "terminal's paste key (ctrl+shift+v, cmd+v or right-click).",
            title="Paste",
        )


class ComposeScreen(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        ("escape", "dismiss", "back"),
        Binding("ctrl+s", "send", "send", priority=True),
    ]

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def compose(self) -> ComposeResult:
        with Vertical(id="compose-box"):
            yield Static("Compose a message", classes="dialog-title")
            yield TextArea(self.text)
            yield Static("Ctrl+S  send    Esc  discard edits", classes="dialog-keys")

    def on_mount(self) -> None:
        field = self.query_one(TextArea)
        field.move_cursor(field.document.end)
        field.focus()

    def action_send(self) -> None:
        text = self.query_one(TextArea).text
        if text.strip():
            self.dismiss(text)


class HelpScreen(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [("escape,f1", "dismiss", "close")]

    def __init__(self, details: Text) -> None:
        super().__init__()
        self.details = details

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="help"):
            yield Static("Session  /  F1 or Esc to close", classes="dialog-title")
            yield Static(self.details, id="session-detail")
            yield Static(
                Text(
                    "\nEnter       Send or queue a follow-up\n"
                    "↑ / ↓       Recall a single-line prompt\n"
                    "Ctrl+G      Compose multiple lines, Ctrl+S to send\n"
                    "F2 / F3     Draft a review or a project overview\n"
                    "PgUp/Dn     Scroll the transcript\n"
                    "Ctrl+End    Follow the latest response\n"
                    "Ctrl+C      Copy a selection or interrupt\n"
                    "Esc         Interrupt a running turn\n"
                    "/fork PATH  Continue in a new session file\n"
                    "Ctrl+Q      Save and quit"
                )
            )


class SessionPicker(App[str | None]):
    """`nare tui --resume` with no path: the saved sessions that started in
    this directory, newest first. Enter resumes one; Esc starts nothing.
    """

    CSS = CSS
    BINDINGS: ClassVar[list[BindingType]] = [
        ("escape", "cancel", "cancel"),
        Binding("up", "move(-1)", "previous", priority=True),
        Binding("down", "move(1)", "next", priority=True),
    ]

    def __init__(self, rows: list[SavedSession]) -> None:
        super().__init__()
        workspace_theme(self)
        self.rows = rows
        self.matches = rows

    def compose(self) -> ComposeResult:
        yield Static("nare   /   Resume a session", id="picker-title")
        yield Input(placeholder="Search prompts, status or session ID", id="filter")
        yield OptionList(id="sessions")
        yield Static(id="matches")

    def on_mount(self) -> None:
        self._filter("")
        self.query_one(Input).focus()

    def _filter(self, text: str) -> None:
        query = text.casefold().strip()
        self.matches = [
            row
            for row in self.rows
            if query in f"{row.prompt} {row.status} {row.id}".casefold()
        ]
        options = self.query_one(OptionList)
        options.set_options(Option(self._line(row)) for row in self.matches)
        options.highlighted = 0 if self.matches else None
        count = (
            f"{len(self.matches)} of {len(self.rows)}" if self.matches else "No matches"
        )
        self.query_one("#matches", Static).update(
            f"{count}    ↑ ↓ select    Enter resume    Esc cancel"
        )

    def on_input_changed(self, event: Input.Changed) -> None:
        self._filter(event.value)

    def action_move(self, direction: int) -> None:
        options = self.query_one(OptionList)
        if direction < 0:
            options.action_cursor_up()
        else:
            options.action_cursor_down()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        selected = self.query_one(OptionList).highlighted
        if selected is not None:
            self.exit(str(self.matches[selected].path))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.exit(str(self.matches[event.option_index].path))

    def action_cancel(self) -> None:
        self.exit(None)

    @staticmethod
    def _line(row: SavedSession) -> Text:
        when = datetime.fromtimestamp(row.changed).strftime("%Y-%m-%d %H:%M")
        prompt = row.prompt if len(row.prompt) <= 70 else row.prompt[:69] + "…"
        # Text, not a string: a prompt is full of brackets, which markup reads.
        return Text(f"{when}  {row.status:<11} {row.turns:>3} turns  {prompt}")


class Transcript(VerticalScroll):
    """Anchored by its app: it follows new blocks until you scroll up."""

    def add(self, blocks: list[Block]) -> None:
        for block in blocks:
            if block.title is None:
                self.mount(SelectableStatic(block.content))
            else:
                self.mount(Collapsible(Static(block.content), title=block.title))

    def note(self, text: str, style: str = "dim") -> None:
        self.add([Block(Text(text, style=style))])

    def reset(self) -> AwaitRemove:
        return self.remove_children()


class ApprovalScreen(ModalScreen[tuple[str, str]]):
    """Answers with a key and a reason. n opens a field for a reason the model
    reads: Enter sends it, Esc the plain denial. Letters typed there are the
    reason, not answers: the field takes them before the bindings see them.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        ("y", "answer('y')", "allow"),
        ("n", "deny", "deny"),
        ("escape", "answer('n')", "deny"),
        ("a", "answer('a')", "always"),
    ]

    def __init__(self, tool: str, text: str, lexer: str, header: Text) -> None:
        super().__init__()
        self.tool = tool
        self.text = text
        self.lexer = lexer
        self.header = header

    def compose(self) -> ComposeResult:
        with Vertical(id="approval-box"):
            yield Static(self.header, id="approval-header")
            with VerticalScroll(id="approval-scroll"):
                yield Static(
                    Syntax(self.text, self.lexer, word_wrap=True), id="preview"
                )

    def action_answer(self, key: str) -> None:
        self.dismiss((key, ""))

    async def action_deny(self) -> None:
        try:
            field = self.query_one("#deny-reason", Input)
        except NoMatches:
            field = Input(
                placeholder="reason for the model (enter sends, esc skips)",
                id="deny-reason",
            )
            # Under the header, not the preview: a long one scrolls.
            box = self.query_one("#approval-box")
            await box.mount(field, after="#approval-header")
        field.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # Stopped here, or the app would read the reason as a message.
        event.stop()
        self.dismiss(("n", event.value))


def _group_text(group: dict[str, Any]) -> str:
    return f"process group {group.get('pgid')} ({group.get('command', '')})"


# The offer's answer keys are plain letters: see GroupsScreen.action_dismiss.
OFFER_GRACE = 0.5


class GroupsScreen(ModalScreen[str]):
    """Process groups a bash call left running: kill them or leave them.

    Escape leaves them, the answer that changes nothing, as it denies in
    ApprovalScreen.
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        ("k", "dismiss('k')", "kill"),
        ("l", "dismiss('l')", "leave"),
        ("escape", "dismiss('l')", "leave"),
    ]

    def __init__(self, groups: list[dict[str, Any]], *, quitting: bool = False) -> None:
        super().__init__()
        self.groups = groups
        self.quitting = quitting
        self.shown = time.monotonic()

    def compose(self) -> ComposeResult:
        then = " and quit" if self.quitting else ""
        with VerticalScroll():
            yield Static(
                Text(f"still running   k kill{then} · l leave{then}", style="bold")
            )
            yield Static(
                Text("\n".join(_group_text(g) for g in self.groups)), id="groups"
            )

    async def action_dismiss(self, result: str | None = None) -> None:
        # A turn-end offer appears as the input box comes back, so a person
        # may already be typing a follow-up: its first letters must not
        # answer. The quit prompt follows a deliberate Ctrl-Q.
        if self.quitting or time.monotonic() - self.shown >= OFFER_GRACE:
            await super().action_dismiss(result)


class TuiApp(App[None]):
    CSS = CSS
    BINDINGS: ClassVar[list[BindingType]] = [
        # Priority, so Ctrl-C works even with the approval modal open. It copies
        # a selection in the transcript, and otherwise interrupts a running turn.
        Binding("ctrl+c", "copy_or_interrupt", "copy or interrupt", priority=True),
        Binding("escape", "interrupt", "interrupt"),
        Binding("ctrl+q", "quit", "quit", priority=True),
        # The input box has focus and no use for them: the transcript does.
        Binding("f1", "help", "session and shortcuts"),
        Binding("f2", "draft('review')", "review changes", show=False),
        Binding("f3", "draft('explain')", "explain project", show=False),
        Binding("ctrl+end", "latest", "latest", show=False),
        Binding("pageup", "page(-1)", "scroll up", show=False),
        Binding("pagedown", "page(1)", "scroll down", show=False),
    ]

    def __init__(
        self,
        session: Session | None,
        *,
        transport: Transport,
        policy: Policy,
        args: argparse.Namespace,
        prices: Prices | None,
        prompt: str | None,
        session_id: str | None = None,
        warning: str | None = None,
    ) -> None:
        super().__init__()
        workspace_theme(self)
        self.session = session
        self.session_id = session_id
        self.warning = warning
        self.transport = transport
        self.policy = policy
        self.args = args
        # One per app, not per turn: an in-process limit must outlive the turns.
        self.capacity = capacity_for_run(args, transport)
        self.prices = prices
        self.prompt = prompt
        self.root = str(Path(args.root or ".").resolve())
        self.approver = Approver(self._ask, self.policy)
        self.run_state = "idle"
        # When the current busy stretch began, and the tool call now running
        # (label, detail, when it started). Both drive the status line's clock.
        self.busy_since: float | None = None
        self.activity: tuple[str, str, float] | None = None
        if session is not None:
            # A file left `working` is a run that died: treat it as stopped.
            self.run_state = (
                "interrupted" if session.status == "working" else session.status
            )
        self.note: str | None = None
        # What was typed while a turn ran: read by the model at its next step,
        # or sent as a follow-up when the run ends on its own.
        self.queued: list[str] = []
        self.drawn = 0
        self.turns_from = 0 if session is None else session.turns
        self.live = Text()
        self.window: str | None = None  # the last context window announced
        self.worker: Worker[None] | None = None
        # Groups a person left at a turn end: not offered again until quit,
        # which asks about every live one.
        self.left: set[int] = set()
        # Groups the quit prompt could not kill: the exit summary names them,
        # as the transcript does at a turn end.
        self.not_killed: list[str] = []

    def compose(self) -> ComposeResult:
        yield Static(id="workspace")
        with Transcript(id="transcript"):
            if self.session is None and not self.prompt and not self.warning:
                with Vertical(id="intro"):
                    yield Static(
                        "█   █  ▄███▄  ████▄  █████\n"
                        "██  █  █   █  █   █  █    \n"
                        "█ █ █  █████  ████▀  ████ \n"
                        "█  ██  █   █  █  █   █    \n"
                        "█   █  █   █  █   █  █████",
                        id="wordmark",
                    )
                    yield Static(
                        "F2  Review changes   F3  Explain project", id="suggestions"
                    )
        # Anchored to its end, so the newest streamed text stays in view.
        with VerticalScroll(id="live"):
            yield Static(id="live-text")
        with VerticalScroll(id="outcome-scroll"):
            yield Static(id="outcome")
        yield Static(id="queued")
        yield PromptInput()
        yield Static(id="status")

    def on_mount(self) -> None:
        self.query_one("#live", VerticalScroll).anchor()
        # Not scroll_end on every block: that pulled you down mid-read, and
        # the anchor also holds the last line when #live grows or on resize.
        self.query_one(Transcript).anchor()
        # The clock on the status line: redrawn once a second while busy.
        self.set_interval(1.0, self._tick)
        self._workspace()
        if self.warning:
            self.query_one(Transcript).note(self.warning, "yellow")
        elif self.session is None and not self.prompt:
            self.query_one(Transcript).anchor(False)
            self.query_one(Transcript).add_class("starting")
        if self.session is not None:
            self._draw()
        self._set_state(self.run_state)
        if self.prompt:
            self.query_one(PromptInput).remember(self.prompt)
            self._submit(self.prompt)

    def _workspace(self) -> None:
        self.query_one("#workspace", Static).update(
            workspace_line(
                self.root, self.args.provider, self.args.model, self.size.width - 4
            )
        )

    def on_resize(self, event: events.Resize) -> None:
        if self.query("#workspace"):
            self._workspace()
            self._status()

    def action_help(self) -> None:
        details = Text(
            f"nare {NARE_VERSION}   ·   {self.args.provider} / {self.args.model}\n"
        )
        details.append(
            f"Workspace   {self.root}\n"
            f"Session     {Path(self.args.session).resolve()}\n\n"
        )
        details.append_text(self.status_text())
        self.push_screen(HelpScreen(details))

    def action_draft(self, choice: str) -> None:
        # Starters always land in the input for review before sending.
        field = self.query_one(PromptInput)
        if field.value:
            field.focus()
            return
        field.value = (
            "Review my uncommitted changes for bugs and missing tests."
            if choice == "review"
            else "Explain how this project is organized and where to start."
        )
        field.cursor_position = len(field.value)
        field.focus()

    def action_latest(self) -> None:
        self.query_one(Transcript).anchor()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ("help", "page", "latest", "draft") and isinstance(
            self.screen, ModalScreen
        ):
            return False
        # Off when nothing runs, so Ctrl-C still copies in the input box.
        # A cancelled worker still unwinds (MCP, stream cleanup): a second
        # cancel would cut that short.
        if action == "interrupt":
            return self._turn_is_running()
        if action == "copy_or_interrupt":
            # Off when nothing is selected or running, so Ctrl-C falls through
            # to the focused widget (the prompt box copies its own selection).
            return self._copyable_selection() is not None or self._turn_is_running()
        return True

    def _turn_is_running(self) -> bool:
        return (
            self.worker is not None
            and self.worker.is_running
            and not self.worker.is_cancelled
        )

    def _copyable_selection(self) -> str | None:
        # The top screen only: an open approval modal must not copy the
        # transcript behind it, and Ctrl-C should still interrupt the turn.
        return self.screen.get_selected_text() or None

    def action_copy_or_interrupt(self) -> None:
        selected = self._copyable_selection()
        if selected is not None:
            self.copy_to_clipboard(selected)
            # Cleared, so the next Ctrl-C interrupts: a selection left on
            # screen would keep copying instead.
            self.screen.clear_selection()
            # The terminal may drop OSC 52 without saying so. The notice says
            # what nare sent, not that the clipboard received it.
            self.notify(f"Copied {len(selected)} characters", title="Copy")
            return
        self.action_interrupt()

    def action_page(self, direction: int) -> None:
        # A scroll that does not move still releases the anchor, and Textual
        # only re-checks it when the offset changes: the view would stop
        # following. So a page that reaches the bottom re-anchors instead.
        transcript = self.query_one(Transcript)
        page = transcript.scrollable_content_region.height
        if direction > 0 and transcript.scroll_y + page >= transcript.max_scroll_y:
            transcript.anchor()
        elif direction > 0:
            transcript.scroll_page_down()
        elif transcript.scroll_y > 0:
            transcript.scroll_page_up()

    def action_interrupt(self) -> None:
        if self.worker is not None:
            self.worker.cancel()

    async def action_quit(self) -> None:
        if isinstance(self.screen, GroupsScreen) and self.screen.quitting:
            return  # already asking: k or l answers it
        # Cancel and wait while the widgets still exist, so the run's own
        # `finally` can draw and save; main() saves once more after exit.
        if self.worker is not None and self.worker.is_running:
            if not self.worker.is_cancelled:
                self.worker.cancel()
            with contextlib.suppress(WorkerCancelled):
                await self.worker.wait()
        if isinstance(self.screen, GroupsScreen):
            # A turn-end offer: the quit prompt asks about every live group.
            self.pop_screen()
        groups = self._live_groups(skip_left=False)
        if not groups:
            self.exit()
            return
        self.push_screen(
            GroupsScreen(groups, quitting=True),
            lambda key: self._quit_after(groups, key),
        )

    def _quit_after(self, groups: list[dict[str, Any]], key: str | None) -> None:
        if key == "k":
            for group in groups:
                if stop_group(group["pgid"]):
                    self._forget(group["pgid"])
                else:
                    self.not_killed.append(_group_text(group))
        self.exit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._send(event.value)

    def on_prompt_input_compose(self, event: PromptInput.Compose) -> None:
        self.push_screen(ComposeScreen(event.text), self._send)

    def _send(self, value: str | None) -> None:
        text = (value or "").strip()
        if not text:
            return
        self.query_one(PromptInput).remember(text)
        if "\n" not in text and (text == "/fork" or text.startswith("/fork ")):
            self.query_one(Input).value = ""
            self._fork_to(text[len("/fork") :].strip())
            return
        if self.run_state in BUSY:
            # A message during a turn: the model reads it at its next step.
            self.queued.append(text)
            self.query_one(Input).value = ""
            self._show_queue()
            return
        self.query_one(PromptInput).value = ""
        self._submit(text)

    def _fork_to(self, target: str) -> None:
        """`/fork PATH`: continue this conversation in a new session file at PATH.
        The original is not written from here on, so it stays as it was at the
        fork point. The fork is a copy of what is in memory, which is what was
        saved at the last turn end."""
        transcript = self.query_one(Transcript)
        if not target:
            transcript.note("usage: /fork PATH, a new session file")
            return
        if self.session is None or not self.args.session:
            transcript.note("nothing to fork yet: send a message first")
            return
        if self.run_state in BUSY or self._turn_is_running():
            transcript.note("the turn is still running: /fork once it has ended")
            return
        new_path = Path(target).expanduser()
        if not new_path.is_absolute():
            new_path = Path.cwd() / new_path
        new_path = new_path.resolve()
        if new_path == Path(self.args.session).resolve():
            transcript.note("that is this session's own file: a fork needs a new one")
            return
        if new_path.exists():
            transcript.note(
                f"{new_path} already exists: a fork never overwrites a file"
            )
            return
        if not new_path.parent.is_dir():
            transcript.note(f"{new_path.parent} is not a folder")
            return
        child = fork_with_note(self.session, self.args.session)
        # Events queued for this run and not yet emitted (a resume's, before
        # its first turn) are the fork's now: the fork is what runs next.
        child.events[:0] = self.session.events
        try:
            # Created exclusively first: the save below replaces this empty file,
            # and no other file is ever at risk of being written over.
            with open(new_path, "x", encoding="utf-8"):
                pass
        except OSError as exc:
            transcript.note(f"could not create {new_path}: {exc.strerror or exc}")
            return
        try:
            save(child, new_path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                new_path.unlink()
            transcript.note(f"could not write {new_path}: {exc.strerror or exc}")
            return
        original = self.args.session
        self.session = child
        self.args.session = str(new_path)
        # The fork's process groups were cleared: the original run's processes
        # belong to it, so this one is not offered them.
        self.left = set()
        self.not_killed = []
        transcript.note(f"forked to {new_path}; {original} is not written from here on")
        self._status()

    def _show_queue(self) -> None:
        queue = self.query_one("#queued", Static)
        queue.update(
            Text("\n".join(f"queued: {text}" for text in self.queued), style="dim")
        )
        queue.display = bool(self.queued)

    def _send_follow_up(self, text: str) -> None:
        # Later than the run's end: a person may have sent a message in between,
        # and starting a second run would cancel that one. Queue behind it.
        if self._turn_is_running():
            self.queued.insert(0, text)
            self._show_queue()
            return
        self._submit(text)

    def _take_queued(self) -> list[str]:
        """The loop's inbox: what was typed since its last step, once."""
        taken, self.queued = self.queued, []
        self._show_queue()
        return taken

    def _submit(self, text: str) -> None:
        if self.session is None:
            self.query_one(Transcript).remove_class("starting")
            self.query("#intro").remove()
            self.session = new_session(text, self.session_id)
            # Where the run started, so the resume picker can find it again.
            self.session.cwd = os.getcwd()
            self.session.started_at = started_now()
            self.session.root = (
                None if self.args.root is None else str(Path(self.args.root).resolve())
            )
            adopt_system(self.args, self.session)
            add_instructions_event(self.args, self.session)
        else:
            reopen(self.session, text)
        messages = self.session.messages
        transcript = self.query_one(Transcript)
        transcript.anchor()  # back to the newest, if you had scrolled up
        # A turn held back for its results first: reopen just answered it.
        if self.drawn < len(messages) - 1:
            end = len(messages) - 1
            transcript.add(render_messages(messages, self.drawn, end, self.root))
        # Drawn from the text, not from the session: reopen merges it into a
        # trailing user message the transcript has already drawn.
        transcript.add(render_user(text))
        self.drawn = len(messages)
        # Now, not after the first turn: reopen cleared interrupted_at, and
        # --attach would read the live run as interrupted until then.
        self._save()
        self.note = None
        self.worker = self.run_worker(self._drive(self.session), exclusive=True)

    async def _drive(self, session: Session) -> None:
        self.turns_from = session.turns
        saved = session.turns
        self._set_state("working")
        try:
            async for event in run(
                session,
                transport=self.transport,
                approve=self._approve,
                policy=self.policy,
                max_turns=self.args.max_turns,
                budget_tokens=self.args.budget_tokens,
                context_window=self.args.context_window,
                budget_usd=self.args.budget_usd,
                budget_wrapup=getattr(self.args, "budget_wrapup", None),
                cache_read_weight=getattr(self.args, "budget_cache_read_weight", None),
                prices=self.prices,
                mcp_servers=self.args.mcp_servers,
                tools=self.args.command_tools,
                mcp_allow_all=self.args.tools is None,
                retry=getattr(self.args, "retry", None),
                capacity=self.capacity,
                inbox=self._take_queued,
            ):
                self._event(event)
                # As in nare run: not while a streamed turn's calls wait.
                if session.turns != saved and not unanswered(session.messages):
                    saved = session.turns
                    self._save()
            self._set_state(session.status)
            # A run that settled on its own, not an interrupt: the quit
            # prompt, or the next turn end, catches what an interrupt leaves.
            self._offer_groups()
            if self.queued:
                # Typed too late for the loop to read: sent as the next turn.
                follow_up = "\n".join(self.queued)
                self.queued = []
                self._show_queue()
                self.call_later(self._send_follow_up, follow_up)
        except asyncio.CancelledError:
            self._set_state("interrupted")
            # An interrupt does not send what was queued. It goes back into the
            # prompt, where it can be edited or sent.
            box = self.query_one(Input)
            box.value = "; ".join(filter(None, [*self.queued, box.value]))
            self.queued = []
            self._show_queue()
            # Saved by the finally below: a file left `working` reads as a
            # live run in --attach.
            session.interrupted_at = datetime.now(UTC).isoformat(timespec="seconds")
            raise
        finally:
            self.activity = None
            self.live = Text()
            self._draw()
            if self.run_state == "interrupted":
                self.query_one(Transcript).note("— interrupted —")
            self._save()

    def _event(self, event: Event) -> None:
        if "tool_result" in event.detail:
            # The call has finished: nothing is running now.
            self.activity = None
        notice = event.type == "progress" and (
            "compaction" in event.detail
            or "context_window" in event.detail
            or "project_instructions" in event.detail
        )
        if notice:
            # Kept: the live area clears when the turn settles, and which
            # files shaped the prompt matters after it. The window is
            # announced on every follow-up, so only a change is news.
            if event.text != self.window:
                self.query_one(Transcript).note(event.text)
            if "context_window" in event.detail:
                self.window = event.text
        elif "evidence" in event.detail:
            pass  # for callers: the call block already names what was read
        elif (
            "tool_result" in event.detail
            and "content" not in event.detail["tool_result"]
        ):
            # A built-in result carries no content, and is for callers: the
            # call block shows it. An MCP result keeps its notice line.
            pass
        elif event.type in ("progress", "thinking"):
            # An image or MCP notice gets its own line; its call block keeps it.
            text = f"{event.text}\n" if event.detail else event.text
            self.live.append(text, style="dim" if event.type == "thinking" else "")
        self._draw()

    def on_logged(self, message: Logged) -> None:
        self.query_one(Transcript).note(message.text, message.style)

    def _draw(self) -> None:
        if self.session is None:
            return
        end = settled(self.session.messages)
        if end > self.drawn:
            blocks = render_messages(self.session.messages, self.drawn, end, self.root)
            self.query_one(Transcript).add(blocks)
            self.drawn = end
            self.live = Text()
        self.query_one("#live-text", Static).update(self.live)
        self.query_one("#outcome", Static).update(render_outcome(self.session))
        self._status()

    def _set_state(self, state: str) -> None:
        self.run_state = state
        if state in BUSY:
            self.busy_since = self.busy_since or time.monotonic()
        else:
            self.busy_since = None
            self.activity = None
        box = self.query_one(Input)
        # Never disabled: typing during a turn queues a message (see submit).
        box.placeholder = placeholder(state)
        if state not in BUSY and not isinstance(self.screen, ModalScreen):
            box.focus()
        self._status()

    def _tick(self) -> None:
        if self.run_state == "working" or self.activity is not None:
            self._status()

    def _status(self) -> None:
        self.query_one("#status", Static).update(self.status_text(self.size.width - 4))

    def status_text(self, width: int | None = None) -> Text:
        now = time.monotonic()
        live = live_for(
            self.run_state,
            None if self.busy_since is None else now - self.busy_since,
            self.activity,
            None if self.activity is None else now - self.activity[2],
        )
        return status_line(
            self.args.model,
            0 if self.session is None else self.session.turns - self.turns_from,
            self.args.max_turns,
            Usage() if self.session is None else self.session.usage,
            None if self.session is None else self.session.budget.get("usd"),
            self.run_state,
            self.note,
            reason=None if self.session is None else self.session.error,
            live=live,
            hints=self.run_state == "idle" and width is None,
            width=width,
        )

    async def _approve(self, tool: str, args: dict[str, Any]) -> bool | str:
        # Before every call the approver sees, exempt or not: a call that runs
        # without a prompt still shows what it is doing. Restamped after the
        # answer, so the time spent waiting for a person is not the call's.
        label, detail = activity_of(tool, args)
        self.activity = (label, detail, time.monotonic())
        self._status()
        answer = await self.approver(tool, args)
        self.activity = (label, detail, time.monotonic())
        self._status()
        return answer

    def _save(self) -> None:
        if self.session is None or not self.args.session:
            return
        try:
            save(self.session, self.args.session)
        except OSError as exc:
            # Not fatal: a person is watching, and main() tries once more.
            self.note = f"could not write {self.args.session}: {exc}"
        self._status()

    async def _ask(self, tool: str, args: dict[str, Any]) -> tuple[str, str]:
        text, lexer = approval_text(tool, args, self.policy)
        screen = ApprovalScreen(
            tool, text, lexer, approval_header(tool, args, self.policy)
        )
        loop = asyncio.get_running_loop()
        answer: asyncio.Future[tuple[str, str]] = loop.create_future()

        def done(result: tuple[str, str] | None) -> None:
            if not answer.done():
                answer.set_result(result or ("n", ""))

        self._set_state("awaiting approval")
        self.push_screen(screen, done)
        try:
            return await answer
        finally:
            # Also on cancel: an interrupt closes a pending prompt.
            if self.screen is screen:
                self.pop_screen()
            self._set_state("working")

    def _live_groups(self, *, skip_left: bool) -> list[dict[str, Any]]:
        """Recorded process groups that are still alive, each pgid once.

        Forgets the ones that are gone: a dead group's pgid can later lead an
        unrelated group, and kill(0) cannot tell the two apart.

        ponytail: a group that dies while nare is not looking (left at quit,
        then a reboot) is still recorded. Recording a member's start time is
        the upgrade.
        """
        if self.session is None:
            return []
        seen: set[int] = set()
        live: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        for group in self.session.process_groups:
            # Any: a session file is data, and group_alive() vets it below.
            pgid: Any = group.get("pgid") if isinstance(group, dict) else None
            # group_alive first: it refuses junk, which may not even hash.
            if not group_alive(pgid):
                continue
            kept.append(group)
            if pgid in seen or (skip_left and pgid in self.left):
                continue
            seen.add(pgid)
            live.append(group)
        self.session.process_groups = kept
        return live

    def _forget(self, pgid: int) -> None:
        """Drop a group nare killed: its pgid can later lead an unrelated one."""
        if self.session is not None:
            self.session.process_groups = [
                group
                for group in self.session.process_groups
                if not (isinstance(group, dict) and group.get("pgid") == pgid)
            ]

    def _offer_groups(self) -> None:
        """At turn end: the live groups not already left, kill or leave."""
        groups = self._live_groups(skip_left=True)
        if groups:
            self.push_screen(
                GroupsScreen(groups), lambda key: self._settle_groups(groups, key)
            )

    def _settle_groups(self, groups: list[dict[str, Any]], key: str | None) -> None:
        transcript = self.query_one(Transcript)
        for group in groups:
            text = _group_text(group)
            if key != "k":
                self.left.add(group["pgid"])
                transcript.note(f"left running: {text}")
            elif stop_group(group["pgid"]):
                self._forget(group["pgid"])
                transcript.note(f"killed {text}")
            else:
                transcript.note(f"could not kill {text}", "yellow")


class AttachApp(App[None]):
    """Read-only: no input, no approvals, no provider, no API key."""

    CSS = CSS
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+q", "quit", "quit", priority=True),
    ]

    def __init__(self, path: Path, interval: float = 1.0) -> None:
        super().__init__()
        workspace_theme(self)
        self.watcher = Watcher(path)
        self.interval = interval
        self.drawn = 0
        self.timer: Timer | None = None

    def compose(self) -> ComposeResult:
        yield Transcript(id="transcript")
        yield Static(id="outcome")
        yield Static(id="status")

    async def on_mount(self) -> None:
        self.query_one(Transcript).anchor()
        await self.poll()
        # Polling continues after done or blocked: a caller may resume the
        # same path for its next round. The screen owns the timer: a pruned screen
        # stops its timers before it prunes its children, while the App's
        # own timers outlive the widgets during shutdown, and a tick there
        # finds no #status.
        self.timer = self.screen.set_interval(self.interval, self.poll)

    async def poll(self) -> None:
        update = self.watcher.poll()
        if update is not None:
            transcript = self.query_one(Transcript)
            if update.redraw:
                # Awaited: a mount right after a sync remove_children() can
                # race its own removal (still in the DOM, just marked to
                # prune), so the old content and the new would briefly both
                # show. Awaiting it lets the prune finish first.
                await transcript.reset()
                self.drawn = 0
            messages = update.session.messages
            end = settled(messages)
            policy = update.session.policy
            root = policy.get("root") if isinstance(policy, dict) else None
            transcript.add(render_messages(messages, self.drawn, end, root))
            self.drawn = end
            self.query_one("#outcome", Static).update(render_outcome(update.session))
        if self.watcher.fatal and self.timer is not None:
            self.timer.stop()
        mtime = self.watcher.mtime
        age = None if mtime is None else time.time() - mtime
        status = attach_status(self.watcher.session, self.watcher.problem, age)
        self.query_one("#status", Static).update(status)

    def on_logged(self, message: Logged) -> None:
        self.query_one(Transcript).note(message.text, message.style)


class Logged(Message):
    """A log record, for the transcript. A toast was gone in seconds."""

    def __init__(self, text: str, style: str) -> None:
        super().__init__()
        self.text = text
        self.style = style


class _Notices(logging.Handler):
    def __init__(self, app: App[None]) -> None:
        super().__init__()
        self.app = app

    def emit(self, record: logging.LogRecord) -> None:
        # post_message() is thread-safe: a record can come from to_thread.
        style = "red" if record.levelno >= logging.ERROR else "dim"
        self.app.post_message(Logged(self.format(record), style))


@contextlib.contextmanager
def logs_as_notices(app: App[None]) -> Iterator[None]:
    """Textual draws on the real stderr, and a handler already holding that
    stream (nare run's basicConfig) would paint over the screen. Records
    become transcript lines instead, and the old handlers come back after.
    """
    root = logging.getLogger()
    saved, root.handlers = root.handlers, [_Notices(app)]
    try:
        yield
    finally:
        root.handlers = saved


def _home_or_none() -> Path | None:
    """NARE_HOME for the warning exemption: a relative value there is an error
    only for the default save location, so an explicit --session still runs.
    """
    try:
        return nare_home()
    except ValueError:
        return None


def prepare(args: argparse.Namespace, transport: Transport | None = None) -> TuiApp:
    """Everything that can fail at startup, before Textual takes the screen."""
    prices = validate_run_args(args)
    policy = policy_from_args(args)
    # nare "<task>" names its store file for the session it will hold.
    session_id: str | None = getattr(args, "session_id", None)
    warning: str | None = None
    if not args.session:
        # Every run is saved, outside the project.
        sessions = sessions_dir()
        if sessions is None:
            raise ValueError(
                "no home directory to save the session in: set NARE_HOME "
                "or pass --session"
            )
        session_id = uuid.uuid4().hex
        private_folder(sessions)
        args.session = str(sessions / f"{session_id}.json")
    else:
        path = Path(args.session).resolve()
        root = Path(args.root or ".").resolve()
        # NARE_HOME is ours, like the folder saved before it, whatever the cwd.
        kept = [d for d in (_home_or_none(), legacy_sessions_dir()) if d is not None]
        ours = any(path.is_relative_to(d.resolve()) for d in kept)
        if not ours and (path.is_relative_to(root) or path.is_relative_to(Path.cwd())):
            # The practice run's `git add -A` committed one.
            warning = (
                f"session file {path} is inside the project: git add -A would commit it"
            )
            print(f"nare: {warning}", file=sys.stderr)
    session = None
    if args.resume:
        session = loads(Path(args.resume).read_text(encoding="utf-8"))
        if args.fork:
            # As in nare run: the copy is what resumes; the original is only read.
            session = fork_with_note(session, args.resume)
        # As in nare run: the recorded system prompt, unless a flag replaces it.
        adopt_system(args, session)
        add_instructions_event(args, session)
        # As in nare run: a bad saved budget exits 2, not in the worker.
        configure_budgets(
            session,
            args.budget_tokens,
            args.budget_usd,
            getattr(args, "budget_cache_read_weight", None),
        )
    if transport is None:
        args.stream = True  # a person watches the turn arrive
        transport = transport_from_args(args)
    return TuiApp(
        session,
        transport=transport,
        policy=policy,
        args=args,
        prices=prices,
        prompt=args.prompt,
        session_id=session_id,
        warning=warning,
    )


def exit_summary(app: TuiApp, keep: int = 20) -> str:
    """What stays on the terminal once the screen closes: the answer, where
    things stand, and how to pick the run up again. Empty if nothing ran.
    """
    if app.session is None:
        return ""
    # The final turn only: an earlier run's answer is not this run's.
    replies = [m for m in app.session.messages if m.role == "assistant"]
    texts = [
        str(b.get("text", ""))
        for b in (replies[-1].content if replies else [])
        if b.get("type") == "text"
    ]
    # Redacted, as the session file is: scrollback outlives the screen.
    lines = redact("\n".join(texts)).splitlines()
    if len(lines) > keep:
        lines = lines[:keep] + [f"... {len(lines) - keep} more lines"]
    outcome = render_outcome(app.session).plain  # the question, or the error
    path = shlex.quote(str(Path(app.args.session).resolve()))
    return "\n".join(
        [
            *lines,
            *([outcome] if outcome else []),
            app.status_text().plain,
            *(f"could not kill {text}" for text in app.not_killed),
            f"session: {path} · resume: nare tui --resume {path}",
        ]
    )


def main(args: argparse.Namespace, transport: Transport | None = None) -> int:
    if args.attach:
        if args.prompt:
            print("nare: --attach watches a run; it takes no prompt", file=sys.stderr)
            return NEVER_STARTED
        # A missing or malformed file is a state the view shows, never a
        # startup failure.
        attach_app = AttachApp(Path(args.attach))
        with logs_as_notices(attach_app):
            attach_app.run()
        return attach_app.return_code or 0
    if args.resume == "":
        # --resume with no path: pick one of this directory's sessions first.
        here = os.getcwd()
        try:
            rows = resumable_in(here)
        except ValueError as exc:  # a relative NARE_HOME
            print(f"nare: {exc}", file=sys.stderr)
            return NEVER_STARTED
        if not rows:
            folders = [str(d) for d in (sessions_dir(), legacy_sessions_dir()) if d]
            print(
                f"nare: no saved session started in {here} "
                f"(looked in {', '.join(folders) or 'no sessions folder'})",
                file=sys.stderr,
            )
            return NEVER_STARTED
        chosen = SessionPicker(rows).run()
        if chosen is None:
            return 0
        args.resume = chosen
    try:
        app = prepare(args, transport)
    except (ValueError, OSError) as exc:
        print(f"nare: {exc}", file=sys.stderr)
        return NEVER_STARTED
    try:
        with logs_as_notices(app):
            app.run()
    finally:
        # Also after a crash in the TUI's own code: the transcript is kept.
        if app.session is not None and args.session:
            try:
                save(app.session, args.session)
            except OSError as exc:
                print(f"nare: could not write {args.session}: {exc}", file=sys.stderr)
    summary = exit_summary(app)
    if summary:
        print(summary)
    # Textual reports a crash in its own code as return_code 1, not a raise.
    return app.return_code or 0
