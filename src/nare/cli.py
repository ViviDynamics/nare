"""`nare run` — the headless CLI.

A thin adapter over the library. A caller spawns this as it would any other
agent CLI, which keeps nare's own surface on the critical path so it cannot
rot.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import logging
import math
import os
import re
import signal
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from nare import __version__, mcp_auth
from nare.accounting import Prices, finite_number, prices_from_env
from nare.caller_tools import (
    COMMAND_TIMEOUT_DEFAULT,
    check_file_in_roots,
    command_check,
    command_tools,
    command_verifier,
    parse_check_command,
)
from nare.capacity import (
    CEILING_DEFAULT,
    FLOOR_DEFAULT,
    QUIET_SECONDS_DEFAULT,
    Aimd,
    LocalStore,
    RouteLimiter,
    SharedStore,
    route_dir,
)
from nare.commands import CommandCheck
from nare.compact import (
    COMPACTION_DEFAULT,
    COMPACTION_MODES,
    TARGET,
    TRIGGER,
    check_compaction_point,
)
from nare.contract import (
    CONTRACT_VERSION,
    EXIT_CODES,
    NEVER_STARTED,
    STOP_SIGNALS,
    describe,
)
from nare.corrections import SCHEMA_CORRECTIONS_DEFAULT
from nare.defaults import DEFAULT_PROVIDER, default_model, default_provider
from nare.events import Event, redact, redact_value
from nare.loop import (
    BUDGET_WRAPUP_DEFAULT,
    CAPACITY_REFUSALS_DEFAULT,
    CAPACITY_WAIT_DEFAULT,
    CUTOFFS_DEFAULT,
    MAX_TURNS_DEFAULT,
    RETRIES_DEFAULT,
    RETRY_SECONDS_DEFAULT,
    STRUCTURED_OUTPUT_MODES,
    CapacityQueue,
    Check,
    RequestTimingTotals,
    RetryPolicy,
    budget_record,
    check_budget,
    check_budget_wrapup,
    check_cache_read_weight,
    check_structured_output,
    configure_budgets,
    final_text,
    run,
)
from nare.mcp import parse_servers
from nare.reads import build as build_reads
from nare.reads import read_record
from nare.schema import UnsupportedSchema, check_supported
from nare.session import (
    Session,
    drop_signed_thinking,
    fork,
    loads,
    new_session,
    reopen,
    resumable_in,
    save,
    unanswered,
)
from nare.tools import (
    BASH_MAX_TIMEOUT_DEFAULT,
    TOOLS,
    Approve,
    Policy,
    approve_all,
    stop_group,
)
from nare.transport import (
    EFFORTS,
    Transport,
    declared_concurrency,
    make_transport,
)
from nare.verification import validate_files

log = logging.getLogger(__name__)

# Sent unless --system replaces it. Without it every run got the model's own
# defaults: the practice run installed Postgres from guessed URLs, claimed an
# end-to-end test it never ran, left a server running unreported and committed
# under an invented git identity, and the visual run wrote summary files
# nobody asked for.
DEFAULT_SYSTEM = """\
You are a coding agent working in the user's project. Follow these rules.

