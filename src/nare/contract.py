"""The machine contract: what a caller may rely on, and how it finds out.

A caller turns nare's event stream, session file and exit code into decisions.
Before this module, a change to any of those shapes reached the caller as a
wrong decision rather than as a loud failure. The version here is the thing a
caller checks once, and `nare run --contract N` is how it refuses to guess.

The policy is stated in docs/contract.md and enforced by a test: one contract
version at a time, additive changes keep the number, anything a caller could
mis-read bumps it.
"""

from __future__ import annotations

import argparse
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any, Literal, get_args

from nare.events import REDACTION_RULES, REDACTION_VERSION, EventType

if TYPE_CHECKING:
    from nare.session import Status

CONTRACT_VERSION = 4

# The Vanik AI providers: production and its staging deployment.
VANIK = ["vanik", "vanik-staging"]

# The contract versions whose session files this nare reads. Version 4 changed
# what --allowed-tools means (#350), not a session field, so a version 3 file
# has this version's shape and still resumes; it is written back as version 4.
# A version whose session shapes differ is never listed here.
SESSION_CONTRACTS = frozenset({3, CONTRACT_VERSION})


def reads_session_contract(contract: object) -> bool:
    """Whether a session file's `contract` value is one this nare reads. A
    malformed value (a list, an object) is a mismatch, not a crash."""
    return type(contract) is int and contract in SESSION_CONTRACTS


# The release that produced a run. Read from the installed distribution when
# there is one, so a wheel's metadata and what nare reports can never disagree;
# the fallback is for a source checkout, which has no distribution to read.
try:  # pragma: no cover - exercised by whichever branch the environment takes
    NARE_VERSION = version("nare")
except PackageNotFoundError:  # pragma: no cover
    NARE_VERSION = "0.0.0+source"

# One code per terminal status, and these three are the whole set. done and
# blocked both exit 0 because both are runs that did what was asked: blocked
# carries questions, which is an outcome, not a failure.
EXIT_CODES: dict[Status, int] = {"done": 0, "blocked": 0, "error": 1}

# A run that never started: no session existed, so no result line is emitted
# and nothing reached stdout. A caller that sees this knows its invocation was
# wrong rather than its task.
NEVER_STARTED = 2

# The signals `nare run` stops on cleanly: it saves the session and writes a
# result with stop_reason interrupted, as --timeout does with timeout.
STOP_SIGNALS = ("SIGINT", "SIGTERM")

# What ended a run, as a caller branches on it. A stop reason alone can mean
# a provider's word (end_turn) or nare's (budget); the kind says what a caller
# does about it:
#   finished  the model ended the run; status says how
#   limit     a limit ended it, so the task is unjudged; a larger limit or a
#             resume may finish it
#   answer    the model ended without an acceptable answer
#   stopped   the caller stopped the run, which says nothing about the task
#   failure   something broke, so nothing was checked
# Null is the one value no completed response produced: the provider call, or
# nare itself, raised.
StopReasonKind = Literal["finished", "limit", "answer", "stopped", "failure"]
STOP_REASONS: tuple[tuple[str | None, StopReasonKind, tuple[Status, ...]], ...] = (
    # The provider's word for a turn it completed. The loop decides done or
    # blocked from whether the turn called tools, not from this value.
    ("end_turn", "finished", ("done", "blocked")),
    ("stop_sequence", "finished", ("done", "blocked")),
    ("tool_use", "finished", ("done", "blocked")),
    # The model answered on the final turn a budget allows (--budget-wrapup),
    # so the answer is accepted but the run stopped early: a larger budget may
    # find more.
    ("budget_wrapup", "limit", ("done",)),
    ("max_tokens", "limit", ("error",)),
    ("repetition", "limit", ("error",)),
    ("max_turns", "limit", ("error",)),
    ("context", "limit", ("error",)),
    ("budget", "limit", ("error",)),
    ("timeout", "limit", ("error",)),
    ("tool_calls", "limit", ("error",)),
    ("tool_repetition", "limit", ("error",)),
    ("test_changes", "answer", ("error",)),
    ("refusal", "answer", ("error",)),
    ("schema_violation", "answer", ("error",)),
    ("reads_required", "answer", ("error",)),
    ("decision_required", "answer", ("error",)),
    ("commands_required", "answer", ("error",)),
    ("verification_failed", "answer", ("error",)),
    ("no_answer", "answer", ("error",)),
    ("interrupted", "stopped", ("error",)),
    (None, "failure", ("error",)),
    ("mcp", "failure", ("error",)),
    ("session_write", "failure", ("error",)),
    ("root_replaced", "failure", ("error",)),
)