1. Stay in scope. Offer extra setup, such as installing services or \
downloading tools, in your final message instead of doing it.
2. Do not install system software, download and run executables, or start \
long-lived services unless asked.
3. Claim only what tool output showed, and say what you did not test.
4. Stop what you start. List anything left running or changed outside the \
project root, with how to undo it.
5. Do not commit or push unless asked, and never set a git identity.
6. Tool calls in one turn run in order, so batch an edit with the command \
that checks it.
7. When the task is done, stop: no summary files, banners or extra \
documentation unless asked.
8. If the request is ambiguous in a way that changes the work, call ask on its \
own. A question in a text reply ends the run as finished.\
"""


def stream_from_env(env: Mapping[str, str]) -> bool:
    """NARE_STREAM, as --stream's default reads it. The benchmark's judge
    reads it here too, so it streams exactly when the agent does.
    """
    return env.get("NARE_STREAM", "").strip().lower() in ("1", "true", "yes")


def capacity_queue_from_env(env: Mapping[str, str]) -> bool:
    """NARE_CAPACITY_QUEUE, as --capacity-queue's default reads it."""
    return env.get("NARE_CAPACITY_QUEUE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def capacity_adaptive_from_env(env: Mapping[str, str]) -> bool:
    """NARE_CAPACITY_ADAPTIVE, as --capacity-adaptive's default reads it."""
    return env.get("NARE_CAPACITY_ADAPTIVE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def cache_breakpoints_from_env(env: Mapping[str, str]) -> bool:
    """NARE_CACHE_BREAKPOINTS, as --cache-breakpoints' default reads it."""
    return env.get("NARE_CACHE_BREAKPOINTS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


FORK_HELP = (
    "with --resume PATH: write the continued session to --session, a new file, "
    "and leave PATH byte-identical. The fork records the session and turn it came "
    "from. In nare tui, /fork PATH does the same from a running session"
)


PROVIDERS = ("anthropic", "bedrock", "openai", "vanik", "vanik-staging", "fake")
PERMISSION_MODES = ("default", "acceptEdits", "plan", "bypassPermissions")
ASK_FOR_APPROVAL = ("never", "on-request")
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
# The tools that change nothing, which plan and read-only allow.
READ_ONLY_TOOLS = "ask,list,read,search"
# Claude Code's tool names, onto nare's.
CLAUDE_TOOLS = {
    "Bash": "bash",
    "Read": "read",
    "Edit": "edit",
    "MultiEdit": "edit",
    "Write": "write",
    "Glob": "search",
    "Grep": "search",
    "LS": "list",
}


class NareParser(argparse.ArgumentParser):
    """An option added for another tool's spelling matches only when spelled in
    full. argparse also accepts a unique prefix of a long option, so without
    this a new --yolo would make --y, which meant --yes, ambiguous, and a new
    --json-schema would break --json for --jsonl. Every prefix that worked
    before the aliases still means what it meant."""

    def _get_option_tuples(self, option_string: str) -> Any:
        return [
            option
            for option in super()._get_option_tuples(option_string)
            if not getattr(option[0], "nare_exact", False)
        ]


class AliasHelpFormatter(argparse.HelpFormatter):
    """Prints an option's aliases on its own line of the help, after its name."""

    def _format_action_invocation(self, action: argparse.Action) -> str:
        text = super()._format_action_invocation(action)
        aliases: tuple[str, ...] = getattr(action, "nare_aliases", ())
        return ", ".join((text, *aliases))


def add_alias(
    parser: argparse.ArgumentParser,
    canonical: argparse.Action,
    *names: str,
    stands_for: str | None = None,
    **kwargs: Any,
) -> argparse.Action:
    """Another tool's spelling of `canonical`, as an option of its own.

    Its own option, so `nare contract` lists it under `flags` and no existing
    flag's key changes; it stores into a slot of its own, so a conflict with
    the canonical flag can be named. resolve_aliases moves the value across.
    """
    dest = "alias_" + names[0].lstrip("-").replace("-", "_")
    action = parser.add_argument(
        *names, dest=dest, default=None, help=argparse.SUPPRESS, **kwargs
    )
    _mark(
        action,
        nare_alias_of=canonical,
        nare_stands_for=stands_for or _name(canonical),
        nare_exact=True,
    )
    _mark(canonical, nare_aliases=(*getattr(canonical, "nare_aliases", ()), *names))
    return action


def _mark(action: argparse.Action, **attributes: Any) -> None:
    """Notes on a parser option that help, resolution and the contract read."""
    for key, value in attributes.items():
        setattr(action, key, value)


def _name(action: argparse.Action) -> str:
    return max(action.option_strings, key=len)


def build_parser() -> argparse.ArgumentParser:
    parser = NareParser(prog="nare", description="A standalone agent harness.")
    parser.add_argument(
        "--version",
        action="version",
        version=__version__,
        help="print the installed nare version and exit",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    from nare import doctor

    doctor.add_flags(
        sub.add_parser("doctor", help="test configured models with live requests"),
        PROVIDERS,
    )
    sub.add_parser(
        "contract",
        help="print the machine contract this nare speaks, as JSON, and exit",
    )
    sub.add_parser(
        "redact",
        help=(
            "apply the event redaction rules to text on stdin, writing the "
            "redacted text to stdout, and exit"
        ),
    )
    mcp_parser = sub.add_parser(
        "mcp", help="authorize a remote MCP server that needs OAuth"
    )
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command", required=True)
    login_parser = mcp_sub.add_parser(
        "login",
        help=(
            "run the OAuth authorization once for a server in --mcp-config, "
            "storing its tokens under NARE_HOME; nare run then refreshes them"
        ),
    )
    login_parser.add_argument("alias", help="the server's alias in --mcp-config")
    login_parser.add_argument(
        "--mcp-config",
        metavar="PATH",
        help="JSON file of MCP servers; without it, the servers nare mcp add "
        "configured for the user and this (trusted) project",
    )
    login_parser.add_argument(
        "--timeout",
        type=float,
        default=mcp_auth.DEFAULT_LOGIN_TIMEOUT,
        metavar="SECONDS",
        help="how long to wait for the browser to finish (default 300)",
    )
    logout_parser = mcp_sub.add_parser(
        "logout",
        help=(
            "delete the stored OAuth tokens for a server, revoking them at its "
            "authorization server when it advertises a revocation endpoint"
        ),
    )
    logout_parser.add_argument("alias", help="the server's alias")
    logout_parser.add_argument(
        "--mcp-config",
        metavar="PATH",
        help=(
            "JSON file of MCP servers; needed to revoke the token at the server "
            "(without it the tokens are only deleted)"
        ),
    )
    add_parser = mcp_sub.add_parser(
        "add",
        help="add a server to the user's config (NARE_HOME/mcp.json) or with "
        "--scope project to this project's .mcp.json: nare mcp add <name> -- "
        "<command...>, or nare mcp add <name> --url <url>; nare mcp add --help",
        add_help=False,
    )
    add_parser.add_argument("arguments", nargs=argparse.REMAINDER)
    list_parser = mcp_sub.add_parser(
        "list", help="list the user's and this project's servers"
    )
    list_parser.add_argument("--json", action="store_true", help="one JSON array")
    get_parser = mcp_sub.add_parser(
        "get", help="show one server, its env and header values hidden"
    )
    get_parser.add_argument("name")
    remove_parser = mcp_sub.add_parser("remove", help="remove a server")
    remove_parser.add_argument("name")
    remove_parser.add_argument("-s", "--scope", choices=("user", "project"))
    trust_parser = mcp_sub.add_parser(
        "trust",
        help="trust this project's .mcp.json as it is now, so nare, nare -p and "
        "nare exec start its servers; --revoke takes that back",
    )
    trust_parser.add_argument("--revoke", action="store_true")
    run_parser = sub.add_parser(
        "run", help="run a task headlessly", formatter_class=AliasHelpFormatter
    )
    add_run_command_flags(run_parser)

    acp_parser = sub.add_parser(
        "acp", help="serve editors over the Agent Client Protocol on stdin and stdout"
    )
    add_run_flags(acp_parser)
    acp_parser.set_defaults(stream=True)
    acp_parser.add_argument(
        "--model-option",
        action="append",
        default=[],
        metavar="NAME",
        help="offer another model on this provider in the editor picker (repeatable)",
    )
    acp_parser.add_argument(
        "--login", action="store_true", help="sign in from the editor's terminal"
    )
    tui_parser = sub.add_parser(
        "tui",
        help="work with nare in a terminal UI, or watch a run with --attach",
        formatter_class=AliasHelpFormatter,
    )
    tui_parser.add_argument(
        "prompt", nargs="?", help="the task to start with; without one, type it"
    )
    tui_parser.add_argument(
        "--attach",
        metavar="PATH",
        help="watch the session file at PATH, read-only; other flags are ignored",
    )
    add_run_flags(tui_parser)
    tui_parser.set_defaults(stream=True)
    tui_parser.add_argument("--fork", action="store_true", help=FORK_HELP)
    return parser


def add_run_command_flags(run_parser: argparse.ArgumentParser) -> None:
    """Every `nare run` option, in the order `nare contract` lists them. nare -p
    and nare exec take the same set, so a script moves between them freely."""
    run_parser.add_argument(
        "prompt", nargs="?", help="the task, as plain text; - reads UTF-8 stdin"
    )
    run_parser.add_argument(
        "--prompt-file", metavar="PATH", help="read the UTF-8 task file"
    )
    run_parser.add_argument(
        "--stream",
        action="store_true",
        default=stream_from_env(os.environ),
        help="stream text/reasoning while each model turn runs (env: NARE_STREAM)",
    )
    jsonl = run_parser.add_argument(
        "--jsonl", action="store_true", help="emit typed JSONL on stdout"
    )
    # Codex's spelling, which as a prefix of --jsonl always meant it.
    add_alias(run_parser, jsonl, "--json", action="store_true")
    yes = run_parser.add_argument(
        "--yes",
        action="store_true",
        help="approve every tool call (required for unattended runs)",
    )
    # Claude Code's and Codex's spellings of --yes.
    for spelling in (
        "--dangerously-skip-permissions",
        "--dangerously-bypass-approvals-and-sandbox",
        "--yolo",
    ):
        add_alias(run_parser, yes, spelling, action="store_true")
    modes = run_parser.add_argument(
        "--permission-mode",
        dest="alias_permission_mode",
        choices=PERMISSION_MODES,
        help=(
            "Claude Code's approval modes: default asks at a terminal, as without "
            "--yes; acceptEdits also approves write and edit unasked in the "
            "working folders; plan allows "
            "only the read-only tools (read, list, search, ask); "
            "bypassPermissions is --yes"
        ),
    )
    approval = run_parser.add_argument(
        "--ask-for-approval",
        "-a",
        dest="alias_ask_for_approval",
        choices=ASK_FOR_APPROVAL,
        help="Codex's approval policy: never is --yes; on-request asks as without it",
    )
    sandbox = run_parser.add_argument(
        "--sandbox",
        "-s",
        dest="alias_sandbox",
        choices=SANDBOX_MODES,
        help=(
            "Codex's sandbox: read-only allows only the read-only tools; "
            "workspace-write is --bash-sandbox, with --root defaulting to the "
            "working directory; danger-full-access is no sandbox, the default"
        ),
    )
    for action in (modes, approval, sandbox):
        _mark(action, nare_exact=True)
    run_parser.add_argument(
        "--contract",
        type=int,
        help=(
            "the contract version the caller speaks. nare refuses to start when "
            "it speaks a different one, rather than emitting a stream the caller "
            f"would mis-read (this nare: {CONTRACT_VERSION})"
        ),
    )
    schema = run_parser.add_argument(
        "--schema",
        help=(
            "a JSON Schema file the final answer must satisfy. nare validates a "
            "documented subset (types, properties and maps, enum and const, string, "
            "array and number bounds, anyOf/oneOf/allOf, local $ref) and refuses a "
            "schema using anything else rather than validating it only in part"
        ),
    )
    # Claude Code's and Codex's spellings, which also take the schema inline.
    add_alias(run_parser, schema, "--json-schema", stands_for="--schema")
    add_alias(run_parser, schema, "--output-schema", stands_for="--schema")
    run_parser.add_argument(
        "--structured-output",
        choices=STRUCTURED_OUTPUT_MODES,
        help=(
            "select answer encoding: json_schema (all real providers), or "
            "json_object/tool_call (openai only). Applies to structural correction "
            "turns and tool-free runs. Domain corrections restore approved tools. "
            "nare still validates every answer against --schema"
        ),
    )
    run_parser.add_argument(
        "--max-tool-calls",
        type=int,
        metavar="N",
        help=(
            "run at most N tool calls in this invocation, built-in and MCP. "
            "Past the cap a call is refused and the model told to answer; one "
            "that calls again ends the run with stop_reason tool_calls"
        ),
    )
    run_parser.add_argument(
        "--max-corrections",
        type=int,
        metavar="N",
        help=(
            "allow N corrections across answer, schema, read, command and work "
            "checks (default 1). With N above 1 a schema correction is free "
            "when the answer has fewer distinct errors than any earlier one"
        ),
    )
    run_parser.add_argument(
        "--separate-corrections",
        action="store_true",
        help="apply --max-corrections independently to each kind of correction",
    )
    run_parser.add_argument(
        "--adaptive-effort",
        action="store_true",
        help="choose low, medium or high effort from the task "
        "and raise it after verification failures",
    )
    run_parser.add_argument(
        "--escalate-model",
        metavar="MODEL",
        help="send the conversation to this model on the same provider "
        "after two failed checks. Requires verification and --max-corrections "
        "of at least 2",
    )
    run_parser.add_argument(
        "--max-tool-repeats",
        type=int,
        metavar="N",
        help="stop at N repeated tool calls without progress (N >= 2)",
    )
    run_parser.add_argument(
        "--report-test-changes",
        action="store_true",
        help="include added, modified and deleted tests and specs in the result",
    )
    run_parser.add_argument(
        "--test-pattern",
        action="append",
        default=[],
        metavar="GLOB",
        help="also treat root-relative paths matching GLOB as tests and report changes",
    )
    run_parser.add_argument(
        "--protect-tests",
        action="store_true",
        help="block test edits and report any indirect changes as errors",
    )
    run_parser.add_argument(
        "--save-tool-output",
        action="store_true",
        help="save large redacted tool results for read and search",
    )
    run_parser.add_argument(
        "--require-unchanged",
        action="append",
        default=[],
        metavar="FILE",
        help="compare a file's final contents and permissions with its starting "
        "state under the root. Repeat for more files",
    )
    run_parser.add_argument(
        "--verify-command",
        metavar="ARGV",
        help="verify final work with a trusted JSON argv. Keep the verifier "
        "outside the working roots. A nonzero exit requests a repair",
    )
    run_parser.add_argument(
        "--verify-timeout",
        type=float,
        metavar="SECONDS",
        help=f"timeout per --verify-command (default {COMMAND_TIMEOUT_DEFAULT:g})",
    )
    run_parser.add_argument(
        "--check-command",
        metavar="ARGV",
        help=(
            "a caller check this command line runs on a final answer that passes "
            "--schema: a JSON array argv, run without a shell, in --root, without "
            'the provider credentials, such as \'["python3", "check.py"]\'. It '
            'reads {"answer", "reads"} as JSON on stdin and prints a JSON list '
            "of errors; its errors are corrected like schema errors, under "
            "--max-corrections. A non-zero exit, a timeout or other output ends "
            "the run with an error"
        ),
    )
    run_parser.add_argument(
        "--allow-check-in-root",
        action="store_true",
        help=(
            "run a --check-command that names a file inside --root or an "
            "--add-root even though the run allows write, edit or bash, which can "
            "rewrite it. Without this flag such a run never starts"
        ),
    )
    run_parser.add_argument(
        "--check-timeout",
        type=float,
        metavar="SECONDS",
        help=(
            "how long --check-command may run on one answer before it is killed "
            f"(default {COMMAND_TIMEOUT_DEFAULT:g})"
        ),
    )
    run_parser.add_argument(
        "--max-cutoffs",
        type=int,
        default=CUTOFFS_DEFAULT,
        metavar="N",
        help=(
            "correct up to N replies cut off at the output cap or by repeating "
            "one span, in this invocation. A correction tells the model to "
            "reason briefly and answer completely, and the reply's tool calls "
            "do not run. Past N the run ends error with stop_reason max_tokens "
            "or repetition. 0 ends at the first cut "
            f"(default {CUTOFFS_DEFAULT})"
        ),
    )
    run_parser.add_argument(
        "--require-answer",
        action="store_true",
        help="require nonblank answer text and correct a tool-use stop without "
        "a call (shares --max-corrections)",
    )
    run_parser.add_argument(
        "--require-decision",
        action="store_true",
        help="ask about missing setting values, ambiguous removals and test conflicts",
    )
    run_parser.add_argument(
        "--require-commands",
        action="store_true",
        help="check one exact bash command or numbered sequence in this prompt "
        "before accepting an answer (requires bash)",
    )
    run_parser.add_argument(
        "--require-reads",
        type=int,
        metavar="N",
        help=(
            "hold the final answer until the run has read at least N distinct "
            "files (read tool, inside --root). A hold is a correction, charged "
            "against --max-corrections; the result lists the files read"
        ),
    )
    run_parser.add_argument(
        "--require-read",
        action="append",
        metavar="PATH",
        help=(
            "hold the final answer until the run has read PATH (repeatable, "
            "relative to --root). Same budget and result as --require-reads"
        ),
    )
    run_parser.add_argument(
        "--require-cited-reads",
        action="append",
        metavar="POINTER",
        help=(
            "hold the final answer until the run has read each path the answer "
            "cites: POINTER is a JSON pointer into the --schema answer, and * "
            "matches any array index or object key, e.g. /checks/*/path "
            "(repeatable; quote it in the shell). Needs --schema and the read "
            "tool. Same budget and result as --require-reads"
        ),
    )
    run_parser.add_argument(
        "--cited-read-map",
        metavar="FILE",
        help=(
            "JSON file mapping a value the answer cites to the --root-relative "
            "path, or list of paths, whose read satisfies it, for an answer that "
            "cites files under other names than they were read. Any one listed "
            "path counts; an unmapped value is compared as cited. Needs "
            "--require-cited-reads"
        ),
    )
    run_parser.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help=(
            "wall clock for this invocation. At the deadline nare stops the "
            "model or tool call in flight, kills the bash commands this run "
            "started, saves the session and writes a result with stop_reason "
            "timeout. SIGTERM and SIGINT do the same with stop_reason interrupted"
        ),
    )
    run_parser.add_argument(
        "--compaction",
        choices=COMPACTION_MODES,
        # Empty counts as unset. argparse does not check a default against
        # choices, so main() refuses an unknown NARE_COMPACTION itself.
        default=os.environ.get("NARE_COMPACTION") or COMPACTION_DEFAULT,
        help=(
            "what nare does first at the compaction point: elide shortens old "
            "tool output (default); summary has the model summarize its oldest "
            "turns, which the summary replaces, and elides only when that is "
            "skipped or fails. Per invocation, not saved (env: NARE_COMPACTION)"
        ),
    )
    # argparse applies type= to a string default, so an environment value is
    # parsed here, and an empty one is unset, as for --compaction.
    run_parser.add_argument(
        "--compaction-trigger",
        type=_share_of("NARE_COMPACTION_TRIGGER"),
        metavar="SHARE",
        default=os.environ.get("NARE_COMPACTION_TRIGGER") or TRIGGER,
        help=(
            "the share of the context window at which compaction starts, "
            f"0 < target < trigger <= 1 (default {TRIGGER}). Lower it for a "
            "model that degrades before its window is full. A lower trigger needs "
            "a lower --compaction-target too. Per invocation, not saved "
            "(env: NARE_COMPACTION_TRIGGER)"
        ),
    )
    run_parser.add_argument(
        "--compaction-target",
        type=_share_of("NARE_COMPACTION_TARGET"),
        metavar="SHARE",
        default=os.environ.get("NARE_COMPACTION_TARGET") or TARGET,
        help=(
            "the share of the context window that elision stops at, below "
            f"--compaction-trigger (default {TARGET}). Per invocation, not "
            "saved (env: NARE_COMPACTION_TARGET)"
        ),
    )
    _mark(
        run_parser.add_argument(
            "--project-instructions",
            dest="load_instructions",
            action="store_true",
            help=(
                "add the project's AGENTS.md files (CLAUDE.md where a directory has "
                "none) after the system prompt, as nare -p does by default. Off "
                "in nare run, so its prompt is only what the caller sent"
            ),
        ),
        nare_exact=True,
    )
    add_run_flags(run_parser)
    run_parser.add_argument("--fork", action="store_true", help=FORK_HELP)


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse a subcommand's argv, then settle its aliases. A conflict between
    an alias and its canonical flag raises ValueError, which is exit 2."""
    parser = build_parser()
    args = parser.parse_args(argv)
    command = getattr(args, "command", None)
    [sub] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if command in ("run", "tui", "acp"):
        resolve_aliases(sub.choices[command], argv[1:], args)
    return args


def resolve_aliases(
    parser: argparse.ArgumentParser, argv: list[str], args: argparse.Namespace
) -> None:
    """Move each alias's value onto the option it stands for.

    An alias given beside its canonical flag with a different value is a
    conflict, named with both spellings. A flag is "given" when its spelling
    is on the command line: a value from the environment is a default, which
    an alias overrides as the flag itself would.
    """
    words = argv[: argv.index("--")] if "--" in argv else argv
    origin: dict[str, str] = {}
    for action in parser._actions:
        spelled = _spelled(action, words)
        if spelled and not action.dest.startswith("alias_"):
            origin[action.dest] = spelled

    def put(dest: str, value: Any, flag: str, same: Callable[[Any], Any] = str) -> None:
        if dest in origin and same(getattr(args, dest)) != same(value):
            raise ValueError(f"{flag} conflicts with {origin[dest]}: give one of them")
        setattr(args, dest, value)
        origin.setdefault(dest, flag)

    def tool_set(value: Any) -> frozenset[str]:
        return frozenset(n.strip() for n in str(value).split(",") if n.strip())

    args.accept_edits = False
    deny_only = False
    approved: set[str] = set()
    allow_patterns: list[str] = []
    for action in parser._actions:
        if not action.dest.startswith("alias_"):
            continue
        value = getattr(args, action.dest, None)
        if value is None:
            continue
        flag = _spelled(action, words) or _name(action)
        canonical: argparse.Action | None = getattr(action, "nare_alias_of", None)
        if canonical is not None and action.nargs == 0:
            setattr(args, canonical.dest, True)
        elif canonical is not None and isinstance(action, argparse._AppendAction):
            setattr(args, canonical.dest, [*getattr(args, canonical.dest), *value])
        elif canonical is not None:
            put(canonical.dest, value, flag)
        elif action.dest == "alias_allowed_tools":
            # Approval, as in Claude Code, not a tool set (#350): --tools
            # narrows, and this leaves the others available.
            names, patterns = _claude_tools(value, flag)
            approved |= names
            allow_patterns += patterns
        elif action.dest == "alias_disallowed_tools":
            names, patterns = _claude_tools(value, flag)
            unknown = sorted(names - frozenset(TOOLS))
            if unknown:
                raise ValueError(
                    f"{flag} names built-in tools only, not {', '.join(unknown)}; "
                    "name the tools to allow in --tools instead"
                )
            if names:
                deny_only = args.tools is None
                base = frozenset(TOOLS) if args.tools is None else tool_set(args.tools)
                args.tools = ",".join(sorted(base - names)) or "none"
            args.bash_deny = [*args.bash_deny, *patterns]
        elif action.dest == "alias_permission_mode":
            if value == "bypassPermissions":
                args.yes = True
            elif value == "acceptEdits":
                args.accept_edits = True
            elif value == "plan":
                put("tools", READ_ONLY_TOOLS, f"{flag} plan", tool_set)
        elif action.dest == "alias_ask_for_approval":
            if value == "never":
                args.yes = True
        elif action.dest == "alias_sandbox":
            if value == "read-only":
                put("tools", READ_ONLY_TOOLS, f"{flag} read-only", tool_set)
            elif value == "workspace-write":
                args.bash_sandbox = True
                if args.root is None:
                    args.root = os.getcwd()
            elif args.bash_sandbox:
                raise ValueError(
                    f"{flag} danger-full-access conflicts with --bash-sandbox: "
                    "give one of them"
                )
    for text, path in (
        ("system", "system_file"),
        ("append_system", "append_system_file"),
    ):
        if (
            getattr(args, text, None) is not None
            and getattr(args, path, None) is not None
        ):
            raise ValueError(
                f"{origin.get(text, text)} conflicts with {origin.get(path, path)}: "
                "give one of them"
            )
    # After every alias, since --tools, plan, read-only and --disallowed-tools
    # may each narrow the set: approval never adds a tool, so a rule for bash
    # in a run without it does nothing.
    if args.tools is None or "bash" in tool_set(args.tools):
        args.bash_allow = [*args.bash_allow, *allow_patterns]
    args.approved_tools = sorted(approved)
    # `nare tui` and bare `nare` have no --yes. Under contract 3 this flag
    # narrowed the run: an old command line under --yes would now run every
    # tool unasked, so it says so, unless the caller pins contract 4 and so
    # already speaks the new meaning.
    yes = getattr(args, "yes", False)
    pinned = getattr(args, "contract", None) == CONTRACT_VERSION
    widens = args.tools is None or deny_only
    if (approved or allow_patterns) and yes and widens and not pinned:
        print(
            "nare: warning: --allowed-tools approves the tools it names and "
            "leaves the others available, and --yes approves every call; pass "
            "--tools to narrow the run",
            file=sys.stderr,
        )
    args.mcp_allow_all = args.tools is None or deny_only
    # A schema given inline, as Claude Code's --json-schema takes it.
    args.schema_text = None
    schema = getattr(args, "schema", None)
    if schema is not None and origin.get("schema") != "--schema":
        if schema.lstrip().startswith("{"):
            args.schema_text, args.schema = schema, None
    if "provider" not in origin and not os.environ.get("NARE_PROVIDER"):
        args.provider = default_provider(args.base_url)
    if "model" not in origin and not os.environ.get("NARE_MODEL"):
        args.model = default_model(args.provider)
    _split_model(args, origin)


def _spelled(action: argparse.Action, words: list[str]) -> str | None:
    """The spelling of `action` used on the command line, if any."""
    for word in words:
        for option in action.option_strings:
            if word == option or (
                option.startswith("--") and word.startswith(option + "=")
            ):
                return option
    return None


def _claude_tools(values: list[str], flag: str) -> tuple[frozenset[str], list[str]]:
    """Tool names and bash patterns from Claude Code's tool rules: names comma
    or space separated, Claude's or nare's, mcp__server__tool for an MCP tool,
    and Bash(PATTERN) for a bash command rule. PATTERN:* is PATTERN and
    anything after it, as Claude Code reads it."""
    names: set[str] = set()
    patterns: list[str] = []
    for word in _tool_words(values):
        rule = re.fullmatch(r"(\w+)\((.*)\)", word, re.DOTALL)
        name = rule.group(1) if rule else word
        name = CLAUDE_TOOLS.get(name, name)
        if name.startswith("mcp__"):
            name = name[len("mcp__") :]
        if rule is None:
            names.add(name)
            continue
        if name != "bash":
            raise ValueError(f"{flag}: only Bash takes a pattern, not {word}")
        pattern = rule.group(2).strip()
        if pattern.endswith(":*"):
            prefix = pattern[:-2].rstrip()
            patterns += [prefix, f"{prefix} *"]
        elif pattern and pattern != "*":
            patterns.append(pattern)
        else:
            names.add("bash")  # Bash() and Bash(*) are every command
    return frozenset(names), patterns


def _tool_words(values: list[str]) -> list[str]:
    """Split on commas and spaces outside parentheses: Bash(git log:*) is one."""
    words: list[str] = []
    for value in values:
        depth, current = 0, ""
        for char in value:
            depth += char == "("
            depth -= char == ")" and depth > 0
            if depth == 0 and (char == "," or char.isspace()):
                if current:
                    words.append(current)
                current = ""
            else:
                current += char
        if current:
            words.append(current)
    return words


def _split_model(args: argparse.Namespace, origin: dict[str, str]) -> None:
    """--model provider/model picks the provider, but only where nothing else
    names one: an explicit provider, NARE_PROVIDER or an endpoint keeps the
    value whole, since a proxy's model names carry prefixes of their own."""
    model = getattr(args, "model", None)
    if (
        "model" not in origin
        or not isinstance(model, str)
        or "/" not in model
        or "provider" in origin
        or os.environ.get("NARE_PROVIDER")
        or getattr(args, "base_url", None)
    ):
        return
    provider, name = model.split("/", 1)
    if provider in PROVIDERS and name:
        args.provider, args.model = provider, name


def _share_of(name: str) -> Callable[[str], float]:
    """A --compaction-trigger or --compaction-target value. The message names the
    environment variable too, since argparse also parses a value taken from it."""

    def share(text: str) -> float:
        try:
            return float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"not a number: {text!r} (the flag, or {name} when unset)"
            ) from None

    return share


def _wrapup_share(text: str) -> float | None:
    """A --budget-wrapup value: a share of the budget, or off."""
    if text.strip().lower() == "off":
        return None
    try:
        return float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a share or off: {text!r} (the flag, or NARE_BUDGET_WRAPUP when unset)"
        ) from None


def add_run_flags(parser: argparse.ArgumentParser) -> None:
    """The flags nare run and nare tui share, so the two cannot drift."""
    parser.add_argument(
        "--request-timeout",
        type=float,
        metavar="SECONDS",
        default=os.environ.get("NARE_REQUEST_TIMEOUT"),
        help="HTTP timeout for each model request, on both providers: the "
        "longest wait to connect or for the next bytes (default 600; "
        "env: NARE_REQUEST_TIMEOUT)",
    )
    parser.add_argument(
        "--request-retries",
        type=int,
        metavar="N",
        default=os.environ.get("NARE_REQUEST_RETRIES", RETRIES_DEFAULT),
        help="resend a model request up to N times after a transient failure "
        "(timeout, dropped connection, HTTP 429/502/503/504/524/529); 0 never "
        f"resends (default {RETRIES_DEFAULT}; env: NARE_REQUEST_RETRIES)",
    )
    parser.add_argument(
        "--request-retry-seconds",
        type=float,
        metavar="SECONDS",
        default=os.environ.get("NARE_REQUEST_RETRY_SECONDS", RETRY_SECONDS_DEFAULT),
        help="most seconds one model request waits between its retries "
        f"(default {RETRY_SECONDS_DEFAULT:g}; env: NARE_REQUEST_RETRY_SECONDS)",
    )
    # Admission queueing is not a retry: a capacity refusal is waited out and
    # resent unchanged, on its own budget, and --request-retries 0 still never
    # resends a failed request. Off unless asked for, so a run that does not
    # ask for it behaves as it always has.
    parser.add_argument(
        "--capacity-queue",
        action="store_true",
        default=capacity_queue_from_env(os.environ),
        help="wait out a provider capacity refusal (HTTP 429 with a capacity "
        "marker, sent before any response) and resend the same request, "
        "instead of failing it; not a retry, and off by default "
        "(env: NARE_CAPACITY_QUEUE)",
    )
    parser.add_argument(
        "--capacity-wait-seconds",
        type=float,
        metavar="SECONDS",
        default=os.environ.get("NARE_CAPACITY_WAIT_SECONDS"),
        help="most seconds one request may spend queued on capacity refusals "
        f"(default {CAPACITY_WAIT_DEFAULT:g}; needs --capacity-queue; "
        "env: NARE_CAPACITY_WAIT_SECONDS)",
    )
    parser.add_argument(
        "--capacity-refusals",
        type=int,
        metavar="N",
        default=os.environ.get("NARE_CAPACITY_REFUSALS"),
        help="most capacity refusals one run queues before the error surfaces "
        f"as it would without the queue (default {CAPACITY_REFUSALS_DEFAULT}; "
        "needs --capacity-queue; env: NARE_CAPACITY_REFUSALS)",
    )
    # Adaptive limiting is opt-in on top of the queue. Off, and with the queue
    # alone, a run behaves as #288 made it.
    parser.add_argument(
        "--capacity-adaptive",
        action="store_true",
        default=capacity_adaptive_from_env(os.environ),
        help="adapt the in-flight limit on this provider route: a capacity "
        "refusal cuts it, a quiet period raises it by one; needs "
        "--capacity-queue; off by default (env: NARE_CAPACITY_ADAPTIVE)",
    )
    parser.add_argument(
        "--capacity-ceiling",
        type=int,
        metavar="N",
        default=os.environ.get("NARE_CAPACITY_CEILING"),
        help="most requests in flight on the route, and the limit's ceiling "
        f"(default {CEILING_DEFAULT}; needs --capacity-adaptive; "
        "env: NARE_CAPACITY_CEILING)",
    )
    parser.add_argument(
        "--capacity-floor",
        type=int,
        metavar="N",
        default=os.environ.get("NARE_CAPACITY_FLOOR"),
        help="the lowest limit a refusal can cut to "
        f"(default {FLOOR_DEFAULT}; needs --capacity-adaptive; "
        "env: NARE_CAPACITY_FLOOR)",
    )
    parser.add_argument(
        "--capacity-quiet-seconds",
        type=float,
        metavar="SECONDS",
        default=os.environ.get("NARE_CAPACITY_QUIET_SECONDS"),
        help="seconds without a refusal before the limit rises by one "
        f"(default {QUIET_SECONDS_DEFAULT:g}; needs --capacity-adaptive; "
        "env: NARE_CAPACITY_QUIET_SECONDS)",
    )
    parser.add_argument(
        "--capacity-shared-dir",
        metavar="PATH",
        default=os.environ.get("NARE_CAPACITY_SHARED_DIR"),
        help="a local directory where every nare process on this host that "
        "names it shares one limit for the route (POSIX file locks; not on "
        "network filesystems; needs --capacity-adaptive; "
        "env: NARE_CAPACITY_SHARED_DIR)",
    )
    parser.add_argument(
        "--proxy-num-retries",
        type=int,
        help="send num_retries to an OpenAI-compatible proxy (unset: omit); "
        "0 disables LiteLLM router retries, not fallbacks",
    )
    parser.add_argument(
        "--cache-breakpoints",
        action="store_true",
        default=cache_breakpoints_from_env(os.environ),
        help="mark prompt-cache breakpoints (cache_control) on the openai "
        "provider's requests, for a proxy that forwards them to a caching "
        "backend; off by default because some servers reject unknown fields. "
        "The anthropic provider always marks them (env: NARE_CACHE_BREAKPOINTS)",
    )
    parser.add_argument(
        "--provider",
        choices=PROVIDERS,
        default=os.environ.get("NARE_PROVIDER") or DEFAULT_PROVIDER,
        help="model provider (default vanik): anthropic, bedrock for Claude "
        "on Amazon Bedrock "
        "(AWS credentials, --region), or openai for anything speaking Chat "
        "Completions, including a proxy or a local server via --base-url, "
        "vanik for the Vanik AI API (vanik-staging for its staging deployment), "
        "or fake to replay a --replay script with no key or network "
        "(env: NARE_PROVIDER)",
    )
    parser.add_argument(
        "--replay",
        metavar="FILE",
        help="the JSON script of replies --provider fake replays, one per turn",
    )
    parser.add_argument(
        "--model",
        "-m",
        default=os.environ.get("NARE_MODEL")
        or default_model(os.environ.get("NARE_PROVIDER") or DEFAULT_PROVIDER),
        help="model name (default glm-5.3-flash on Vanik, env: NARE_MODEL). "
        "provider/model, such as "
        "openai/gpt-5, also picks the provider when neither --provider, "
        "NARE_PROVIDER nor --base-url names one; otherwise it is the model name",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("NARE_BASE_URL"),
        help="override the vendor endpoint (env: NARE_BASE_URL); on bedrock, "
        "the runtime endpoint, for a VPC interface endpoint",
    )
    parser.add_argument(
        "--region",
        help="AWS region for --provider bedrock. Without it: NARE_AWS_REGION, "
        "then AWS_REGION, then AWS_DEFAULT_REGION, then the active profile's "
        "region in the AWS config file",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        help="sampling temperature; not accepted by the anthropic provider",
    )
    parser.add_argument(
        "--max-tokens", type=int, help="output token cap (default 8192)"
    )
    parser.add_argument(
        "--context-window",
        type=int,
        default=os.environ.get("NARE_CONTEXT_WINDOW"),
        help="context window for elision (env: NARE_CONTEXT_WINDOW; "
        "else backend or 32000)",
    )
    parser.add_argument(
        "--budget-tokens",
        type=int,
        default=os.environ.get("NARE_BUDGET_TOKENS"),
        help="session token budget, including input, output and cache "
        "(env: NARE_BUDGET_TOKENS)",
    )
    budget_usd = parser.add_argument(
        "--budget-usd",
        type=float,
        default=os.environ.get("NARE_BUDGET_USD"),
        help="cumulative session dollar budget (env: NARE_BUDGET_USD)",
    )
    add_alias(parser, budget_usd, "--max-budget-usd", type=float)
    # argparse applies type= to a string default, so an environment value is
    # parsed here, as for --compaction-trigger.
    parser.add_argument(
        "--budget-wrapup",
        type=_wrapup_share,
        metavar="SHARE|off",
        default=os.environ.get("NARE_BUDGET_WRAPUP") or BUDGET_WRAPUP_DEFAULT,
        help=(
            "with --budget-tokens or --budget-usd: once this invocation crosses "
            "this share of its budget, or the next turn is not expected to fit in "
            "what is left, "
            "the next turn is its last. Tools are disabled and the model is told "
            "to answer now; an accepted answer ends done with stop_reason "
            "budget_wrapup. 0 < SHARE <= 1, or off to stop at the budget with no "
            f"final turn (default {BUDGET_WRAPUP_DEFAULT}; env: NARE_BUDGET_WRAPUP)"
        ),
    )
    parser.add_argument(
        "--budget-cache-read-weight",
        type=float,
        metavar="WEIGHT",
        default=os.environ.get("NARE_BUDGET_CACHE_READ_WEIGHT"),
        help=(
            "count each cache read token as WEIGHT of a token against "
            "--budget-tokens, 0 to 1. Usage is reported unweighted; the result's "
            "budget.counted_tokens is what the budget counted. Saved with the "
            "budget (default 1, every token in full; "
            "env: NARE_BUDGET_CACHE_READ_WEIGHT)"
        ),
    )
    parser.add_argument(
        "--effort",
        choices=EFFORTS,
        help="reasoning effort. anthropic: output_config.effort with adaptive "
        "thinking, and a model that does not take a level refuses it. openai: "
        "sent as reasoning_effort, and what a level means is the server's",
    )
    parser.add_argument(
        "--thinking-budget",
        type=int,
        metavar="TOKENS",
        help="anthropic only: a fixed thinking budget (thinking.budget_tokens), "
        "for the older models that still need one; current models refuse it, "
        "so use --effort there",
    )
    # Each file route is exclusive with its argv form, as --prompt-file is
    # with a positional prompt: a caller that sent both meant one of them.
    system = parser.add_mutually_exclusive_group()
    system_text = system.add_argument(
        "--system",
        metavar="TEXT",
        help="replace nare's default system prompt with TEXT; --system '' sends none",
    )
    system_file = system.add_argument(
        "--system-file",
        metavar="PATH",
        help="--system, read from a UTF-8 file, which keeps it out of argv",
    )
    add_alias(parser, system_text, "--system-prompt")
    add_alias(parser, system_file, "--system-prompt-file")
    append = parser.add_mutually_exclusive_group()
    append_text = append.add_argument(
        "--append-system",
        metavar="TEXT",
        help="add TEXT after the system prompt: the default, or --system's",
    )
    append_file = append.add_argument(
        "--append-system-file",
        metavar="PATH",
        help="--append-system, read from a UTF-8 file",
    )
    add_alias(parser, append_text, "--append-system-prompt")
    add_alias(parser, append_file, "--append-system-prompt-file")
    parser.add_argument(
        "--tools",
        help=(
            "comma-separated tools this run may call "
            f"(default all: {','.join(sorted(TOOLS))}; 'none' allows no tool)"
        ),
    )
    tool_list = parser.add_argument(
        "--allowed-tools",
        "--allowedTools",
        dest="alias_allowed_tools",
        action="append",
        metavar="TOOLS",
        help=(
            "approve these tools' calls without asking, as Claude Code's flag "
            "does, and leave the other tools available (--tools narrows the "
            "set): names comma or space separated and repeatable, in nare's "
            "names or Claude Code's (Read, Edit, Bash...). Bash(PATTERN) adds "
            "PATTERN to --bash-allow; Bash(git log:*) is git log and anything "
            "after it"
        ),
    )
    _mark(tool_list, nare_exact=True)
    tool_denials = parser.add_argument(
        "--disallowed-tools",
        "--disallowedTools",
        dest="alias_disallowed_tools",
        action="append",
        metavar="TOOLS",
        help=(
            "built-in tools this run may not call, in the same spellings; "
            "Bash(PATTERN) adds PATTERN to --bash-deny instead"
        ),
    )
    _mark(tool_denials, nare_exact=True)
    parser.add_argument(
        "--root",
        help=(
            "confine read, write and edit to this directory, and run bash in "
            "it. bash is given it as a working directory, not a jail: a shell "
            "can still walk upward, and confining it is the sandbox's job"
        ),
    )
    add_root = parser.add_argument(
        "--add-root",
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "let read, write, edit, list and search also reach this directory, "
            "under the same symlink and .. rules as --root. Relative paths and "
            "bash's working directory stay --root; with --bash-sandbox bash may "
            "write here too. Needs --root. Repeatable"
        ),
    )
    add_alias(parser, add_root, "--add-dir", action="append")
    parser.add_argument(
        "--no-stale-check",
        action="store_true",
        help="allow writes to files changed since the last read or write",
    )
    parser.add_argument(
        "--bash-credentials",
        action="store_true",
        help=(
            "let bash commands see the provider credentials nare reads "
            "(ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, OPENAI_API_KEY); "
            "withheld by default, and recorded in the session's policy"
        ),
    )
    parser.add_argument(
        "--bash-allow",
        action="append",
        default=[],
        metavar="PATTERN",
        help=(
            "let a bash command matching PATTERN run without asking; a line of "
            "several commands runs only when every one matches. Repeatable. "
            "* matches any run of characters, ? one. See docs/contract.md, "
            "Bash command rules"
        ),
    )
    parser.add_argument(
        "--bash-deny",
        action="append",
        default=[],
        metavar="PATTERN",
        help=(
            "refuse a bash command matching PATTERN, even with --yes; a deny "
            "also matches a command run through a wrapper such as env, xargs, "
            "sh -c or find -exec. Deny wins over --bash-allow. Repeatable"
        ),
    )
    parser.add_argument(
        "--bash-max-timeout",
        type=int,
        metavar="SECONDS",
        default=os.environ.get("NARE_BASH_MAX_TIMEOUT", BASH_MAX_TIMEOUT_DEFAULT),
        help=(
            f"maximum duration of a bash call (default {BASH_MAX_TIMEOUT_DEFAULT}s, "
            "env NARE_BASH_MAX_TIMEOUT)"
        ),
    )
    parser.add_argument(
        "--bash-sandbox",
        action="store_true",
        help=(
            "run each bash command under the OS sandbox: writes only in --root "
            "and a private temp dir, credential folders unreadable, no network "
            "unless --bash-network. Needs --root. macOS (sandbox-exec) and Linux "
            "(bubblewrap). Refused where unavailable, never run unconfined"
        ),
    )
    parser.add_argument(
        "--bash-network",
        action="store_true",
        help="with --bash-sandbox, let bash commands use the network",
    )
    parser.add_argument(
        "--resume",
        "-r",
        nargs="?",
        const="",
        help="continue the session at this path, writing it back unless "
        "--session says otherwise. nare tui with no path picks one of this "
        "directory's saved sessions",
    )
    parser.add_argument(
        "--mcp-config",
        help="JSON file of named MCP stdio or Streamable HTTP servers, in nare's "
        "format or Claude Code's mcpServers format",
    )
    strict = parser.add_argument(
        "--strict-mcp-config",
        action="store_true",
        help="load only the servers --mcp-config names. nare run always does; "
        "nare, nare -p and nare exec otherwise add the user's and the trusted "
        "project's",
    )
    _mark(strict, nare_exact=True)
    parser.add_argument(
        "--mcp-defer",
        action="store_true",
        help="keep MCP tool definitions out of the request: the model finds a "
        "tool with mcp_search, loads it with mcp_load and calls it with mcp_call",
    )
    parser.add_argument(
        "--command-tools",
        help="JSON file of tools this command line runs: an object keyed by tool "
        "name, each with description, input_schema, command (an argv) and an "
        "optional timeout in seconds",
    )
    parser.add_argument(
        "--image-input",
        action="store_true",
        help="declare that the selected model accepts PNG/JPEG image input",
    )
    parser.add_argument("--session", help="write the session to this path")
    parser.add_argument(
        "--max-turns",
        type=int,
        default=MAX_TURNS_DEFAULT,
        help=f"stop after this many turns (default {MAX_TURNS_DEFAULT})",
    )