def flags_of(parser: argparse.ArgumentParser) -> dict[str, dict[str, Any]]:
    """Every option a parser accepts, by its long name, in parser order.

    Read from the parser itself, so a new flag is listed the moment it exists.
    The parser's defaults are left out on purpose: several come from the
    environment, and the contract says what this build accepts, not how this
    machine is set. Some built-in defaults are advertised in their feature's
    own entry instead (compaction, request_retries, capacity_queue and others).
    """
    flags: dict[str, dict[str, Any]] = {}
    for action in parser._actions:
        if not action.option_strings or isinstance(action, argparse._HelpAction):
            continue
        flags[max(action.option_strings, key=len)] = {
            "takes_value": action.nargs != 0,
            "choices": None if action.choices is None else list(action.choices),
        }
    return flags


def flag_aliases_of(parser: argparse.ArgumentParser) -> dict[str, str]:
    """Every other spelling a parser accepts, onto the `flags` name it stands
    for: Claude Code's and Codex's names (--yolo for --yes), short forms (-m
    for --model) and camelCase forms (--allowedTools)."""
    aliases: dict[str, str] = {}
    for action in parser._actions:
        if not action.option_strings or isinstance(action, argparse._HelpAction):
            continue
        key = max(action.option_strings, key=len)
        stands_for = getattr(action, "nare_stands_for", None)
        for option in action.option_strings:
            if stands_for is not None:
                aliases[option] = stands_for
            elif option != key:
                aliases[option] = key
    return aliases


def _run_parser() -> argparse.ArgumentParser:
    from nare.cli import build_parser

    commands = next(
        a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction)
    )
    run: argparse.ArgumentParser = commands.choices["run"]
    return run


def _bash_sandbox_contract() -> dict[str, Any]:
    from nare import sandbox

    found = sandbox.availability()
    return {
        "flag": "--bash-sandbox",
        "network_flag": "--bash-network",
        "profile": sandbox.PROFILE,
        "platforms": sandbox.SUPPORTED,
        "available": found.available,
        "mechanism": found.mechanism,
        "reason": found.reason,
        "needs": "--root",
        "writable": [
            "the root",
            "each --add-root",
            "a private temporary directory per call",
        ],
        "network": "off unless --bash-network",
        "fallback": "none: a call that cannot be confined is refused, never run",
    }