def system_from_args(args: argparse.Namespace) -> str | None:
    """The system prompt a run sends: nare's default unless --system replaces
    it, then --append-system after it. None sends no system prompt at all.

    A blank part is dropped, not sent: `--system ''` is how a caller opts out
    of the default, and a blank append would only add a separator. A run
    with no tools gets no default: every rule in it is about tools, and a
    caller after one answer would get them back as prose in it.
    """
    if args.system is not None:
        base: str | None = args.system
    else:
        base = DEFAULT_SYSTEM if tools_from_args(args) else None
    # A person-facing run's AGENTS.md text goes between the two (#330).
    project = getattr(args, "instructions_text", None)
    parts = [
        part for part in (base, project, args.append_system) if part and part.strip()
    ]
    return "\n\n".join(parts) or None


def read_system_files(args: argparse.Namespace) -> None:
    """Read --system-file and --append-system-file into their argv forms,
    as --prompt-file is read: UTF-8, every byte kept, nothing trimmed.
    """
    for flag, path_name, text_name in (
        ("--system-file", "system_file", "system"),
        ("--append-system-file", "append_system_file", "append_system"),
    ):
        path = getattr(args, path_name, None)
        if path is None:
            continue
        try:
            setattr(args, text_name, Path(path).read_bytes().decode("utf-8"))
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"{flag} {path}: {exc}") from exc


def adopt_system(args: argparse.Namespace, session: Session) -> None:
    """Settle the system prompt this run sends, and record it on the session.

    A resume given no system option sends what the session recorded: falling
    back to the default would swap the model's instructions mid-session with
    no error, and change the prefix a caching backend matches on. A resume
    given one sends it, with the project instructions when the run reads
    them, and says so when it differs from the record. A session saved
    before the record existed has none and keeps the flags.

    The file holds the redacted copy, so the comparison is made redacted: the
    same prompt resent is never reported as a change.
    """
    given = args.system is not None or args.append_system is not None
    if session.system is not None and not given:
        # The record already holds the project instructions it was sent with:
        # adding them again would grow the prompt on every resume (#348).
        args.system, args.append_system = session.system, None
        args.instructions_text = None
    sent = system_from_args(args) or ""
    if session.system is not None and given and redact(sent) != session.system:
        session.events.append(
            Event(
                "progress",
                "system prompt changed: this run sends a different system "
                "prompt from the one the session recorded",
                {"system_prompt": {"changed": True}},
            )
        )
        # The prefix signed thinking was made against has changed: drop it, and
        # say so when there was any.
        dropped = drop_signed_thinking(session)
        if dropped:
            session.events.append(
                Event(
                    "progress",
                    f"signed thinking dropped from {dropped} blocks, since it is "
                    "bound to the system prompt it was made with",
                    {"signed_thinking": {"dropped": dropped, "changed": "system"}},
                )
            )
    session.system = sent