def describe() -> dict[str, Any]:
    """The contract as data, for a caller to read before it spawns a run.

    The Status import is local: session.py takes CONTRACT_VERSION from here, so
    a module-level import back into session would be a cycle. One definition of
    the version is worth a function-level import.
    """
    from nare import mcp_defer
    from nare.caller_tools import COMMAND_TIMEOUT_DEFAULT
    from nare.capacity import CEILING_DEFAULT, FLOOR_DEFAULT, QUIET_SECONDS_DEFAULT
    from nare.compact import COMPACTION_DEFAULT, COMPACTION_MODES, TARGET, TRIGGER
    from nare.images import MAX_IMAGE_BYTES, MAX_IMAGE_EDGE, MAX_IMAGE_PIXELS
    from nare.loop import (
        BUDGET_WRAPUP_DEFAULT,
        CAPACITY_REFUSALS_DEFAULT,
        CAPACITY_WAIT_DEFAULT,
        CUTOFF_REASONS,
        CUTOFFS_DEFAULT,
        RETRIES_DEFAULT,
        RETRY_SECONDS_DEFAULT,
    )
    from nare.session import Status
    from nare.tools import (
        BASH_MAX_TIMEOUT_DEFAULT,
        BASH_TIMEOUT_DEFAULT,
        EVIDENCE_TOOLS,
        LIST_LIMIT,
        MATCH_WIDTH,
        MAX_PAGE,
        MAX_SAVED_CHARS,
        MAX_TOOL_OUTPUT,
        NAVIGATION_TOOLS,
        SEARCH_LIMIT,
        SKIPPED_DIRS,
        TOOLS,
    )
    from nare.transport import CREDENTIAL_ENV, EFFORTS, FAILURE_FIELDS, TransientReason

    return {
        "contract": CONTRACT_VERSION,
        "nare": NARE_VERSION,
        "exit_codes": dict(EXIT_CODES),
        "never_started": NEVER_STARTED,
        "statuses": list(get_args(Status)),
        "event_types": list(get_args(EventType)),
        # Additive: every value a result's stop_reason can take, the kind of
        # ending it is and the statuses it comes with.
        "stop_reasons": [
            {"stop_reason": value, "kind": kind, "statuses": list(statuses)}
            for value, kind, statuses in STOP_REASONS
        ],
        # Additive: the names `--tools` accepts, so a caller can check that a
        # tool it means to allow exists before it spawns a run.
        "tools": sorted(TOOLS),
        # Additive: whether this host can confine bash (--bash-sandbox). The
        # availability is this machine's, not the build's, so a caller reads it
        # before it asks for the sandbox.
        "bash_sandbox": _bash_sandbox_contract(),
        "bash_max_timeout": {
            "flag": "--bash-max-timeout",
            "env": "NARE_BASH_MAX_TIMEOUT",
            "policy_field": "bash_max_timeout",
            "default": BASH_MAX_TIMEOUT_DEFAULT,
            "call_default": BASH_TIMEOUT_DEFAULT,
            "minimum": 1,
            "unit": "seconds",
            "above_maximum": "clamp",
        },
        "navigation": {
            "tools": sorted(NAVIGATION_TOOLS),
            "max_output": MAX_TOOL_OUTPUT,
            "page_limit": {"list": LIST_LIMIT, "search": SEARCH_LIMIT, "max": MAX_PAGE},
            "cursor": "opaque",
            "match_width": MATCH_WIDTH,
            "line_numbers_from": 1,
            "follows_symlinks": False,
            "skipped_dirs": sorted(SKIPPED_DIRS),
        },
        # Additive: what each read, list and search returned, as a record
        # with no content, on a progress event and in the session file.
        "evidence": {
            "tools": sorted(EVIDENCE_TOOLS),
            "event": "progress",
            "event_detail": "evidence",
            "session_field": "evidence",
            "digest": "sha256",
            "line_numbers_from": 1,
            "byte_end": "exclusive",
        },
        # Additive: how each call ended. Every call's tool_use event and its
        # one result event carry the same top-level tool_use_id.
        "tool_results": {
            "event": "progress",
            "event_detail": "tool_result",
            "id_field": "tool_use_id",
            "id_on": ["tool_use", "tool_result", "evidence", "image"],
            "fields": ["tool_use_id", "is_error", "chars"],
            "content": {"built_in": False, "mcp": True, "caller": True},
        },
        # Additive: a run bounded by wall clock, or stopped by a signal, still
        # saves its session and writes a result line.
        # Additive: a reply the model cut off, at the output cap or by repeating
        # itself, is corrected within this per-invocation budget before the run
        # ends with that stop reason.
        "cut_off_replies": {
            "flag": "--max-cutoffs",
            "default": CUTOFFS_DEFAULT,
            "per": "invocation",
            "stop_reasons": list(CUTOFF_REASONS),
            "event": "progress",
            "event_detail": "cutoff",
            "result_field": "cutoffs",
            "session_field": "cutoffs",
            "budget_keys": ["cutoffs", "used_cutoffs"],
        },
        # Additive: one final answer turn, tools disabled, before a budget
        # stops the run; and cache reads counted at a weight against it.
        "budget_wrapup": {
            "flag": "--budget-wrapup",
            "env": "NARE_BUDGET_WRAPUP",
            "default": BUDGET_WRAPUP_DEFAULT,
            "library_default": None,
            "off": "off",
            "valid": "0 < share <= 1",
            "per": "invocation",
            "stop_reason": "budget_wrapup",
            "status": "done",
            "event": "progress",
            "event_detail": "budget_wrapup",
            "budget_keys": ["wrapup"],
        },
        "budget_cache_read_weight": {
            "flag": "--budget-cache-read-weight",
            "env": "NARE_BUDGET_CACHE_READ_WEIGHT",
            "default": 1.0,
            "valid": "0 <= weight <= 1",
            "saved": True,
            "budget_keys": ["cache_read_weight", "counted_tokens"],
        },
        # Additive: a cap on the tool calls one invocation runs.
        "tool_call_limit": {
            "flag": "--max-tool-calls",
            "per": "invocation",
            "stop_reason": "tool_calls",
            "budget_keys": ["tool_calls", "used_tool_calls"],
        },
        # Additive: MCP tool definitions held back from the request. The model
        # finds a tool with `mcp_search`, loads it with `mcp_load`, and calls it
        # with `mcp_call`, whose `name` is the real `alias__tool`. The loaded set
        # is in the session file and on a progress event's detail.
        "mcp_deferral": {
            "flag": "--mcp-defer",
            "default": False,
            "tools": list(mcp_defer.META_TOOLS),
            "call_tool": mcp_defer.CALL,
            "load_limit": mcp_defer.LOAD_LIMIT,
            "search_limit": mcp_defer.SEARCH_LIMIT,
            "session_field": "mcp_loaded",
            "event": "progress",
            "event_detail": "mcp_defer",
        },
        "json_recovery": {
            "event": "progress",
            "event_detail": "json_recovery",
            "fields": ["turn", "model", "skipped_prose", "settled_closers"],
        },
        # Additive: how many times a failing --schema answer may be corrected.
        "schema_corrections": {
            "flag": "--max-corrections",
            "requires": "--schema",
            "per": "run",
            "default": 1,
            "free_when": (
                "fewer distinct errors than every earlier failing answer, "
                "with a budget above 1"
            ),
            "stop_reason": "schema_violation",
            "budget_keys": ["schema_corrections", "used_schema_corrections"],
            "result": "corrections",
        },
        "separate_corrections": {
            "flag": "--separate-corrections",
            "limit": "--max-corrections",
            "budget_key": "corrections_by_kind",
            "default": False,
        },
        "tool_repetition": {
            "flag": "--max-tool-repeats",
            "minimum": 2,
            "default": None,
            "stop_reason": "tool_repetition",
        },
        "test_integrity": {
            "flags": ["--report-test-changes", "--test-pattern", "--protect-tests"],
            "result_field": "test_changes",
            "changes": ["created", "modified", "deleted"],
            "stop_reason": "test_changes",
        },
        "saved_tool_output": {
            "flag": "--save-tool-output",
            "session_field": "tool_outputs",
            "tools": ["read", "search"],
            "max_chars": MAX_SAVED_CHARS,
        },
        "work_verification": {
            "flags": ["--verify-command", "--verify-timeout", "--require-unchanged"],
            "arguments": ["verify", "require_unchanged"],
            "result_field": "verification",
            "event_detail": "verification",
            "statuses": ["unchecked", "passed", "failed", "error"],
            "stdin": ["answer", "reads"],
            "stop_reason": "verification_failed",
            "budget": "--max-corrections",
        },
        "answer_requirement": {
            "flag": "--require-answer",
            "argument": "require_answer",
            "default": False,
            "correction": {"kind": "answer", "budget": "--max-corrections"},
            "event_detail": "answer_correction",
            "stop_reason": "no_answer",
        },
        "decision_requirement": {
            "flag": "--require-decision",
            "argument": "require_decision",
            "default": False,
            "correction": {"kind": "decision", "budget": "--max-corrections"},
            "event_detail": "decision_correction",
            "stop_reason": "decision_required",
        },
        "command_requirements": {
            "flag": "--require-commands",
            "argument": "require_commands",
            "requires": "bash",
            "source": "current prompt only",
            "forms": ["exact command", "numbered series"],
            "correction": {
                "kind": "commands",
                "budget": "shared with schema and read corrections",
            },
            "stop_reason": "commands_required",
        },
        # Additive: reads a final answer must rest on, held as corrections.
        "context_sizing": {
            "events": ["cost", "error"],
            "event_detail": "context",
            "fields": [
                "input_estimate",
                "prefix_chars",
                "output_reserve",
                "window",
                "calibrated",
            ],
            "recovery_detail": "context_recovery",
            "max_recoveries_per_turn": 1,
        },
        "file_versions": {
            "tools": ["write", "edit"],
            "opt_out_flag": "--no-stale-check",
            "policy": "stale_check",
            "replacement": "complete coverage of an observed file at one digest",
            "default": True,
        },
        "read_requirements": {
            "freshness": "latest read digest must match current file content",
            "flags": ["--require-reads", "--require-read"],
            "requires": "read",
            "counts": "distinct files, with a returned range or an empty file",
            "correction": {"kind": "reads", "budget": "shared with schema corrections"},
            "stop_reason": "reads_required",
            "result": "reads",
        },
        # Additive: paths a typed answer cites must have been read. POINTER is a
        # JSON pointer into the answer; `*` matches any index or key.
        "cited_reads": {
            "flag": "--require-cited-reads",
            "requires": ["--schema", "read"],
            "pointer": "RFC 6901 with * as a wildcard token",
            "matches": "string values only; other values are not paths",
            "counts": "successful reads inside the root, as the read requirements",
            "check_argument": "read records, for a check with two positional arguments",
            "correction": {"kind": "reads", "budget": "shared with schema corrections"},
            "stop_reason": "reads_required",
            "result": "reads",
            # Additive (#297): for an answer that cites files under other names
            # than they were read.
            "map": {
                "flag": "--cited-read-map",
                "argument": "cited_read_map",
                "requires": "--require-cited-reads",
                "shape": (
                    "JSON object: cited value to a root-relative path or list of paths"
                ),
                "keys": "matched exactly as the answer holds them",
                "satisfied_by": "any one listed path read",
                "unmapped": "compared as cited",
                "outside_root": "refused before the run",
            },
        },
        # Additive (#296): a caller check the command line runs, for a caller
        # that cannot import nare. Its errors are corrected in the session, as
        # a Python check's are.
        "check_command": {
            "flag": "--check-command",
            "argv": "JSON array of strings, run without a shell",
            "timeout_flag": "--check-timeout",
            "default_timeout": COMMAND_TIMEOUT_DEFAULT,
            "requires": "--schema",
            "runs_on": "a final answer that passes the schema",
            "cwd": "--root, else the current directory",
            "credentials": "withheld",
            "sandbox": "not confined by --bash-sandbox",
            # Additive (#344): a check file the model could rewrite never runs.
            "in_root": {
                "refused": (
                    "an argv word naming a file inside --root or an --add-root, "
                    "links followed"
                ),
                "when": "the run allows write, edit or bash",
                "exit": 2,
                "allow_flag": "--allow-check-in-root",
            },
            "stdin": {
                "answer": "the parsed answer",
                "reads": "the run's read records",
            },
            "stdout": (
                "JSON list of errors: {code, message, location?, guidance?} or strings"
            ),
            "passes": "an empty list",
            "budget": "--max-corrections, shared with schema corrections",
            "failure": {
                "when": ["non-zero exit", "timeout", "stdout not a list of errors"],
                "status": "error",
                "stop_reason": None,
                "error_prefix": "check raised CheckCommandFailed: ",
            },
        },
        "deadline": {
            "flag": "--timeout",
            "signals": list(STOP_SIGNALS),
            "stop_reasons": {"timeout": "timeout", "signal": "interrupted"},
            "exit": EXIT_CODES["error"],
        },
        "image_input": {
            "flag": "--image-input",
            "tool": "read",
            "media_types": ["image/png", "image/jpeg"],
            "max_bytes": MAX_IMAGE_BYTES,
            "max_pixels": MAX_IMAGE_PIXELS,
            "max_edge": MAX_IMAGE_EDGE,
        },
        # Additive: built-in calls are checked against the tool's schema
        # before approval, and a bad call is an is_error result.
        "tool_arguments": {
            "checked": "built_in",
            "against": "input_schema",
            "before": "approval",
            "unknown_parameters": "refused",
            "null_optional": "absent",
            "malformed_json": "is_error",
            "repeated_keys": "is_error",
        },
        # Additive: how each tool's result is held to the output cap.
        "tool_output": {
            "max_chars": MAX_TOOL_OUTPUT,
            "bash": "head_and_tail_per_stream",
            "mcp": "head_and_tail",
            "caller": "head_and_tail",
            "read": "head_then_continue_notice",
        },
        # Additive: tools the caller registers, in-process or by a command the
        # command line runs. Checked, approved and recorded like built-ins.
        "caller_tools": {
            "in_process": "nare.Tool",
            "flag": "--command-tools",
            "default_timeout": COMMAND_TIMEOUT_DEFAULT,
            "names": "1-64 letters, digits, _ or -; not a built-in name; no __",
            "arguments": "checked against input_schema",
            "before": "approval",
            "failure": "is_error",
            "allowlist": "--tools or policy.tools",
            "event_label": "caller result",
            "context": {
                "type": "nare.CallContext",
                "opt_in": "Tool.context",
                "time_limit": "Tool.timeout",
                "stopped_outcomes": ["timed_out", "cancelled"],
            },
        },
        # Additive: the provider credentials bash runs without, and how a
        # caller lets a task that needs one have it.
        "bash_env": {
            "withheld": sorted(CREDENTIAL_ENV),
            "opt_in_flag": "--bash-credentials",
            "policy_field": "bash_credentials",
        },
        "prompt_input": {
            "file_flag": "--prompt-file",
            "stdin_positional": "-",
            "encoding": "utf-8",
            "exclusive": True,
        },
        # Additive: each argv system option's file route, and that a resume
        # with no system option sends the prompt the session field recorded.
        "system_input": {
            "file_flags": {
                "--system": "--system-file",
                "--append-system": "--append-system-file",
            },
            "encoding": "utf-8",
            "exclusive": True,
            "session_field": "system",
            "resume": "recorded",
        },
        # Additive: a resume written to a new file. The original is only read,
        # and the new session records where it came from.
        "session_fork": {
            "flag": "--fork",
            "requires": ["--resume", "--session"],
            "session_field": "forked_from",
            "fields": ["session_id", "turn", "path"],
        },
        # Additive: a caller checks for it before asking for constrained
        # answers, and refuses to run unconstrained rather than guess.
        "structured_output": {
            "flag": "--structured-output",
            "modes": ["json_schema", "json_object", "tool_call"],
            "provider_modes": {
                "anthropic": ["json_schema"],
                "bedrock": ["json_schema"],
                "openai": ["json_schema", "json_object", "tool_call"],
                "vanik": ["json_schema", "json_object", "tool_call"],
                "vanik-staging": ["json_schema", "json_object", "tool_call"],
            },
            "requires": "--schema",
            "providers": ["anthropic", "bedrock", "openai", *VANIK],
            "constrained_turns": ["schema_correction", "tool_free_run"],
            # Sent through the SDK's transform, which moves these into
            # descriptions; nare's validator still enforces every one.
            "anthropic_not_enforced_at_decode": [
                "minimum",
                "maximum",
                "exclusiveMinimum",
                "exclusiveMaximum",
                "minLength",
                "maxLength",
                "pattern",
                "maxItems",
                "minItems above 1",
                "uniqueItems",
                "const",
                "oneOf exclusivity",
                "additionalProperties other than false",
            ],
            "event": "progress",
            "event_detail": "structured_output",
        },
        "routing": {
            "adaptive_effort": "--adaptive-effort",
            "levels": ["low", "medium", "high"],
            "escalate_model": "--escalate-model",
            "verification_failures": 2,
            "requires_verification_for_escalation": True,
            "result_field": "routing",
        },
        # Additive: the levels --effort takes and what each rail sends.
        "effort": {
            "flag": "--effort",
            "levels": list(EFFORTS),
            "providers": {
                "anthropic": {
                    "request": {"output_config": {"effort": "LEVEL"}},
                    "thinking": {"type": "adaptive"},
                },
                "bedrock": {
                    "request": {"output_config": {"effort": "LEVEL"}},
                    "thinking": {"type": "adaptive"},
                },
                "openai": {
                    "request": {"reasoning_effort": "LEVEL"},
                    "meaning": "server",
                },
            }
            | {
                # Vanik stops at xhigh, so max is sent as xhigh.
                name: {
                    "request": {"reasoning_effort": "LEVEL"},
                    "meaning": "server",
                    "sent_as": {"max": "xhigh"},
                }
                for name in VANIK
            },
            "thinking_budget": {
                "flag": "--thinking-budget",
                "providers": ["anthropic", "bedrock"],
                "request": {"thinking": {"type": "enabled", "budget_tokens": "N"}},
            },
            "session_fields": ["effort", "thinking_budget"],
        },
        # Additive: in-run resends of a transient model request failure.
        "request_retries": {
            "flags": {
                "retries": "--request-retries",
                "seconds": "--request-retry-seconds",
            },
            "env": {
                "retries": "NARE_REQUEST_RETRIES",
                "seconds": "NARE_REQUEST_RETRY_SECONDS",
            },
            "default": {"retries": RETRIES_DEFAULT, "seconds": RETRY_SECONDS_DEFAULT},
            "per": "model_request",
            "providers": ["anthropic", "bedrock", "openai", *VANIK],
            "event": "progress",
            "event_detail": "retry",
            "result_field": "retries",
            "session_field": "retries",
        },
        # Additive: admission queueing of provider capacity refusals. Separate
        # from request_retries: a refused request was never dispatched, so it
        # has no budget in common with a failed one. Off unless enabled.
        "capacity_queue": {
            "flags": {
                "enable": "--capacity-queue",
                "wait_seconds": "--capacity-wait-seconds",
                "refusals": "--capacity-refusals",
            },
            "env": {
                "enable": "NARE_CAPACITY_QUEUE",
                "wait_seconds": "NARE_CAPACITY_WAIT_SECONDS",
                "refusals": "NARE_CAPACITY_REFUSALS",
            },
            "default": {
                "enable": False,
                "wait_seconds": CAPACITY_WAIT_DEFAULT,
                "refusals": CAPACITY_REFUSALS_DEFAULT,
            },
            "per": "model_request",
            "providers": ["openai", *VANIK],
            # What each provider refuses for capacity with, before dispatch.
            "refusals": {
                "openai": [{"status": 429, "marker": "max_parallel_requests"}],
            }
            | {
                name: [
                    {"status": 429, "marker": "parallel_limit_exceeded"},
                    {"status": 503, "marker": "no_eligible_offer"},
                    {"status": None, "marker": "host_yielded"},
                    {
                        "status": 503,
                        "marker": "original_status",
                        "header": "X-Original-Status",
                    },
                ]
                for name in VANIK
            },
            "event": "progress",
            "event_detail": "capacity",
            "result_field": "capacity_refusals",
            "session_field": "capacity_refusals",
        },
        # Additive: the adaptive limit per provider route (issue 289). Needs the
        # queue above; off unless enabled. The limit is one value per route and
        # is shared across processes only when a shared directory is named.
        "capacity_adaptive": {
            "flags": {
                "enable": "--capacity-adaptive",
                "ceiling": "--capacity-ceiling",
                "floor": "--capacity-floor",
                "quiet_seconds": "--capacity-quiet-seconds",
                "shared_dir": "--capacity-shared-dir",
            },
            "env": {
                "enable": "NARE_CAPACITY_ADAPTIVE",
                "ceiling": "NARE_CAPACITY_CEILING",
                "floor": "NARE_CAPACITY_FLOOR",
                "quiet_seconds": "NARE_CAPACITY_QUIET_SECONDS",
                "shared_dir": "NARE_CAPACITY_SHARED_DIR",
            },
            "default": {
                "enable": False,
                "ceiling": CEILING_DEFAULT,
                "floor": FLOOR_DEFAULT,
                "quiet_seconds": QUIET_SECONDS_DEFAULT,
                "shared_dir": None,
            },
            "modes": {
                "off": "neither flag",
                "fixed": "--capacity-queue alone (the queue, no limit)",
                "adaptive": "--capacity-queue with --capacity-adaptive",
            },
            "per": "model_request",
            "providers": ["openai", *VANIK],
            "event": "progress",
            "event_detail": "capacity_limit",
            "result_field": "capacity_limit",
            "session_field": "capacity_limit",
            "slot_wait_result_field": "capacity_slot_wait_seconds",
        },
        # Additive (#300): the built-in compaction defaults, the values a run
        # uses when neither a flag nor its environment variable names one. They
        # are the build's, never this machine's environment, so a caller that
        # pins behavior across upgrades can record them and see one change.
        "compaction": {
            "flags": {
                "mode": "--compaction",
                "trigger": "--compaction-trigger",
                "target": "--compaction-target",
            },
            "env": {
                "mode": "NARE_COMPACTION",
                "trigger": "NARE_COMPACTION_TRIGGER",
                "target": "NARE_COMPACTION_TARGET",
            },
            "default": {
                "mode": COMPACTION_DEFAULT,
                "trigger": TRIGGER,
                "target": TARGET,
            },
            "modes": list(COMPACTION_MODES),
            "unit": "share of the context window",
            "valid": "0 < target < trigger <= 1",
            "per": "invocation",
            "saved": False,
        },
        # Additive (#314): how the model request a run ended on failed, so a
        # caller tells a refused request shape (400, 422) from a refused
        # credential (401, 403), a gateway failure after retries (5xx) and a
        # connection that never opened, without reading `error`. `reason` uses
        # the retry rule's names; null is a failure nothing names. Present
        # (non-null) only on a run that ended `error` with a null stop_reason
        # on a provider request; null after nare's own failure.
        "provider_failure": {
            "reasons": [*get_args(TransientReason), "quota", None],
            "fields": list(FAILURE_FIELDS),
            "providers": ["anthropic", "bedrock", "openai", *VANIK],
            "event": "error",
            "event_detail": "failure",
            "result_field": "failure",
            "session_field": "failure",
        },
        "request_timeout": {
            "flag": "--request-timeout",
            "env": "NARE_REQUEST_TIMEOUT",
            "default": 600.0,
            "providers": ["anthropic", "bedrock", "openai", *VANIK],
        },
        "proxy_num_retries": {
            "flag": "--proxy-num-retries",
            "providers": ["openai"],
            "request_field": "num_retries",
            "default": None,
        },
        # Additive: opt-in prompt-cache markers on the openai rail, for a
        # proxy that forwards them. The anthropic rail always sends them.
        "cache_breakpoints": {
            "flag": "--cache-breakpoints",
            "env": "NARE_CACHE_BREAKPOINTS",
            "providers": ["openai"],
            "default": False,
            "marker": {"type": "ephemeral"},
        },
        # Additive: where a backend-reported cost comes from. A non-streamed
        # reply reads the response headers. A stream's headers precede final
        # usage, so a streamed openai turn reads the cost field a LiteLLM proxy
        # puts on the final usage chunk instead (only from a response carrying
        # x-litellm-* headers). A reported cost is never estimated; with none,
        # prices estimate it, and with no prices it is null.
        "context_discovery": {
            "outcomes": ["recovered", "fallback"],
            "max_attempts": 2,
            "fallback_tokens": 32000,
            "cache_failures": False,
        },
        "partial_usage": {
            "missing_counters": "usage.incomplete",
            "known_subtotal": "usage.known_cost",
            "estimate_incomplete_usage": False,
            "unknown_total": None,
        },
        "reported_cost": {
            "proxy": "litellm",
            "headers": ["x-litellm-response-cost", "x-litellm-response-cost-original"],
            "header_rails": ["anthropic", "openai"],
            "streamed": {"openai": "usage.cost"},
            "estimated": False,
        },
        # Additive (#315): how long each model request took, measured inside
        # nare on a monotonic clock from when the attempt that answered was
        # sent. Waits nare itself spends (compaction, admission and capacity
        # waits, retry backoff, failed attempts) all come before that. A true
        # below is a time the rail measures; false is one it reports as null.
        "request_timing": {
            "event": "cost",
            "event_detail": "timing",
            "fields": [
                "headers_seconds",
                "first_token_seconds",
                "total_seconds",
                "generation_seconds",
            ],
            "clock": "monotonic",
            "unit": "seconds",
            "from": "request sent",
            "attempt": "the attempt that answered",
            "excludes": [
                "compaction",
                "capacity slot waits",
                "capacity queue waits",
                "retry backoff",
                "failed attempts",
            ],
            "first_token": "first chunk of text, reasoning or a tool call",
            "generation": "total minus first token; null without final usage",
            "untimed_transport": "null",
            "providers": {
                rail: {
                    "streamed": {
                        "headers_seconds": True,
                        "first_token_seconds": True,
                        "total_seconds": True,
                        "generation_seconds": True,
                    },
                    "unstreamed": {
                        "headers_seconds": True,
                        "first_token_seconds": False,
                        "total_seconds": True,
                        "generation_seconds": False,
                    },
                }
                for rail in ("anthropic", "bedrock", "openai")
            }
            | {
                # Streamed on the wire whatever --stream says, so every time
                # is measured.
                name: {
                    kind: dict.fromkeys(
                        [
                            "headers_seconds",
                            "first_token_seconds",
                            "total_seconds",
                            "generation_seconds",
                        ],
                        True,
                    )
                    for kind in ("streamed", "unstreamed")
                }
                for name in VANIK
            }
            | {"fake": "the reply's timing, else zeros (first token null unstreamed)"},
            "result_field": "request_timing",
            "result_per": "invocation",
            "result_fields": [
                "requests",
                "timed",
                "headers_seconds",
                "total_seconds",
                "first_tokens",
                "first_token_seconds",
                "generation_seconds",
                "generation_output_tokens",
            ],
        },
        # Additive: every `nare run` option, so a caller checks that a flag
        # exists instead of comparing release numbers.
        "flags": flags_of(_run_parser()),
        # Additive: the other tools' spellings `flags` accepts, each onto the
        # nare flag it stands for.
        "flag_aliases": flag_aliases_of(_run_parser()),
        # The redaction is part of what a caller relies on: event `text` and
        # whatever a caller pipes through `nare redact` carry it, and a rule
        # change is a change to what those mean.
        "redaction": {
            "version": REDACTION_VERSION,
            "rules": list(REDACTION_RULES),
        },
    }