def capacity_for_run(
    args: argparse.Namespace, transport: Transport | None
) -> CapacityQueue | None:
    """The run's capacity queue, with the route's adaptive limiter attached when
    --capacity-adaptive asks for one. Built once per process, so the in-process
    limit outlives the runs that share it (the TUI keeps one across turns)."""
    queue: CapacityQueue | None = getattr(args, "capacity", None)
    policy: Aimd | None = getattr(args, "capacity_policy", None)
    if queue is None or policy is None or transport is None:
        return queue

    def limiter_for(model: str, target: Transport, aimd: Aimd) -> RouteLimiter:
        route = f"{args.provider}|{args.base_url or ''}|{model}"
        store = (
            SharedStore(route_dir(Path(args.capacity_shared_dir), route), aimd.ceiling)
            if args.capacity_shared_dir is not None
            else LocalStore()
        )
        return RouteLimiter(
            route, store=store, policy=aimd, declared=declared_concurrency(target)
        )

    other = getattr(args, "escalation_transport", None)
    return replace(
        queue,
        limiter=limiter_for(args.model, transport, policy),
        escalation_limiter=(
            limiter_for(args.escalate_model, other, policy)
            if other is not None
            else None
        ),
    )


def transport_from_args(args: argparse.Namespace) -> Transport:
    """Everything vendor-shaped is bound here and never reaches the loop.

    A key `nare auth login` stored goes to the transport as its api_key, and
    only when the provider's environment variable is unset."""
    from nare.credentials import key_for

    return make_transport(
        args.provider,
        model=args.model,
        base_url=args.base_url,
        api_key=key_for(args.provider),
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        effort=args.effort,
        thinking_budget=args.thinking_budget,
        system=system_from_args(args),
        streaming=args.stream,
        image_input=args.image_input,
        proxy_num_retries=args.proxy_num_retries,
        cache_breakpoints=args.cache_breakpoints,
        replay=args.replay,
        request_timeout=args.request_timeout,
        region=args.region,
    )


def schema_from_args(args: argparse.Namespace) -> dict[str, Any] | None:
    """Read and vet the schema before the run starts: a caller that asked for
    data should not spend a model call to learn the schema was unreadable.
    """
    text = getattr(args, "schema_text", None)
    if text is not None:
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"the inline schema is not JSON: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError("the inline schema is not a JSON object")
        check_supported(loaded)
        return loaded
    if args.schema is None:
        return None
    loaded = json.loads(Path(args.schema).read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"--schema {args.schema} is not a JSON object")
    check_supported(loaded)
    return loaded


def tools_from_args(args: argparse.Namespace) -> frozenset[str]:
    """The tools --tools names: all of them by default, none for 'none'."""
    if args.tools is None:
        return frozenset(TOOLS)
    named = [name.strip() for name in args.tools.split(",") if name.strip()]
    return frozenset() if named == ["none"] else frozenset(named)


def policy_from_args(args: argparse.Namespace) -> Policy:
    """Both failures here are startup failures: a caller that asked for a
    narrower session and did not get one must not be handed a wider one.
    """
    tools = tools_from_args(args)
    root = None
    if args.root is not None:
        root = Path(args.root)
        if not root.is_dir():
            raise ValueError(f"--root {args.root} is not a directory")
    extra_roots = tuple(Path(path) for path in args.add_root)
    for path in extra_roots:
        if not path.is_dir():
            raise ValueError(f"--add-root {path} is not a directory")
    command_names = {tool.name for tool in args.command_tools}
    approved = frozenset(getattr(args, "approved_tools", ()))
    # A server__tool name may be of a server this run did not load (an
    # untrusted .mcp.json, --strict-mcp-config): not offered, so approved to
    # no effect, as a tool --tools leaves out is.
    unknown = sorted(
        name
        for name in approved
        if name not in TOOLS and name not in command_names and "__" not in name
    )
    if unknown:
        raise ValueError(
            f"--allowed-tools: unknown tool {', '.join(unknown)}; nare has: "
            f"{', '.join(sorted(TOOLS))}, a caller tool, or server__tool for an "
            "MCP tool"
        )
    # Approval never adds a tool, and records none the run cannot call. With
    # MCP and caller tools offered whole (no --tools, or only
    # --disallowed-tools), only the built-ins are narrowed; an MCP tool is
    # still offered only when its server is loaded.
    offered_external = getattr(args, "mcp_allow_all", args.tools is None)
    approved = frozenset(
        name
        for name in approved
        if name in tools
        or (
            offered_external
            and (
                name in command_names
                or any(name.startswith(alias + "__") for alias in args.mcp_servers)
            )
        )
    )
    unresolved_names = frozenset(
        name
        for name in tools
        if name in command_names
        or any(name.startswith(alias + "__") for alias in args.mcp_servers)
    )
    return Policy(
        tools=tools,
        root=root,
        extra_roots=extra_roots,
        pending=unresolved_names,
        bash_credentials=args.bash_credentials,
        bash_max_timeout=args.bash_max_timeout,
        stale_check=not args.no_stale_check,
        bash_allow=frozenset(args.bash_allow),
        bash_deny=frozenset(args.bash_deny),
        approved_tools=approved,
        bash_sandbox=args.bash_sandbox,
        bash_network=args.bash_network,
    )


def validate_run_args(args: argparse.Namespace) -> Prices | None:
    """The startup checks nare run and nare tui share. Raises ValueError or
    OSError, which each caller turns into exit 2 before anything starts.
    """
    if args.resume == "":
        # nare tui picks a session before it gets here. nare run is headless,
        # so it names the candidates and stops.
        listed = resumable_in(os.getcwd())
        names = ", ".join(str(row.path) for row in listed[:10]) or "none"
        raise ValueError(
            "--resume needs a path with nare run. Sessions started in "
            f"{os.getcwd()}: {names}"
        )
    if args.thinking_budget is not None:
        if args.thinking_budget <= 0:
            raise ValueError("--thinking-budget must be a positive integer")
        if args.provider not in ("anthropic", "bedrock"):
            raise ValueError(
                "--thinking-budget requires the anthropic or bedrock provider"
            )
    if args.proxy_num_retries is not None:
        if args.proxy_num_retries < 0:
            raise ValueError("--proxy-num-retries must be a nonnegative integer")
        if args.provider != "openai":
            raise ValueError("--proxy-num-retries requires the openai provider")
    if args.provider == "fake" and args.replay is None:
        raise ValueError("--provider fake requires --replay FILE")
    if args.replay is not None and args.provider != "fake":
        raise ValueError("--replay requires --provider fake")
    # nare tui shares this check, so the same rules apply to its --fork.
    if getattr(args, "fork", False):
        # A fork writes a file of its own. It never names the resumed path, so
        # the original cannot be written: the check runs before the default below.
        if not args.resume:
            raise ValueError("--fork needs --resume PATH: it branches a saved session")
        if not args.session:
            raise ValueError(
                "--fork writes a new session: give its path with --session"
            )
        if os.path.realpath(args.session) == os.path.realpath(args.resume):
            raise ValueError(
                f"--session {args.session} is the resumed file: a fork writes a new one"
            )
        if os.path.exists(args.session):
            raise ValueError(
                f"--session {args.session} already exists: "
                "a fork never overwrites a file"
            )
    # A resume with nowhere to write back silently throws the run away and
    # replays the stale prefix next time. Resuming a file means updating it.
    if args.resume and not args.session:
        args.session = args.resume
    read_system_files(args)
    if args.budget_tokens is not None and args.budget_tokens <= 0:
        raise ValueError("--budget-tokens must be a positive integer")
    if args.context_window is not None and args.context_window <= 0:
        raise ValueError("--context-window must be a positive integer")
    if args.budget_usd is not None:
        finite_number(args.budget_usd, "--budget-usd")
    check_budget_wrapup(args.budget_wrapup, "--budget-wrapup")
    check_cache_read_weight(args.budget_cache_read_weight, "--budget-cache-read-weight")
    if args.request_timeout is not None and not (
        math.isfinite(args.request_timeout) and args.request_timeout > 0
    ):
        raise ValueError("--request-timeout must be a positive finite number")
    if args.request_retries < 0:
        raise ValueError("--request-retries must be a nonnegative integer")
    if not (
        math.isfinite(args.request_retry_seconds) and args.request_retry_seconds >= 0
    ):
        raise ValueError("--request-retry-seconds must be a nonnegative finite number")
    args.retry = RetryPolicy(
        retries=args.request_retries, seconds=args.request_retry_seconds
    )
    if args.capacity_queue:
        args.capacity = CapacityQueue(
            max_wait=CAPACITY_WAIT_DEFAULT
            if args.capacity_wait_seconds is None
            else float(args.capacity_wait_seconds),
            max_refusals=CAPACITY_REFUSALS_DEFAULT
            if args.capacity_refusals is None
            else args.capacity_refusals,
        )
    elif args.capacity_wait_seconds is not None or args.capacity_refusals is not None:
        raise ValueError(
            "--capacity-wait-seconds and --capacity-refusals need --capacity-queue"
        )
    else:
        args.capacity = None
    adaptive_only = (
        args.capacity_ceiling,
        args.capacity_floor,
        args.capacity_quiet_seconds,
        args.capacity_shared_dir,
    )
    if args.capacity_adaptive and not args.capacity_queue:
        raise ValueError("--capacity-adaptive needs --capacity-queue")
    if not args.capacity_adaptive:
        if any(value is not None for value in adaptive_only):
            raise ValueError(
                "--capacity-ceiling, --capacity-floor, --capacity-quiet-seconds "
                "and --capacity-shared-dir need --capacity-adaptive"
            )
        args.capacity_policy = None
    else:
        # Aimd checks the bounds, so a bad value is refused before any call.
        args.capacity_policy = Aimd(
            floor=FLOOR_DEFAULT if args.capacity_floor is None else args.capacity_floor,
            ceiling=CEILING_DEFAULT
            if args.capacity_ceiling is None
            else args.capacity_ceiling,
            quiet=QUIET_SECONDS_DEFAULT
            if args.capacity_quiet_seconds is None
            else float(args.capacity_quiet_seconds),
        )
        if args.capacity_shared_dir is not None and sys.platform == "win32":
            raise ValueError("--capacity-shared-dir needs POSIX file locks")
    from nare.mcp_config import to_nare

    # The person-facing forms' configured servers, then --mcp-config's, which
    # win on a shared name. nare run has no configured servers.
    args.mcp_servers = {
        **parse_servers(getattr(args, "mcp_defaults", None) or {}),
        **(
            parse_servers(
                to_nare(json.loads(Path(args.mcp_config).read_text(encoding="utf-8")))
            )
            if args.mcp_config
            else {}
        ),
    }
    args.command_tools = (
        command_tools(
            json.loads(Path(args.command_tools).read_text(encoding="utf-8")),
            # Resolved now, as the policy pins the root (nare.roots), so a
            # link given as --root and pointed elsewhere later moves nothing.
            root=None if args.root is None else Path(args.root).resolve(),
            credentials=args.bash_credentials,
        )
        if args.command_tools
        else []
    )
    return prices_from_env()


def cited_read_map_from_args(args: argparse.Namespace) -> Any:
    """The --cited-read-map file's JSON (#297), or None. Its shape and paths
    are checked by build_reads with the rest of the read requirement."""
    if args.cited_read_map is None:
        return None
    if not args.require_cited_reads:
        raise ValueError("--cited-read-map requires --require-cited-reads")
    try:
        loaded = json.loads(Path(args.cited_read_map).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"--cited-read-map {args.cited_read_map}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(
            f"--cited-read-map {args.cited_read_map} must hold a JSON object"
        )
    return loaded


# The built-in tools that can change a file under the roots. bash counts with
# --bash-sandbox too: the sandbox leaves the root and the added roots writable.
WRITING_TOOLS = frozenset({"write", "edit", "bash"})


def check_from_args(
    args: argparse.Namespace, schema: dict[str, Any] | None, policy: Policy
) -> Check | None:
    """The run's check from --check-command and --check-timeout (#296), or None.
    A malformed argv or timeout, a check without a schema, or a check file the
    model could rewrite (#344), is refused here, before any turn."""
    if args.check_command is None:
        if args.check_timeout is not None:
            raise ValueError("--check-timeout requires --check-command")
        if args.allow_check_in_root:
            raise ValueError("--allow-check-in-root requires --check-command")
        return None
    argv = parse_check_command(args.check_command)
    if schema is None:
        raise ValueError("--check-command requires --schema")
    refuse_writable_check(argv, policy, allowed=args.allow_check_in_root)
    timeout = COMMAND_TIMEOUT_DEFAULT
    if args.check_timeout is not None:
        timeout = finite_number(args.check_timeout, "--check-timeout")
    # The pinned root (nare.roots): a run whose root is replaced stops before
    # an answer is checked, so the check never runs in a replaced one.
    return command_check(argv, timeout=timeout, root=policy.real_root)


def refuse_writable_check(argv: list[str], policy: Policy, *, allowed: bool) -> None:
    """Refuse a check whose file the model can rewrite: one inside the root or
    an added root, in a run that allows a writing tool (#344). The check runs in
    the root, so a relative word is resolved there."""
    writers = sorted(policy.tools & WRITING_TOOLS)
    if allowed or policy.real_root is None or not writers:
        return
    found = check_file_in_roots(
        argv,
        cwd=policy.real_root,
        roots=[policy.real_root, *policy.real_extra_roots],
        path=os.environ.get("PATH"),
    )
    if found is None:
        return
    word, inside = found
    where = word if Path(word) == inside else f"{word} ({inside})"
    unconfined = ""
    if "bash" in writers and not policy.bash_sandbox:
        unconfined = (
            " bash without --bash-sandbox can write outside the roots too, so "
            "also add --bash-sandbox or leave bash out of --tools."
        )
    raise ValueError(
        f"--check-command names {where}, inside --root or an --add-root, and "
        f"the run allows {', '.join(writers)}, so the model could rewrite the "
        "check. Move it outside --root and every --add-root, or pass "
        f"--allow-check-in-root to run it anyway.{unconfined}"
    )


def fork_with_note(session: Session, source: str | Path | None) -> Session:
    """A fork of `session` that says so in its events. The original is only read:
    the caller decides where the fork is written."""
    child = fork(session, source=source)
    record = child.forked_from or {}
    child.events.append(
        Event(
            "progress",
            f"forked from session {record.get('session_id')} at turn "
            f"{record.get('turn')}; the original file is not written",
            {"fork": record},
        )
    )
    return child


def _load_or_new(args: argparse.Namespace) -> Session:
    if not args.resume:
        return new_session(args.prompt, getattr(args, "session_id", None))
    session = loads(Path(args.resume).read_text(encoding="utf-8"))
    if args.fork:
        # Forked before reopen, so the copy is the transcript as saved; the
        # reopen, the redaction and the changed-prefix rules then run on it as
        # on a resume. The original is only read.
        session = fork_with_note(session, args.resume)
    # Resuming is how a caller relays feedback: reopen and keep going.
    reopen(session, args.prompt)
    return session


def _emit(event: Event, jsonl: bool) -> None:
    if jsonl:
        print(json.dumps(event.wire()), flush=True)
    else:
        print(f"[{event.type}] {event.text}", flush=True)


def result_record(
    session: Session,
    *,
    max_tool_calls: int | None = None,
    tool_calls_from: int | None = None,
    max_corrections: int | None = None,
    max_cutoffs: int | None = None,
    cutoffs_from: int | None = None,
    reads_required: bool = False,
    timing: RequestTimingTotals | None = None,
    budget_wrapup: float | None = None,
) -> dict[str, Any]:
    """The `result` line a run ends with, as data. `nare run --jsonl` prints it
    after the events; `nare -p --output-format json` prints it alone."""
    return {
        "type": "result",
        **({"routing": session.routing} if session.routing else {}),
        **(
            {"context_discovery": session.context_discovery}
            if session.context_discovery
            else {}
        ),
        **(
            {"test_changes": redact_value(session.test_changes)}
            if session.test_changes is not None
            else {}
        ),
        **(
            {"verification": redact_value(session.verification)}
            if session.verification
            else {}
        ),
        "session_id": session.id,
        "status": session.status,
        "questions": session.questions,
        "usage": session.usage.wire(),
        "budget": budget_record(
            session,
            max_tool_calls=max_tool_calls,
            tool_calls_from=tool_calls_from,
            max_corrections=max_corrections,
            max_cutoffs=max_cutoffs,
            cutoffs_from=cutoffs_from,
            budget_wrapup=budget_wrapup,
        ),
        # Every correction the run made, free or charged, with the
        # distinct errors it answered. Present only when there was one.
        **(
            {"corrections": session.schema_correction_log}
            if session.schema_correction_log
            else {}
        ),
        # Each distinct file read, with its digest, when reads were
        # required. Present only then.
        **({"reads": read_record(session)} if reads_required else {}),
        "stop_reason": session.stop_reason,
        "turns": session.turns,
        "retries": session.retries,
        "capacity_refusals": session.capacity_refusals,
        "capacity_wait_seconds": round(session.capacity_wait, 3),
        "capacity_limit": session.capacity_limit,
        "capacity_slot_wait_seconds": round(session.capacity_slot_wait, 3),
        "cutoffs": session.cutoffs,
        # This invocation's model requests, summed from the timing
        # on their cost events. Per invocation, and never saved.
        "request_timing": (timing or RequestTimingTotals()).wire(),
        "contract": CONTRACT_VERSION,
        "nare": __version__,
        "output": session.output,
        "text": final_text(session),
        "error": session.error,
        # How the provider request the run ended on failed: null
        # unless the run ended on one.
        "failure": session.failure,
    }


def _emit_result(session: Session, jsonl: bool, **totals: Any) -> None:
    if jsonl:
        print(json.dumps(result_record(session, **totals)), flush=True)
    else:
        print(
            f"{session.status} after {session.turns} turns "
            f"({session.usage.input} in / {session.usage.output} out)",
            flush=True,
        )


async def _pending_events(session: Session) -> AsyncIterator[Event]:
    """A budget refusal has events but needs no provider construction."""
    while session.events:
        yield session.events.pop(0)


class _Stop:
    """Turns --timeout, SIGTERM and SIGINT into a cancel of the run, and
    remembers which one it was.

    A cancel, because the loop already answers every tool call a cancel
    interrupts and bash already kills the command it is running when
    cancelled, so what is saved afterwards is a transcript a resume accepts.
    SIGTERM's default handler exits without unwinding, which is why a killed
    run used to write no result line.

    The first stop removes the handlers, so a second signal acts as it would
    without nare's: a stop that hangs can still be forced.
    """

    def __init__(self, timeout: float | None) -> None:
        self.timeout = timeout
        self.reason: str | None = None
        self.signal: str | None = None
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        self._signals: list[signal.Signals] = []
        self._timer: asyncio.TimerHandle | None = None

    def install(self) -> None:
        for signum in (signal.Signals[name] for name in STOP_SIGNALS):
            try:
                self._loop.add_signal_handler(signum, self._stop, "interrupted", signum)
            except (NotImplementedError, RuntimeError, ValueError):
                # Not the main thread, or no signal support: the deadline
                # still works, and the signal keeps its default.
                continue
            self._signals.append(signum)
        if self.timeout is not None:
            self._timer = self._loop.call_later(
                self.timeout, self._stop, "timeout", None
            )

    def release(self) -> None:
        for signum in self._signals:
            self._loop.remove_signal_handler(signum)
        self._signals = []
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _stop(self, reason: str, signum: signal.Signals | None) -> None:
        if self.reason is not None:
            return
        self.reason = reason
        self.signal = signum.name if signum is not None else None
        self.release()
        if self._task is not None:
            self._task.cancel()


def _stopped(
    session: Session, stop: _Stop, groups_from: int, emit: Callable[[Event], None]
) -> None:
    """Record a run that a deadline or a signal ended."""
    # A command that left something running is this run's to stop. The one
    # running when the stop landed was killed by its own cancel.
    killed = [
        group["pgid"]
        for group in session.process_groups[groups_from:]
        if stop_group(group.get("pgid"))
    ]
    session.status = "error"
    if stop.reason == "timeout":
        assert stop.timeout is not None
        session.stop_reason = "timeout"
        session.error = f"run stopped: --timeout {stop.timeout:g} s reached"
        detail: dict[str, Any] = {"reason": "timeout", "timeout": stop.timeout}
    else:
        session.stop_reason = "interrupted"
        session.error = f"run stopped by {stop.signal}"
        detail = {"reason": "interrupted", "signal": stop.signal}
    detail["process_groups"] = killed
    emit(Event("error", session.error, {"stop": detail}))


async def _execute(
    session: Session,
    transport: Transport | None,
    args: argparse.Namespace,
    policy: Policy,
    schema: dict[str, Any] | None,
    prices: Prices | None,
    check: Check | None = None,
    cited_read_map: Any = None,
) -> int:
    saved_turns = -1
    groups_from = len(session.process_groups)
    tool_calls_from = session.tool_calls
    corrections_limit = (
        SCHEMA_CORRECTIONS_DEFAULT
        if args.max_corrections is None
        else args.max_corrections
    )
    reads_required = bool(
        args.require_reads or args.require_read or args.require_cited_reads
    )
    # All completion checks spend the same correction budget.
    corrections_budget = (
        corrections_limit
        if schema is not None
        or reads_required
        or args.require_answer
        or args.require_commands
        or args.require_decision
        or args.verifier is not None
        or args.require_unchanged
        else None
    )
    cutoffs_from = session.cutoffs
    timing = RequestTimingTotals()
    # How events and the result reach the terminal: nare run's own printing
    # unless a person-facing mode (nare -p, a line session) set its own.
    emit: Callable[[Event], None] = getattr(args, "emit", None) or (
        lambda event: _emit(event, args.jsonl)
    )
    emit_result: Callable[..., None] = getattr(args, "emit_result", None) or (
        lambda session, **totals: _emit_result(session, args.jsonl, **totals)
    )
    stop = _Stop(getattr(args, "timeout", None))
    stop.install()
    try:
        stream = (
            run(
                session,
                transport=transport,
                approve=getattr(args, "approve", None) or approve_all,
                policy=policy,
                schema=schema,
                max_turns=args.max_turns,
                budget_tokens=args.budget_tokens,
                context_window=args.context_window,
                budget_usd=args.budget_usd,
                budget_wrapup=args.budget_wrapup,
                cache_read_weight=args.budget_cache_read_weight,
                prices=prices,
                mcp_servers=args.mcp_servers,
                mcp_allow_all=getattr(args, "mcp_allow_all", args.tools is None),
                mcp_defer=args.mcp_defer,
                tools=args.command_tools,
                structured_output=args.structured_output,
                retry=args.retry,
                capacity=capacity_for_run(args, transport),
                max_tool_calls=args.max_tool_calls,
                max_corrections=corrections_limit,
                max_cutoffs=args.max_cutoffs,
                compaction=args.compaction,
                compaction_trigger=args.compaction_trigger,
                compaction_target=args.compaction_target,
                require_reads=args.require_reads or 0,
                require_commands=args.require_commands,
                require_decision=args.require_decision,
                separate_corrections=args.separate_corrections,
                adaptive_effort=args.adaptive_effort,
                escalation=args.escalation_transport,
                max_tool_repeats=args.max_tool_repeats,
                report_test_changes=args.report_test_changes,
                test_patterns=args.test_pattern,
                protect_tests=args.protect_tests,
                save_tool_output=args.save_tool_output,
                require_answer=args.require_answer,
                verify=args.verifier,
                require_unchanged=args.require_unchanged,
                require_read=args.require_read or (),
                require_cited_reads=args.require_cited_reads or (),
                cited_read_map=cited_read_map,
                check=check,
                # Headless only: a person reading a TUI reply, or a line
                # session's, can answer it.
                question_nudge=getattr(args, "question_nudge", True),
            )
            if transport is not None
            else _pending_events(session)
        )
        async for event in stream:
            emit(event)
            timing.add(event)
            # Saved per turn, not once at the end. SIGTERM and SIGINT save on
            # the way out, but SIGKILL cannot be caught, and a run persisted
            # only at the end is not resumable after one. A streamed turn yields
            # events after step() commits its calls and before they have
            # results; a file saved then is one vendors reject on resume, so
            # the save waits for the results.
            if (
                args.session
                and session.turns != saved_turns
                and not unanswered(session.messages)
            ):
                # Advanced before the attempt, not after: a turn yields several
                # events, and a failure that left this behind would retry --
                # and log -- once per event rather than once per turn.
                saved_turns = session.turns
                try:
                    save(session, args.session)
                except OSError as exc:
                    # Transient here: only the final write decides the run.
                    log.warning("could not write --session %s: %s", args.session, exc)
    except asyncio.CancelledError:
        if stop.reason is None:
            raise
        task = asyncio.current_task()
        assert task is not None
        task.uncancel()
        _stopped(session, stop, groups_from, emit)
    finally:
        stop.release()
        if args.session:
            try:
                save(session, args.session)
            except OSError as exc:
                # Not just a non-zero exit: a caller may decide from the
                # four-value status alone, so a `done` result line beside exit
                # 1 still reads as finished work. Unpersisted work is not done.
                log.error("could not write --session %s: %s", args.session, exc)
                session.status = "error"
                session.stop_reason = "session_write"
                session.error = f"could not write --session {args.session}: {exc}"
                # The record goes with a null stop_reason, never another.
                session.failure = None
                emit(Event("error", session.error))
    emit_result(
        session,
        max_tool_calls=args.max_tool_calls,
        tool_calls_from=tool_calls_from,
        max_corrections=corrections_budget,
        max_cutoffs=args.max_cutoffs,
        cutoffs_from=cutoffs_from,
        reads_required=reads_required,
        timing=timing,
        budget_wrapup=args.budget_wrapup,
    )
    return EXIT_CODES.get(session.status, EXIT_CODES["error"])


def _redact_stdin() -> int:
    """`nare redact`: the event redaction over a caller's own text.

    Raw bytes in and out, with exactly one decode and one encode: text mode
    would translate newlines and the locale could mangle what was not asked
    for, and the point of this command is that what comes out is byte for byte
    what an event's text field would carry. The whole result is decided before
    anything is written, so an unreadable stream costs the caller nothing.
    """
    data = sys.stdin.buffer.read()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(f"nare redact: stdin is not readable UTF-8 text: {exc}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(redact(text).encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


def _mcp_login(args: argparse.Namespace) -> int:
    """`nare mcp login`: the one interactive step. Nothing here reaches stdout,
    which a caller may be reading as a result stream."""
    from nare.mcp_config import configured, to_nare

    try:
        servers = (
            parse_servers(
                to_nare(json.loads(Path(args.mcp_config).read_text(encoding="utf-8")))
            )
            if args.mcp_config
            else configured()
        )
    except (OSError, ValueError) as exc:
        print(f"nare: --mcp-config: {exc}", file=sys.stderr)
        return 2
    server = servers.get(args.alias)
    if server is None or server.auth is None:
        where = "--mcp-config" if args.mcp_config else "the configured servers"
        print(
            f"nare: {args.alias!r} is not a remote MCP server with auth in {where}",
            file=sys.stderr,
        )
        return 2
    if not (0 < args.timeout < math.inf):
        print("nare: --timeout must be a positive finite number", file=sys.stderr)
        return 2

    async def present(url: str) -> None:
        print(
            "Open this URL in a browser that can reach this machine on 127.0.0.1 "
            "(over SSH, forward the callback port first):\n"
            f"{url}\nWaiting for the browser to finish.",
            file=sys.stderr,
        )

    try:
        names = asyncio.run(
            mcp_auth.login(args.alias, server, timeout=args.timeout, present=present)
        )
    except (mcp_auth.McpAuthError, OSError) as exc:
        print(f"nare: {exc}", file=sys.stderr)
        return 1
    print(
        f"nare: authorized {args.alias}; tools: {', '.join(names) or 'none'}",
        file=sys.stderr,
    )
    return 0


def _mcp_logout(args: argparse.Namespace) -> int:
    """`nare mcp logout`: delete the stored tokens, revoking them where the
    server allows. Status goes to stderr, like login."""
    server = None
    if args.mcp_config is not None:
        try:
            servers = parse_servers(
                json.loads(Path(args.mcp_config).read_text(encoding="utf-8"))
            )
        except (OSError, ValueError) as exc:
            print(f"nare: --mcp-config: {exc}", file=sys.stderr)
            return 2
        server = servers.get(args.alias)
        if server is None or server.auth is None:
            print(
                f"nare: {args.alias!r} is not a remote MCP server with auth in "
                "--mcp-config",
                file=sys.stderr,
            )
            return 2
    try:
        message = asyncio.run(mcp_auth.logout(args.alias, server))
    except (mcp_auth.McpAuthError, OSError) as exc:
        print(f"nare: {exc}", file=sys.stderr)
        return 1
    print(f"nare: {message}", file=sys.stderr)
    return 0


# A release tag, as the release workflow mints it. Anything else is a source
# build, which has no installer of its own.
_RELEASE_TAG = re.compile(r"^[0-9]{4}\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def _tui_extra_hint(version: str) -> str:
    """How to get the tui extra without changing the installed version.

    nare is not on PyPI, so a package name resolves to nothing. A release
    points at its own install.sh, never latest, which would move a pinned
    install to another release.
    """
    if _RELEASE_TAG.match(version):
        return (
            "nare tui needs the tui extra. Reinstall this release with it: curl "
            f"-fsSL https://github.com/ViviDynamics/nare/releases/download/{version}/"
            "install.sh | sh"
        )
    return "nare tui needs the tui extra. In a source checkout: uv sync --extra tui"


def stdin_is_terminal() -> bool:
    """Whether a person is at stdin to answer an approval. A caller that spawns
    nare gives it a pipe or nothing, never a terminal."""
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def main(argv: list[str] | None = None, *, transport: Transport | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    argv = sys.argv[1:] if argv is None else list(argv)
    from nare import person

    if argv[:2] == ["mcp", "add"]:
        # Its own parser: the command after -- is the server's, flags and all.
        from nare.mcp_config import add_main

        return add_main(argv[2:])
    mode = person.route(argv)
    if mode is not None:
        # nare, nare "<task>", nare -p, nare exec: the person-facing forms.
        return person.main(mode, argv, transport=transport)
    try:
        args = parse_args(argv)
    except ValueError as exc:
        print(f"nare: {exc}", file=sys.stderr)
        return NEVER_STARTED

    if args.command == "doctor":
        from nare import doctor

        return asyncio.run(doctor.diagnose(args, transport))
    if args.command == "contract":
        print(json.dumps(describe()), flush=True)
        return 0

    if args.command == "redact":
        return _redact_stdin()

    if args.command == "mcp":
        from nare import mcp_config

        if args.mcp_command == "list":
            return mcp_config.list_main(args.json)
        if args.mcp_command == "get":
            return mcp_config.get_main(args.name)
        if args.mcp_command == "remove":
            return mcp_config.remove_main(args.name, args.scope)
        if args.mcp_command == "trust":
            return mcp_config.trust_main(args.revoke)
        if args.mcp_command == "logout":
            return _mcp_logout(args)
        return _mcp_login(args)

    if args.command == "acp":
        if args.login:
            return person.auth_main(["auth", "login", "--provider", args.provider])
        if importlib.util.find_spec("acp") is None:
            print(
                "nare acp needs the acp extra. Install nare[acp] or run "
                "uv run --extra acp nare acp from source.",
                file=sys.stderr,
            )
            return NEVER_STARTED
        from nare.acp_agent import serve

        return serve(args)

    if args.command == "tui":
        if importlib.util.find_spec("textual") is None:
            print(_tui_extra_hint(__version__), file=sys.stderr)
            return NEVER_STARTED
        from nare.tui.app import main as tui_main

        return tui_main(args, transport=transport)

    return run_command(args, transport)


# Builds the approver for a run once its policy is known.
Approvers = Callable[[Policy], Approve]


def run_command(
    args: argparse.Namespace,
    transport: Transport | None,
    *,
    approver: Approvers | None = None,
    on_session: Callable[[Session], None] | None = None,
) -> int:
    """`nare run`, and nare -p and nare exec over the same path. `approver` is
    the person-facing modes' own; without one, --yes approves every call, and
    a person at the terminal is asked."""
    # Everything below exits 2 and emits nothing on stdout: the result line
    # implies a session existed, so a run that never started does not emit one.
    if args.contract is not None and args.contract != CONTRACT_VERSION:
        print(
            f"nare speaks contract {CONTRACT_VERSION}, and the caller asked for "
            f"{args.contract}. Refusing rather than emitting a stream it would "
            "mis-read.",
            file=sys.stderr,
        )
        return NEVER_STARTED
    if not args.yes and approver is None:
        if not stdin_is_terminal():
            print("nare run refuses to start unattended without --yes", file=sys.stderr)
            return NEVER_STARTED
        # Not unattended: the person at the terminal answers each change.
        from nare.terminal import terminal_approver

        approver = terminal_approver
    if args.prompt is not None and args.prompt_file is not None:
        source = "stdin (-)" if args.prompt == "-" else "positional prompt"
        print(f"nare: {source} conflicts with --prompt-file", file=sys.stderr)
        return NEVER_STARTED
    if args.prompt is None and args.prompt_file is None and args.resume is None:
        print("nare run needs a prompt, or --resume PATH", file=sys.stderr)
        return NEVER_STARTED

    try:
        args.instructions_event = load_instructions(args)
        session, transport, policy, schema, prices, check, cited_read_map = prepare_run(
            args, transport
        )
    except (ValueError, OSError, UnsupportedSchema) as exc:
        print(f"nare: {exc}", file=sys.stderr)
        return NEVER_STARTED
    add_instructions_event(args, session)
    if on_session is not None:
        on_session(session)
    if approver is not None and getattr(args, "accept_edits", False):
        from nare.terminal import accepting_edits

        approver = accepting_edits(approver)
    if approver is not None:
        args.approve = approver(policy)

    try:
        return asyncio.run(
            _execute(
                session,
                transport,
                args,
                policy,
                schema,
                prices,
                check,
                cited_read_map,
            )
        )
    except KeyboardInterrupt:
        print("nare: interrupted", file=sys.stderr)
        return 130


def load_instructions(args: argparse.Namespace) -> Event | None:
    """Read the project's AGENTS.md files when the run asks for them, for
    system_from_args, and the event that names them. None when not asked, or
    when there are none."""
    if not getattr(args, "load_instructions", False):
        return None
    from nare.instructions import load

    loaded = load(os.getcwd())
    args.instructions_text = None if loaded is None else loaded.text
    return None if loaded is None else loaded.event()


def add_instructions_event(args: argparse.Namespace, session: Session) -> None:
    """Queue the event load_instructions made (args.instructions_event), with
    the run's other pending events. Not when the resume sent the record
    instead (adopt_system), which adds no instructions."""
    event = getattr(args, "instructions_event", None)
    if event is not None and getattr(args, "instructions_text", None) is not None:
        session.events.append(event)


def prepare_run(
    args: argparse.Namespace, transport: Transport | None
) -> tuple[
    Session,
    Transport | None,
    Policy,
    dict[str, Any] | None,
    Prices | None,
    Check | None,
    Any,
]:
    """Every startup check of a run, and what it starts with. Raises ValueError,
    OSError or UnsupportedSchema, which the caller turns into exit 2."""
    if args.timeout is not None:
        finite_number(args.timeout, "--timeout")
    if args.max_tool_calls is not None and args.max_tool_calls <= 0:
        raise ValueError("--max-tool-calls must be a positive integer")
    if any(not pattern for pattern in args.test_pattern):
        raise ValueError("--test-pattern requires a nonempty glob")
    args.escalation_transport = None
    if args.adaptive_effort and (
        args.effort is not None or args.thinking_budget is not None
    ):
        raise ValueError(
            "--adaptive-effort conflicts with --effort and --thinking-budget"
        )
    if args.adaptive_effort and args.provider == "fake":
        raise ValueError("--adaptive-effort requires a provider with reasoning effort")
    if args.escalate_model is not None:
        if (
            args.verify_command is None
            and not args.require_unchanged
            and args.check_command is None
        ):
            raise ValueError("--escalate-model requires work or domain verification")
        if args.max_corrections is None or args.max_corrections < 2:
            raise ValueError(
                "--escalate-model requires --max-corrections of at least 2"
            )
        args.escalate_model = args.escalate_model.strip()
        if not args.escalate_model or args.escalate_model == args.model:
            raise ValueError("--escalate-model must name a different model")
        if transport is not None or args.provider == "fake":
            raise ValueError("--escalate-model requires a configured model provider")
    if args.max_tool_repeats is not None and args.max_tool_repeats < 2:
        raise ValueError("--max-tool-repeats must be at least 2")
    if args.max_corrections is not None and args.max_corrections <= 0:
        raise ValueError("--max-corrections must be a positive integer")
    if args.max_cutoffs < 0:
        raise ValueError("--max-cutoffs must be a nonnegative integer")
    if args.compaction not in COMPACTION_MODES:
        raise ValueError(
            f"--compaction must be one of {', '.join(COMPACTION_MODES)}, "
            f"not {args.compaction!r} (from NARE_COMPACTION)"
        )
    check_compaction_point(
        args.compaction_trigger,
        args.compaction_target,
        names=("--compaction-trigger", "--compaction-target"),
    )
    prices = validate_run_args(args)
    if args.prompt_file is not None:
        try:
            args.prompt = Path(args.prompt_file).read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"--prompt-file {args.prompt_file}: {exc}") from exc
    elif args.prompt == "-" and not getattr(args, "prompt_from_stdin", False):
        try:
            args.prompt = sys.stdin.buffer.read().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"stdin (-): {exc}") from exc
    policy = policy_from_args(args)
    schema = schema_from_args(args)
    if args.structured_output is not None and schema is None:
        raise ValueError("--structured-output requires --schema")
    reads_required = bool(
        args.require_reads or args.require_read or args.require_cited_reads
    )
    if (
        args.max_corrections is not None
        and schema is None
        and not reads_required
        and not args.require_answer
        and not args.require_commands
        and not args.require_decision
        and args.verify_command is None
        and not args.require_unchanged
    ):
        raise ValueError(
            "--max-corrections requires --schema or a read requirement "
            "or --require-answer or --require-commands or --require-decision "
            "or work verification"
        )
    args.verifier = None
    if args.verify_command is not None:
        args.verifier = command_verifier(
            parse_check_command(args.verify_command, flag="--verify-command"),
            timeout=(
                COMMAND_TIMEOUT_DEFAULT
                if args.verify_timeout is None
                else finite_number(args.verify_timeout, "--verify-timeout")
            ),
            root=policy.real_root or Path.cwd(),
            extra_roots=policy.real_extra_roots,
        )
    elif args.verify_timeout is not None:
        raise ValueError("--verify-timeout requires --verify-command")
    if args.require_unchanged:
        validate_files(policy.real_root or Path.cwd(), args.require_unchanged)
    if args.require_reads is not None and args.require_reads <= 0:
        raise ValueError("--require-reads must be a positive integer")
    if args.require_cited_reads and schema is None:
        raise ValueError("--require-cited-reads requires --schema")
    cited_read_map = cited_read_map_from_args(args)
    check = check_from_args(args, schema, policy)
    if reads_required:
        # Refused here, before any turn, as a bad path, pointer or missing
        # tool is.
        build_reads(
            args.require_reads or 0,
            args.require_read or [],
            root=Path(args.root).resolve() if args.root else None,
            cited=args.require_cited_reads or [],
            cited_map=cited_read_map,
            extra_roots=[Path(path) for path in args.add_root],
        )
        if "read" not in tools_from_args(args):
            raise ValueError(
                "--require-reads, --require-read and --require-cited-reads "
                "need the read tool"
            )
    session = _load_or_new(args)
    if args.verifier is not None or args.require_unchanged:
        # A spent budget can skip run() entirely on resume.
        session.output = None
        session.verification = {"status": "unchecked"}
    session.request = getattr(args, "task_prompt", session.request)
    if args.require_decision:
        session.output = None
    if args.require_commands:
        CommandCheck.build(session.request, bash="bash" in policy.tools)
        session.output = None
    adopt_system(args, session)
    configure_budgets(
        session, args.budget_tokens, args.budget_usd, args.budget_cache_read_weight
    )
    if check_budget(session):
        # Already-spent sessions report their artifacts even when provider
        # construction would fail (for example, credentials were removed).
        transport = None
    elif transport is None:
        transport = transport_from_args(args)
        if args.escalate_model is not None:
            other = argparse.Namespace(**vars(args))
            other.model = args.escalate_model
            args.escalation_transport = transport_from_args(other)
            check_structured_output(
                args.escalation_transport, schema, args.structured_output
            )
    if transport is not None:
        check_structured_output(transport, schema, args.structured_output)
    return session, transport, policy, schema, prices, check, cited_read_map
