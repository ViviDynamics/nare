# The machine contract

This is contract version 4.

A caller drives nare as a subprocess and turns three things into decisions: the
JSONL event stream on stdout, the session file, and the exit code. This document
is what a caller may rely on, and what nare promises not to change without
saying so.

Read the contract as data instead of parsing this page:

    nare contract

It prints the version, the exit codes, the statuses, the stop reasons
(`stop_reasons`), the event types, the
built-in tool names (`tools`), the navigation limits (`navigation`), the read
evidence record (`evidence`), the tool result record (`tool_results`), the
system prompt routes (`system_input`), every `nare run` option (`flags`), the
other tools' spellings of them (`flag_aliases`) and the redaction rule set this
build speaks.

## Refusing a contract you do not speak

    nare run --contract 3 --yes "..."

When the caller's number and nare's differ, nare exits 2 before starting and
writes nothing to stdout. A caller that pins the version it understands never
mis-reads a stream from a newer nare; it fails on the first run instead, with
both numbers named on stderr.

The session file carries the same number. Resuming a session written under a
different contract is refused for the same reason.

## The person-facing commands

`nare`, `nare "<task>"`, `nare -p` and `nare exec` are for a person at a
terminal, and this contract does not cover them: their text output may change
in any release. Two things about them are fixed, because they reuse `nare run`:

- `nare -p --output-format stream-json` (also `--json` or `--jsonl`, and the
  same under `nare exec`) prints exactly the event stream and `result` line
  `nare run --jsonl` prints, with the same exit codes. `--output-format json`
  prints that `result` line alone.
- They take every `nare run` flag listed below, with the same meaning, plus
  `-p`/`--print`, `--output-format` and `--json`. Without a permission flag
  (`--yes` or one of its [spellings](#other-tools-spellings)), a call the
  terminal UI would ask about is denied, and the model is told.

A person-facing run given no `--session` saves to the store,
`$NARE_HOME/sessions/<project>/<id>.json`, and takes `-c`/`--continue`,
`-r <id>`, `--fork-session`, `nare resume`, `nare fork`, `nare exec resume` and
`nare sessions` to find one again. The files have the session file's shape,
plus `started_at` (an ISO 8601 UTC time), a field with a default that `nare
run`'s files never carry. `nare run` without `--session` writes nothing, as
before.

`nare -p` and `nare exec` read piped stdin (a pipe, a socket or a file) as
follows. With a task on the command line, stdin is extra context, added after
the task in a `<stdin>` block (`cat f.py | nare -p "explain"`), but only if its
first bytes or its end arrive within 1 second. If neither does, as for a
caller that spawns nare with a stdin pipe it never writes to or closes, stdin
is left unread, a one-line note on stderr says so, and the task runs alone. A
producer slower than that to start (a network fetch, a build) needs a longer
wait: `NARE_STDIN_WAIT_SECONDS` sets it in seconds, and `inf` waits as long as
stdin takes. A file redirect (`< f.py`) skips the wait, since it cannot block.
Once bytes arrive the read goes on to the end, except that it stops at 1 MiB
(a file too), or after 30 seconds with no new bytes and no end (or the wait,
if that is longer); the context is then what arrived, cut at a whole
character, with a note on stderr. With `--prompt-file`, stdin is not read.

With no task, piped stdin is the whole prompt, read to its end: there is
nothing else to run. On a resume (`-c`, `-r <id>`, `nare exec resume`) with no
task it is the follow-up, read with the same 1 second wait as context, since a
resume can go on without one: a caller resuming with an idle open pipe gets
the resume after the wait, not a hang. A positional `-` always reads stdin to
its end, so a slow producer can still send a follow-up (`slow | nare -p -c
-`). A resume of a session that ended (`done`, or `blocked` on a question)
with no task (or a blank one) and no nonblank stdin exits 2 before any model
call and leaves the session file as it was: running it again would only
repeat its last turn.
A session that stopped partway (an error, a limit or a signal) continues
without a follow-up, as `nare run --resume` does. `nare run` reads stdin only
for positional `-` ([prompt input](#prompt-input)).

A key stored with `nare auth login` (in `$NARE_HOME/credentials.json`) is used
by every command, `nare run` included, when the provider's environment
variable is unset; the variable, when set, wins. A run with neither fails as it
always has.

They also add the project's AGENTS.md (or CLAUDE.md) files to the system
prompt, which `nare run` never does unless asked ([Project
instructions](#project-instructions)).

`nare run` without `--yes` refuses to start, exit 2 with nothing on stdout,
whenever stdin is not a terminal. A caller that spawns it never gives it one,
so for a caller nothing changed. With a terminal on stdin it asks the person
there before each call the terminal UI would ask about, on stderr, and the
stream on stdout is the same.

## Run flags

`nare contract` lists every `nare run` option under `flags`, keyed by name,
so a caller checks that a flag exists before it spawns a run instead of
comparing release numbers:

```json
"flags": {"--stream": {"takes_value": false, "choices": null},
          "--effort": {"takes_value": true,
                       "choices": ["low", "medium", "high", "xhigh", "max"]}}
```

`takes_value` is false for a switch and true for an option that takes an
argument; `choices` is the list of accepted values, or `null` when any value
of the option's type is accepted. The key is read from the argument parser
when `nare contract` runs, so it cannot drift from what `nare run` accepts.
A flag's entry carries no default, because several defaults come from the
environment. Some built-in defaults, the values a run uses when neither the flag
nor its environment variable is set, are advertised in their feature's own
entry instead: compaction under `compaction` ([Compaction
modes](#compaction-modes)), and `request_retries`, `capacity_queue` and others.
Some are not yet advertised, among them `--max-turns`, `--provider` and
`--model`. The positional prompt is advertised under `prompt_input`. A new flag is a new entry here and
keeps the contract version; removing or renaming one bumps it, and so does
changing what an existing flag does, as version 4 did for `--allowed-tools`
([Changes in version 4](#changes-in-version-4)).

| Flag | Takes a value | Choices | What it does |
| --- | --- | --- | --- |
| `--prompt-file` | yes | | Read the task from a UTF-8 file ([Prompt input](#prompt-input)) |
| `--stream` | no | | Stream text and reasoning while each turn runs ([Streaming model turns](#streaming-model-turns)) |
| `--jsonl` | no | | Emit the JSONL event stream on stdout |
| `--json` | no | | Codex's `--jsonl` ([Other tools' spellings](#other-tools-spellings)) |
| `--yes` | no | | Approve every tool call; required for unattended runs |
| `--dangerously-skip-permissions` | no | | Claude Code's `--yes` ([Other tools' spellings](#other-tools-spellings)) |
| `--dangerously-bypass-approvals-and-sandbox` | no | | Codex's `--yes` |
| `--yolo` | no | | Codex's short `--yes` |
| `--permission-mode` | yes | `default`, `acceptEdits`, `plan`, `bypassPermissions` | Claude Code's approval modes: as without `--yes`, also approve `write` and `edit` unasked in the working folders, only the read-only tools, `--yes` ([Other tools' spellings](#other-tools-spellings)) |
| `--ask-for-approval` | yes | `never`, `on-request` | Codex's approval policy, also `-a`: `--yes`, or as without it |
| `--sandbox` | yes | `read-only`, `workspace-write`, `danger-full-access` | Codex's sandbox, also `-s`: only the read-only tools, `--bash-sandbox` with `--root` defaulting to the working directory, or no sandbox |
| `--contract` | yes | | The contract version the caller speaks ([Refusing a contract](#refusing-a-contract-you-do-not-speak)) |
| `--schema` | yes | | JSON Schema file the final answer must satisfy ([Answer schemas](#answer-schemas)) |
| `--json-schema` | yes | | Claude Code's `--schema`; also takes the schema inline, as JSON |
| `--output-schema` | yes | | Codex's `--schema`; also takes the schema inline, as JSON |
| `--structured-output` | yes | `json_schema`, `json_object`, `tool_call` | Select supported answer encoding, on the anthropic, bedrock and openai rails ([Schema-constrained answers](#schema-constrained-answers)) |
| `--max-tool-calls` | yes | | Run at most this many tool calls in this invocation ([Budgets and partial results](#budgets-and-partial-results)) |
| `--max-corrections` | yes | | Share this many corrections across answer, schema, read, command and work checks, default 1 ([Schema corrections](#schema-corrections)) |
| `--separate-corrections` | no | | Give each correction kind its own allowance |
| `--adaptive-effort` | no | | Choose reasoning effort locally and raise it after failed verification ([Reasoning effort](#reasoning-effort)) |
| `--escalate-model` | yes | | Send the conversation to a second model on the same provider after two failed verifications. Requires at least two corrections |
| `--max-tool-repeats` | yes | | Stop after N matching calls without progress, minimum 2 |
| `--report-test-changes` | no | | Compare test files before and after the run |
| `--test-pattern` | yes | | Also report root-relative paths matching this glob. Repeatable |
| `--protect-tests` | no | | Refuse direct test edits and fail on detected changes |
| `--save-tool-output` | no | | Keep large redacted results for read and search |
| `--require-unchanged` | yes | | Check the contents and permissions of a file under the root, repeatable ([Work verification](#work-verification)) |
| `--verify-command` | yes | | Check the final workspace with a trusted JSON argv ([Work verification](#work-verification)) |
| `--verify-timeout` | yes | | Seconds per verifier attempt, default 30 ([Work verification](#work-verification)) |
| `--check-command` | yes | | A caller check the command line runs: a JSON array argv whose errors are corrected like schema errors ([A check from the command line](#a-check-from-the-command-line)) |
| `--allow-check-in-root` | no | | Run a `--check-command` that names a file inside `--root` or an `--add-root` although the run allows `write`, `edit` or `bash`; needs `--check-command` ([A check from the command line](#a-check-from-the-command-line)) |
| `--check-timeout` | yes | | How long `--check-command` may run on one answer, default 30 seconds ([A check from the command line](#a-check-from-the-command-line)) |
| `--max-cutoffs` | yes | | Correct up to this many replies cut off at the output cap or by repeating one span, in this invocation ([Cut-off replies](#cut-off-replies)) |
| `--require-answer` | no | | Require final text and correct missing tool calls ([Answer requirements](#answer-requirements)) |
| `--require-decision` | no | | Check missing values, ambiguous removals and test changes ([Decision checks](#decision-checks)) |
| `--require-commands` | no | | Require one exact shell command or numbered series from the current prompt ([Command requirements](#command-requirements)) |
| `--require-reads` | yes | | Hold the final answer until the run has read at least this many distinct files ([Read requirements](#read-requirements)) |
| `--require-read` | yes | | Hold the final answer until the run has read this path, relative to `--root`; repeatable ([Read requirements](#read-requirements)) |
| `--require-cited-reads` | yes | | Hold the final answer until the run has read each path the answer cites, found by a JSON pointer into the `--schema` answer; repeatable ([Read requirements](#read-requirements)) |
| `--cited-read-map` | yes | | JSON file mapping a cited value to the `--root`-relative path, or paths, whose read satisfies it; needs `--require-cited-reads` ([Read requirements](#read-requirements)) |
| `--timeout` | yes | | Wall clock for this invocation ([Run deadline and stop signals](#run-deadline-and-stop-signals)) |
| `--compaction` | yes | `elide`, `summary` | What nare does first at the compaction point: elide old tool output, or have the model summarize its oldest turns ([Compaction modes](#compaction-modes)) |
| `--compaction-trigger` | yes | | The share of the window where compaction starts, default `0.8`; with `--compaction-target`, `0 < target < trigger <= 1` ([Compaction modes](#compaction-modes)) |
| `--compaction-target` | yes | | The share that elision stops at, default `0.6`; below the trigger ([Compaction modes](#compaction-modes)) |
| `--project-instructions` | no | | Add the project's AGENTS.md files (CLAUDE.md where a directory has none) after the system prompt; off in `nare run` ([Project instructions](#project-instructions)) |
| `--request-timeout` | yes | | HTTP timeout for each model request ([Provider retries and the request timeout](#provider-retries-and-the-request-timeout)) |
| `--request-retries` | yes | | Resend a model request after a transient failure, up to this many times |
| `--request-retry-seconds` | yes | | Longest wait between one request's retries |
| `--capacity-queue` | no | | Wait out a provider capacity refusal and resend the same request, not a retry ([capacity queueing](#capacity-queueing)) |
| `--capacity-wait-seconds` | yes | | Most seconds one request may spend queued on capacity refusals |
| `--capacity-refusals` | yes | | Most capacity refusals one run queues |
| `--capacity-adaptive` | no | | Adapt the in-flight limit on the provider route to capacity refusals ([Adaptive capacity](#adaptive-capacity)) |
| `--capacity-ceiling` | yes | | Most requests in flight on the route, and the limit's ceiling. Needs `--capacity-adaptive` |
| `--capacity-floor` | yes | | The lowest limit a refusal can cut to. Needs `--capacity-adaptive` |
| `--capacity-quiet-seconds` | yes | | Seconds without a refusal before the limit rises by one. Needs `--capacity-adaptive` |
| `--capacity-shared-dir` | yes | | A local directory where nare processes that name it share one limit per route. Needs `--capacity-adaptive` |
| `--proxy-num-retries` | yes | | Send `num_retries` to an OpenAI-compatible proxy |
| `--cache-breakpoints` | no | | Mark prompt-cache breakpoints on the openai rail ([Prompt-cache breakpoints](#prompt-cache-breakpoints)) |
| `--provider` | yes | `anthropic`, `bedrock`, `openai`, `vanik`, `vanik-staging`, `fake` | Model provider (default `vanik`). `bedrock` is Claude on Amazon Bedrock, signed with AWS credentials. `vanik` is the Vanik AI API and `vanik-staging` its staging deployment. |
| `--replay` | yes | | JSON script of replies `--provider fake` replays ([Scripted runs](#scripted-runs)) |
| `--model` | yes | | Model name, also `-m`. Defaults to `glm-5.3-flash` on both VanikAI deployments. `provider/model` picks the provider too when neither `--provider`, `NARE_PROVIDER` nor `--base-url` names one ([Other tools' spellings](#other-tools-spellings)) |
| `--base-url` | yes | | Override the provider endpoint (on `bedrock`, the Bedrock runtime endpoint) |
| `--region` | yes | | AWS region for `--provider bedrock`; refused with any other provider |
| `--temperature` | yes | | Sampling temperature; not accepted by the anthropic provider |
| `--max-tokens` | yes | | Output token cap per response |
| `--context-window` | yes | | Context window used for elision |
| `--budget-tokens` | yes | | Cumulative session token budget ([Budgets and partial results](#budgets-and-partial-results)) |
| `--budget-usd` | yes | | Cumulative session dollar budget |
| `--max-budget-usd` | yes | | Claude Code's `--budget-usd` |
| `--budget-wrapup` | yes | | Share of a budget at which the next turn is the final answer turn, tools disabled, or `off` (default `0.85`) ([Final answer turn before the budget](#final-answer-turn-before-the-budget)) |
| `--budget-cache-read-weight` | yes | | The weight a cache read token counts at against `--budget-tokens`, 0 to 1 (default 1) ([Cache reads at a weight](#cache-reads-at-a-weight)) |
| `--effort` | yes | `low`, `medium`, `high`, `xhigh`, `max` | Reasoning effort ([Reasoning effort](#reasoning-effort)) |
| `--thinking-budget` | yes | | A fixed thinking budget, anthropic and bedrock only, for older models |
| `--system` | yes | | Replace the default system prompt ([System prompt input](#system-prompt-input)) |
| `--system-file` | yes | | `--system`, read from a UTF-8 file |
| `--system-prompt` | yes | | Claude Code's `--system` |
| `--system-prompt-file` | yes | | Claude Code's `--system-file` |
| `--append-system` | yes | | Add text after the system prompt |
| `--append-system-file` | yes | | `--append-system`, read from a UTF-8 file |
| `--append-system-prompt` | yes | | Claude Code's `--append-system` |
| `--append-system-prompt-file` | yes | | Claude Code's `--append-system-file` |
| `--tools` | yes | | Comma-separated tools the run may call, or `none` |
| `--allowed-tools` | yes | | Claude Code's flag, also `--allowedTools`: pre-approves the tools it names, in nare's or Claude Code's spelling, and leaves the others available (`--tools` narrows the set); `Bash(PATTERN)` is `--bash-allow`; repeatable ([Other tools' spellings](#other-tools-spellings)) |
| `--disallowed-tools` | yes | | Built-in tools the run may not call, also `--disallowedTools`; `Bash(PATTERN)` is `--bash-deny`; repeatable |
| `--root` | yes | | Confine file tools to a directory and run `bash` in it; pinned when the run starts ([Pinned roots](#pinned-roots)) |
| `--add-root` | yes | | Let the file tools also reach this directory; needs `--root`; repeatable ([Added roots](#added-roots)) |
| `--add-dir` | yes | | Claude Code's `--add-root`; repeatable |
| `--no-stale-check` | no | | Allow built-in file changes after an intervening change |
| `--bash-credentials` | no | | Let `bash` see the provider credentials nare reads ([The bash environment](#the-bash-environment)) |
| `--bash-allow` | yes | | Run a `bash` command matching PATTERN without asking; repeatable ([Bash command rules](#bash-command-rules)) |
| `--bash-deny` | yes | | Refuse a `bash` command matching PATTERN, even with `--yes`; repeatable ([Bash command rules](#bash-command-rules)) |
| `--bash-max-timeout` | yes | | Cap each Bash call in seconds (default 600, `NARE_BASH_MAX_TIMEOUT`) |
| `--bash-sandbox` | no | | Run each `bash` command under the OS sandbox: writes only in `--root`, each `--add-root` and a private temp dir, credentials unreadable, no network ([Bash sandbox](#bash-sandbox)) |
| `--bash-network` | no | | With `--bash-sandbox`, let `bash` use the network ([Bash sandbox](#bash-sandbox)) |
| `--resume` | yes | | Continue the session at a path, also `-r`. `nare tui --resume` with no path picks one of this directory's saved sessions; `nare run` needs the path. `nare -p`, `nare exec` and `nare "<task>"` also take a session id from `nare sessions` |
| `--mcp-config` | yes | | JSON file of MCP servers, in nare's format or Claude Code's `mcpServers` format ([MCP tool sources](#mcp-tool-sources)) |
| `--strict-mcp-config` | no | | Load only the servers `--mcp-config` names, as `nare run` always does; the person-facing forms otherwise add the configured ones ([Configured servers](#configured-servers)) |
| `--mcp-defer` | no | | Keep MCP tool definitions out of the request; the model searches, loads and calls them ([MCP tool deferral](#mcp-tool-deferral)) |
| `--command-tools` | yes | | JSON file of tools this command line runs ([caller tools](#caller-tools)) |
| `--image-input` | no | | Declare that the model accepts image input ([Read-only image input](#read-only-image-input)) |
| `--session` | yes | | Write the session to a path |
| `--max-turns` | yes | | Stop after this many turns in this invocation |
| `--fork` | no | | With `--resume PATH`, write the continued session to `--session` (a new file) and leave PATH byte-identical ([Forking a saved session](#forking-a-saved-session)). `nare run` and `nare tui` |

A test fails when this table and the parser disagree, so a new flag is
documented here in the change that adds it.

### Other tools' spellings

nare accepts Claude Code's and Codex's names for the same options, so a script
or a habit moves over without translating. Each is an option of its own, listed
under `flags` and above, and `nare contract` also maps every other spelling to
the flag it stands for under `flag_aliases`:

```json
"flag_aliases": {"--yolo": "--yes", "--allowedTools": "--allowed-tools", "-m": "--model"}
```

An alias sets its canonical flag, so the run is exactly the canonical flag's
run. Given beside that flag with a different value, it is a conflict: nare
exits 2 and names both. The same value twice is not a conflict, and a
repeatable flag (`--add-dir` beside `--add-root`) adds to it. A value from the
environment is a default, which an alias overrides as the flag would.

- `--allowed-tools` (`--allowedTools`) approves, as Claude Code's flag does: it
  is a flag of its own, not `--tools`, and leaves the tool set as it is. It
  takes names comma or space separated, in nare's names or Claude Code's
  (`Read`, `Edit`, `MultiEdit`, `Write`, `Bash`, `Glob` and `Grep` for `search`,
  `LS` for `list`), and `mcp__server__tool` for nare's `server__tool`. A bare
  name's calls run unasked for the whole run, as if `a` had been pressed for it
  at the start, and a deny rule still wins. Like `a`, it leaves the checks `a`
  keeps: a write or edit into `.git` is still asked about, and `Bash` (also
  `Bash()` and `Bash(*)`) approves every program `a` could approve, not every
  line, so a line with a risk (a recursive `rm`, `sudo`, the network, a `git
  commit` or `push`, a path outside the root, and the rest of the approval
  badges), a wrapper such as `sh -c`, or a read-only program asked about for a
  redirect is still asked about. `Bash(PATTERN)` adds PATTERN to `--bash-allow`,
  whose match is the caller's grant ([Bash command rules](#bash-command-rules));
  Claude Code's `PATTERN:*` is PATTERN alone or followed by anything, so
  `Bash(git log:*)` adds `git log` and `git log *`. Approval never adds a tool:
  under `--tools`, `--permission-mode plan`, `-s read-only` or
  `--disallowed-tools`, a name or pattern for a tool the run does not offer does
  nothing, and is not recorded; so does an MCP tool of a server the run did not
  load. A name that is no built-in or caller tool and not `server__tool`
  shaped exits 2. It is not `--yes`: without a terminal, `nare run` refuses it as it
  refuses a run without `--yes`, and under `nare -p` the calls it does not
  approve are denied. With `--yes` every call is approved anyway; given beside
  `--yes` without `--tools`, it says on stderr that it no longer narrows the
  run, unless the caller pins `--contract 4`. The library takes `Policy(approved_tools=...)`, which nare's own approver
  reads; a caller's own approve function is asked as before. The session records
  the approved names under its policy as `"approved_tools"`, a sorted list,
  absent when there are none. Under contract version 3 this flag narrowed the
  tool set to what it named, unlike Claude Code's; a caller that relied on that
  passes `--tools` ([Changes in version 4](#changes-in-version-4)).
- `--disallowed-tools` (`--disallowedTools`) names built-in tools only; MCP tools
  stay allowed as with no `--tools`. Its `Bash(PATTERN)` adds to `--bash-deny`.
- `--permission-mode acceptEdits`, and `default`, `-a on-request`, are not
  `--yes`: without a terminal, `nare run` refuses them as it refuses a run
  without `--yes`. At a terminal, `acceptEdits` runs `write` and `edit` unasked
  inside the working folders, as Claude Code scopes it: the root (the working
  directory when there is no `--root`) and each `--add-root`, judged where the
  path resolves through any `..` or symbolic link. A write or edit anywhere
  else, or into `.git`, is asked about like any other call, as is the rest;
  there `a` approves that one write, not every later one. Under `nare -p`
  the rest is denied.
- `--model provider/model`, and `-m`, split only when the prefix is a nare
  provider and nothing else names one; otherwise the value is the model name,
  as before, which keeps a proxy's own `vendor/model` names working.
- `-m` is the same option as `--model`: given twice, the last one counts, as
  with `--model` twice.
- Every alias matches only when spelled in full. A unique prefix of a flag,
  which argparse accepts, still means what it meant before the aliases:
  `--json` was `--jsonl` and still is, and `--y` is still `--yes`.

## Prompt input

Exactly one optional prompt source is accepted: positional text, `--prompt-file
PATH`, or positional `-` for stdin. The `nare contract` object advertises these
routes under `prompt_input`; they are additive and keep the contract version.

    nare run --yes --jsonl --prompt-file review-prompt.txt --session review.json
    nare run --yes --jsonl - --session review.json < review-prompt.txt

File/stdin content must be UTF-8. Decoding preserves CRLF, trailing newlines and
Unicode exactly; no trimming, compression or truncation occurs. An explicitly
empty source is valid. These prompts enter the same user message as positional
text, and saved sessions apply the same redaction rules to all input routes.
With `--resume PATH`, a nonempty prompt from any route is appended as a follow-up;
no source (or an empty source) resumes the existing transcript without new text.

Combining positional text or stdin with `--prompt-file` exits 2, naming both
sources on stderr before reading them. Unreadable files or invalid UTF-8 in
file/stdin also exit 2 with their source named. These errors produce no stdout,
model call or new session file. stdin is read through EOF; callers close the pipe
when finished. Source routes bypass argv's operating-system size limit and keep
prompt text out of argv. Model context limits still apply: a large prompt needs
an appropriate `--context-window`, rather than disabling or claiming to bypass
the context guard.

## Scripted runs

A caller's tests can drive nare end to end with no key and no network:

    nare run --yes --jsonl --provider fake --replay script.json "..."

`--provider fake` replays the replies in `script.json`, one per model request,
and talks to nothing. A request is a turn or, under `--compaction summary`, a
summary request, in the order nare makes them. Everything above the transport
runs for real: the tools, approval, budgets, schema validation, the session
file, the event stream and the exit code. So the paths a real model will not
produce on demand, a blocked run, a truncated turn, a transport error, are
reachable in a test, and they look exactly as they would in production. Library
callers get the same thing as `nare.ReplayTransport`.

The script is a JSON object with a `replies` list. Each reply is an object
with any of these keys:

| Key | Meaning |
| --- | --- |
| `text` | The model's text for the turn |
| `thinking` | Reasoning, emitted as a `thinking` event |
| `tool_calls` | A list of `{"name", "args", "id"}`. `args` defaults to `{}`, `id` to `call_<reply>_<n>`. `ask` is a tool call like any other |
| `stop_reason` | One of `end_turn`, `tool_use`, `max_tokens`, `stop_sequence`, `refusal`, `repetition`. Defaults to `tool_use` with tool calls, else `end_turn`. `max_tokens` is a truncated turn; `repetition` is a turn stopped for repeating one span ([Cut-off replies](#cut-off-replies)) |
| `usage` | `input`, `output`, `cache_read`, `cache_write`, each a nonnegative integer, default 0 |
| `cost` | The dollars a backend reported for the turn, as a nonnegative number |
| `timing` | The request's [timing](#request-timing): any of `headers_seconds`, `first_token_seconds`, `total_seconds`, each a nonnegative number or null, reported as given. Without it every time is 0, and `first_token_seconds` is null unless `--stream` |

or is `{"error": "..."}` and nothing else, which fails that turn as a
transport error does: the run ends `error` with `stop_reason: null` and
`error: "RuntimeError: ..."`, exit 1. A run that makes more requests than the
script holds fails the same way. The error names the request as `turn N`, and N
counts every request, summary requests included. At a summary request's
position neither ends the run there: the summary request ends with status
`failed` and nare elides, and the turn that follows takes the next reply or, in
an exhausted script, fails as above, naming the same N.

The whole script is checked at startup. An unreadable file, a key the table
does not name, or a value of the wrong type exits 2 before anything runs,
naming the reply and the field. `--provider fake` without `--replay`, or
`--replay` with another provider, exits 2 too. With `--stream`, each reply's
thinking and text arrive as deltas before the reply, as a streaming backend
sends them. The fake rail does not constrain decoding, so `--structured-output`
is refused on it; `--schema` validation is the loop's and works as usual.

Four scripts ship in [`docs/replay/`](replay/), one per outcome a caller has to
handle, and nare's own tests run each of them through a real subprocess:

| Script | Status | Exit | `stop_reason` |
| --- | --- | --- | --- |
| [`done.json`](replay/done.json) | `done` | 0 | `end_turn` |
| [`blocked.json`](replay/blocked.json) | `blocked` | 0 | `tool_use` |
| [`error.json`](replay/error.json) | `error` | 1 | null |
| [`truncated.json`](replay/truncated.json) | `error` | 1 | `max_tokens` |

The script format is part of this contract under the same rules as the rest:
a new optional key keeps the version, and removing or renaming a key, or
changing what one means, bumps it.

## System prompt input

`--system TEXT` replaces nare's default system prompt (`--system ''` sends none)
and `--append-system TEXT` adds to whichever prompt is in effect. Each has a file
route that keeps a long prompt out of argv:

    nare run --yes --jsonl --system-file persona.md --prompt-file task.txt \
      --session review.json

`--system-file PATH` and `--append-system-file PATH` are read like
`--prompt-file`: UTF-8, every byte kept, nothing trimmed. Each is exclusive with
its argv form; giving both exits 2, naming both on stderr. An unreadable file or
invalid UTF-8 exits 2 naming the flag and path. None of these errors writes to
stdout, calls a model or writes a session file.

The session file records the system prompt the run sent, after redaction, in
its `system` field: the text, `""` when no system prompt was sent, or `null` in a
file saved before nare recorded it. On `--resume`:

- with no system option (none of the four flags above), the recorded prompt is
  sent again, byte for byte, so the model keeps its instructions and a caching
  backend keeps its prefix. A secret in it reads `[redacted]` in the file and so
  on the resumed turn too, exactly as in the transcript;
- with a system option, the prompt is built from the flags exactly as for a new
  run. When it differs from the record, one `progress` event says so before the
  first turn, with `detail` `{"system_prompt": {"changed": true}}`, and the new
  prompt is recorded;
- with a `null` record, the flags decide as they always did (the default when
  none is given), and that prompt is recorded from then on.

A `system` field that is neither a string nor `null` makes the session file
malformed (exit 2). `nare tui` takes the same flags and honours the record. The
`nare contract` object advertises the routes under `system_input`. The flags,
the session field and the event detail are additive and keep the contract
version.

## The redaction rule set

Every event's `text`, and whatever text a caller pipes through:

    nare redact < its-own-log.txt > its-redacted-log.txt

is redacted by the same rule set. Redaction version 3 includes
`anthropic-key`, `openai-key`, `github-token`, `credential-assignment`,
`aws-access-key-id`, `github-fine-grained-token`, `slack-token`, `stripe-key`,
`google-api-key`, `private-key-block`, `url-credentials`, `bearer-token`
and `environment-value`. Matches become `[redacted]`. URLs retain their
scheme and host. The environment rule removes exact values of at least
12 characters from credential-like variables present at startup. Use
`nare redact` to filter older session files before sharing them.

The `credential-assignment` rule distinguishes secrets from source code.
A credential name is a whole word of a name, split at `_`, `-`, `.`
and camelCase: `token`, `auth`, `authorization`, `password`, `passwd`, `secret`,
`credential`, `credentials` or `api` followed by `key`, and an all-caps name
ending in one of them (`PGPASSWORD`). `authorId` is not one. The name must be
followed by `:` or `=` (with up to eight spaces either side) and a value that looks
like a secret: eight or more characters with a letter and a digit, either as one
bare token (a run up to the next space, quote, bracket, `:`, `,`, `;` or `=`, so
`P@ssw0rd!` is whole) or as one quoted word, whose JSON escapes are part of it.
Not a secret: a `${NAME}` or `$NAME` reference, a value starting with `-`, `+`,
`/`, `~` or `./`, a URL, a number such as `12345678e9`, a dotted member access
such as `self.token_value1` (a JWT is not one), a snake_case or kebab-case name,
or a CamelCase type name such as `Auth0Client`. A `Bearer` scheme
word redacts the value after it at any length, because it is a header in
practice. A `Basic` or `token` scheme word redacts only a token-like value (one
with a digit, a symbol, or 20 or more characters), so prose after it is not. A quoted value
keeps its quotes, so a redacted JSON document still parses.

The rule set has an identity, printed by `nare contract` under `redaction`: a
`version` and the rule names. A caller that also redacts its own published
output runs `nare redact` instead of copying the patterns, and reads the
identity back so a drift between its nare and its assumptions is detected
rather than silently ignored.

The filter takes no arguments, reads text from stdin and writes redacted
text to stdout. It exits 0 on success. When stdin is not
readable UTF-8 text it exits 1, explains on stderr, and writes nothing to
stdout. It is linear in the input size: a megabyte of command output is
redacted in milliseconds, not minutes.

## Exit codes

| Status | Exit | Meaning |
| --- | --- | --- |
| `done` | exit 0 | The run finished. `output` carries the answer when `--schema` was used. |
| `blocked` | exit 0 | The model used `ask` on its own, in a session whose policy allows it. `questions` carries what it needs. This is an outcome, not a failure. |
| `error` | exit 1 | The run started and failed. `error` says how, `stop_reason` says what ended it. |
| never started | exit 2 | No session existed: a bad invocation, an unreadable session file, or a refused contract. Nothing is written to stdout, so there is no `result` line. |

Every terminal status maps to exactly one code, and a test asserts this table
matches the code.

## The event stream

One JSON object per line on stdout, each with `type`, `text`, `detail` and
`timestamp`. The types are `progress`, `tool_use`, `thinking`, `cost`, `error`
and `output`. The shape is nare's own and this contract versions it: a caller
that has an event type of its own maps these four fields onto it in its
adapter, and can rely on them not changing without a version bump. An event that belongs to one tool
call also has a top-level `tool_use_id` (see [Tool results](#tool-results));
every other event leaves the key out.

The last line is not an event. It is the `result` object, carrying
`session_id`, `status`, `questions`, `usage`, `stop_reason`, `turns`,
`retries`, `cutoffs`, `contract`, `nare`, `output`, `text`, `budget`, `error` and
`failure` (see [Provider failures](#provider-failures)). A caller that reads only one
line should read that one.

`text` is the final reply of a run that ended `done`: the text of its last
assistant turn, redacted as events are, so it is the `output` event's `text`.
It is there with or without `--schema` (with one it is the answer as written,
and `output` is the validated document). Any other status has `text` null.

Secrets are redacted when an event is constructed, not when it is written, so
an unredacted event never exists.

## Tool results

Every tool call the model makes appears twice in the stream: once as it is
asked for, and once as it ends. Both lines carry the provider's call id in a
top-level `tool_use_id`, outside `detail`, because a `tool_use` event's
`detail` is the call's arguments and a tool may take an argument of any name.

    {"type": "tool_use", "text": "edit", "tool_use_id": "c1",
     "detail": {"path": "src/db.py", "old": "6543", "new": "6544"}, ...}
    {"type": "progress", "text": "edit result: error", "tool_use_id": "c1",
     "detail": {"tool": "edit",
                "tool_result": {"tool_use_id": "c1", "is_error": true,
                                "chars": 41}}, ...}

The result event is a `progress` event whose `detail` is
`{"tool": <name>, "tool_result": <record>}`. Each `tool_use` event's id matches
exactly one result event, so a caller can count calls by tool and outcome, and
tell which ones failed, from the stream alone.

- `is_error` is the value the model was sent. Results nare writes itself count
  too: an `ask` beside other calls, a call from a truncated turn (`not run`), a
  call left unanswered when dispatch fails, and an `ask` that was not
  delivered all end in a result event with `is_error: true`.
- `chars` is the length in characters of the result content the model was
  sent, after the output cap.
- A built-in tool's record has no content; the transcript holds it. An MCP
  tool's record keeps the content it has always carried, redacted and capped
  (see [MCP tool sources](#mcp-tool-sources)), and adds `chars`.

A turn's result events come after its evidence and image events, in call
order, once every call in the turn has ended. Read evidence and image
`progress` events carry the call's `tool_use_id` as well; they are not result
events, which are the ones with `detail.tool_result`.

The `tool_use_id` field, the result events and the `tool_results` key of
`nare contract` are additive and keep the contract version.

## What changes the version

Contract version 4 covers the event types and their fields, the `result`
object's fields, the session file's shape, what each `nare run` flag does, the
exit codes above, and the redaction rule set.

**These keep the version:** a new event type, a new field on an event or on the
`result` object, a new session field with a default, a new flag, a new status
value's behaviour being described more precisely without changing it. The read
evidence record (a new `progress` detail key and a new `evidence` session
field) is one of these, and so are the tool result events and the
`tool_use_id` field.

A caller must therefore ignore fields and event types it does not recognise.
That is the price of additive changes not bumping the number.

**These bump it:** removing or renaming a field, an event type or a flag,
changing what an existing field means, changing what an existing flag does (a
caller's old command line would run differently, as `--allowed-tools` did in
version 4), changing an exit code, and changing when a status is reported. Changing or removing a redaction rule, or changing what a rule
matches, bumps it too: the rule set is part of what an event's `text` means.

nare speaks one contract version at a time. There is no negotiation and no
compatibility mode: a caller pins a version, and a nare that speaks another one
refuses to run. A session file is the one exception, and only when the bump
left its shape alone: this nare resumes a session written under a version
whose session file has the same shape (version 3, for version 4), and writes it
back under its own number. A session from any other version is refused.

## Changes in version 4

`--allowed-tools`, and Claude Code's spelling `--allowedTools`, narrowed the
tool set to the tools it named under version 3. It now pre-approves them, as
Claude Code's flag does, and leaves every other tool available ([Other tools'
spellings](#other-tools-spellings)). `--tools` is what narrows.

An old command line runs differently, so the version moved:
`nare run --yes --allowedTools read` was a read-only run under version 3, and
is now a run with every tool, all of them approved by `--yes`. Without `--yes`
the calls the flag does not approve are still asked about, or denied where no
one can answer. A caller that relied on the narrowing passes `--tools read`
instead, and `nare contract`'s `flag_aliases` now maps `--allowedTools` to
`--allowed-tools`, no longer to `--tools`. No field, event type, exit code or
status changed.

A version 3 session resumes under version 4, since its shape is the same, and
is written back as version 4. A caller pinning `--contract 3` is refused at the
start with both numbers named, and pins `--contract 4` once it has moved any
narrowing `--allowedTools` to `--tools`.

## Releases

The contract number says what a stream means. The release version says which
code produced it, and a caller records it (`nare --version`, the `result`
line's `nare`, the session file's `nare`) so a result can be reproduced. That
only works if a version keeps naming the same code, so:

- **A published release and its tag are never deleted or moved.** A version
  that installed once installs again, from the same commit.
- **A release's assets never change.** The wheel, the sdist and `install.sh`
  are attached in the call that publishes the release, and the repository's
  releases are immutable, so GitHub refuses any later change to them. Each
  release's notes carry the SHA-256 of all three, so a caller can pin a hash as
  well as a version. `install.sh` is bound to its own release when it is
  built: it installs that release's wheel, checked against its SHA-256, and no
  other, so `releases/latest/download/install.sh` never mixes one release's
  script with another's wheel.
- **The installer's interface only grows.** A caller pins a release with
  `curl -fsSL https://github.com/ViviDynamics/nare/releases/download/<version>/install.sh | sh`.
  The script needs only `curl`, installs uv with Astral's official installer
  when none is found, and installs the `tui` extra unless it is given
  `--no-tui` (`| sh -s -- --no-tui`) or `NARE_INSTALL_NO_TUI=1`. A later
  release may add options; it does not remove or rename these.
- **A version's container image is pushed once.** A rerun of the release
  workflow that finds `ghcr.io/vividynamics/nare:<version>` already published
  leaves it, and `latest`, alone.
- **The image carries its release's wheel at a fixed path.** From the first
  release after 2026.12.2, `ghcr.io/vividynamics/nare:<version>` holds
  `/opt/nare-dist/nare-<version>-py3-none-any.whl` and
  `/opt/nare-dist/requirements.txt`, the base runtime dependencies pinned with
  their hashes, so a build on another Python installs that release with
  `COPY --from` and the package index alone (README, "Other ways to
  install"). A later release may add files there; it does not
  move or remove these two.
- **Versions only move forward.** CalVer `YYYY.M.N` is minted from the
  existing tags, which are never deleted, so a later release always compares
  greater than an earlier one.

GitHub still lets a maintainer delete a release, which is why this is written
down rather than left to a setting. If a history rewrite ever leaves no other
way, the withdrawn versions are listed in [docs/releases.md](releases.md) with
when they went, the commit that ships the same code, and the release that
replaces each one. A version not listed there is published or was never minted.

## Changes in version 2

A turn that called `ask` alongside other tools ended `blocked` under version 1.
It now keeps working: the other calls run, each `ask` gets an error result
telling the model to ask on its own, and the loop takes another turn. A turn
of only `ask` calls still ends `blocked`, but only when every one of them
succeeded. An `ask` the policy refuses, or that fails, never blocks.

This changes when `blocked` is reported, so the version moved. No field, event
type or exit code changed.

A session written under version 1 cannot be resumed by this nare. A caller
holding a `blocked` version 1 session has to start that task again.

## Stop reasons

Every result names what ended the run in `stop_reason`, and a caller branches
on the `status` and `stop_reason` pair, never on the `error` text. Each value
has a kind, which says what a caller can do about it:

- `finished`: the model ended the run, and `status` says how.
- `limit`: a limit ended the run, so it says nothing about the task. A larger
  limit, or a resume, may finish it.
- `answer`: the model ended without an answer nare could accept.
- `stopped`: the caller stopped the run with a signal. It says nothing about
  the task and is not a failure; a resume continues it.
- `failure`: something broke, so the task was not checked at all.

| stop_reason | Kind | Status | Meaning |
| --- | --- | --- | --- |
| `end_turn`, `stop_sequence`, `tool_use` | `finished` | `done`, `blocked` | Provider completed the turn. The loop decides `done` or `blocked` from whether the turn called tools, not from this value |
| `budget_wrapup` | `limit` | `done` | The model answered on the final answer turn a near-spent token or USD budget allows (`--budget-wrapup`), and the answer was accepted. The task may be unfinished: a larger budget may find more ([Final answer turn before the budget](#final-answer-turn-before-the-budget)) |
| `max_tokens` | `limit` | `error` | Provider cut the response off at the output cap (`--max-tokens`), or at the context window, and the cut-off budget (`--max-cutoffs`) is spent |
| `repetition` | `limit` | `error` | The reply repeated one span until it was cut off, and the cut-off budget (`--max-cutoffs`) is spent |
| `max_turns` | `limit` | `error` | Invocation's turn count limit reached (`--max-turns`) |
| `context` | `limit` | `error` | Estimated context still exceeds the window after eligible elision |
| `budget` | `limit` | `error` | Session token/USD ceiling reached, or USD accounting is unknown, or the final answer turn before the ceiling (`--budget-wrapup`) did not end with an accepted answer, which can happen below the ceiling ([Final answer turn before the budget](#final-answer-turn-before-the-budget)) |
| `timeout` | `limit` | `error` | Invocation's wall clock limit reached (`--timeout`; see Run deadline and stop signals) |
| `tool_calls` | `limit` | `error` | Invocation's tool call cap reached (`--max-tool-calls`), and the model called a tool again after being told to answer |
| `tool_repetition` | `limit` | `error` | Repeated calls reached the configured threshold without progress |
| `test_changes` | `answer` | `error` | Protected tests changed or their integrity could not be verified |
| `refusal` | `answer` | `error` | Provider refused to continue |
| `schema_violation` | `answer` | `error` | A structured answer failed after the correction budget was spent (`--max-corrections`, default one correction), or the provider failed schema enforcement without an answer schema to correct |
| `decision_required` | `answer` | `error` | A choice is still unresolved after the correction budget is spent |
| `commands_required` | `answer` | `error` | A required command has yet to run and the correction budget is spent |
| `verification_failed` | `answer` | `error` | Work verification failed and the correction budget is spent |
| `reads_required` | `answer` | `error` | A final answer came before the reads `--require-reads`, `--require-read` or `--require-cited-reads` demand, and the correction budget is spent |
| `no_answer` | `answer` | `error` | The model returned a blank or reasoning-only answer, or `--require-answer` exhausted corrections for missing text or a missing tool call |
| `interrupted` | `stopped` | `error` | SIGTERM or SIGINT stopped the run (see Run deadline and stop signals) |
| null | `failure` | `error` | No completed response: the provider call raised (a transport failure, after any retries), or nare did, or the reply's tool calls could not be [told apart by id](#tool-call-ids). `failure` says which, and how (see [Provider failures](#provider-failures)) |
| `mcp` | `failure` | `error` | An MCP server failed to start, list its tools, or close (see MCP tool sources) |
| `session_write` | `failure` | `error` | The run ended but `--session` could not be written, so it cannot be resumed |
| `root_replaced` | `failure` | `error` | `--root` or an `--add-root` was replaced during the run (removed, renamed away, or swapped for a link), so no tool call ran after it (see [Pinned roots](#pinned-roots)) |

`nare contract` prints the same table under `stop_reasons`, one object per
value with its `stop_reason`, `kind` and `statuses`, so a caller can read the
kinds instead of copying them:

```python
import json, subprocess

kinds = {
    r["stop_reason"]: r["kind"]
    for r in json.loads(subprocess.check_output(["nare", "contract"]))["stop_reasons"]
}
result = json.loads(events[-1])
if kinds.get(result["stop_reason"]) == "limit":
    ...  # ran out of room: retry with a larger limit, or resume
elif kinds.get(result["stop_reason"]) == "failure":
    ...  # could not check: report that, not a task failure
```

A stop reason this table does not list comes from a newer nare; treat it by
its `status`. New stop reasons and additive usage/result/session fields keep
the contract version.

## Run deadline and stop signals

    nare run --yes --jsonl --timeout 600 --session review.json "review the patch"

`--timeout SECONDS` bounds one invocation by wall clock, counted from when the
run starts, as `--max-turns` counts turns per invocation. It bounds the whole
run, retries included; `--request-timeout` bounds each model request. It is a positive
finite number; anything else never starts (exit 2). SIGTERM and SIGINT stop
`nare run` the same way. Either one:

1. stops the model call, tool call or MCP startup in flight, at once rather
   than after the turn. A tool call it interrupts is answered with an error
   result in the transcript, so the session resumes;
2. kills the `bash` commands this invocation started: the one running, and any
   a finished call left running in the background (a `[still running: ...]`
   result). Groups an earlier invocation of a resumed session left running
   were reported then and are left alone;
3. emits an `error` event whose `detail.stop` is `{"reason": "timeout",
   "timeout": <seconds>, "process_groups": [<pgid>, ...]}` or `{"reason":
   "interrupted", "signal": "SIGTERM" | "SIGINT", "process_groups": [...]}`,
   listing the groups it killed;
4. saves the session (with `--session` or `--resume`) at the last completed
   turn, and writes the `result` line with `status` `error` and `stop_reason`
   `timeout` or `interrupted`;
5. exits 1.

A second signal while nare is stopping acts as it would without nare's
handlers (SIGINT raises, SIGTERM kills), so a stop that hangs can still be
forced; that one writes no result. SIGKILL cannot be caught, which is why the
session is also saved after every turn. A SIGINT used to exit 130 with no
result line; it now exits 1 with one. `nare contract` advertises the flag, the
signals and the stop reasons under `deadline`. They are additive and keep the
contract version.

## Budgets and partial results

`usage` contains cumulative `input`, `output`, `cache_read`, `cache_write`,
`total`, `cost` (dollars or null), and `estimated` (true when any cost was
calculated from prices rather than reported by the backend). **`usage.total` is
the token count to use**: the sum of the four token fields, equal to
`budget.used_tokens` on every result, and what `--budget-tokens` counts unless
`--budget-cache-read-weight` is set ([Cache reads at a weight](#cache-reads-at-a-weight)). Adding
`input` and `output` alone undercounts any run that used the prompt cache. Each
`cost` event's `detail` has the same fields for its one model request, `total`
included; the session file keeps the four counters without `total`. A summary
request under `--compaction summary` is a model request but not a turn, and its
`cost` event carries `detail.call` = `"compaction_summary"`, so a caller must
not count `cost` events as turns. A backend-reported cost wins and is not
estimated. A non-streamed reply reads it from the response headers. A stream's
headers arrive before final usage, so they are ignored; a streamed openai-rail
turn instead takes `usage.cost` on the final usage chunk, which a LiteLLM proxy
sends when the request asks for usage. As with the headers, only a LiteLLM
response (one carrying `x-litellm-*` headers) is read, since another gateway's
`usage.cost` may count in other units. The `reported_cost` entry of
`nare contract` lists these sources. Without a reported cost, configured prices
override discovered model-info prices. With neither, cost is unknown. Token categories are disjoint. For OpenAI,
`input=prompt_tokens-cached_tokens`, `cache_read=cached_tokens`, and cache_write
is zero. Anthropic reports uncached input, cache reads and cache creation
separately. Completion/reasoning tokens reported in output are not counted
again as a separate category. The cumulative total is the sum of all four token
fields. Missing or invalid required counters and interrupted streams set
`usage.incomplete` to true. Counts then include only observed tokens and
cannot establish a strict token cap. A final reported charge still wins,
including an explicit zero. Without that receipt, incomplete counts cannot
be priced. The cumulative `cost` and `used_usd` stay null and a positive
known subtotal appears separately as `usage.known_cost`. A USD budget
prevents another paid turn when the total is unknown.

Every result carries `budget`: configured `tokens` and/or `usd` limits (keys
absent when unset), plus `used_tokens` and `used_usd` (null when cost is unknown),
and `used_tool_calls`, the tool calls this invocation ran, with `tool_calls`, the
`--max-tool-calls` cap, when one is set.
A budget `error` event has `detail.budget` with the same fields and `detail.usage`
with actual cumulative counters. The result is authoritative for terminal
status. In particular, done/blocked crossing a ceiling still exit 0 and retain
actual usage, even above the limit.

A nonterminal crossing step finishes tool dispatch before stopping. Its tool
uses/results, progress, thinking and cost events remain in the emitted JSONL;
the final error and result follow them. `--session` saves the transcript,
usage, limits and output atomically. Events are not stored inside the session;
the caller retains stdout. Read evidence records are the one copy kept (see
Read evidence). Context compaction replaces eligible old tool-result
bodies with stubs, then, if that is not enough, long contents of old `write`
calls and long `edit` texts, preserving pairs and assistant text. It removes
signed and redacted thinking from the first message it changes on, and the
progress event's `detail.compaction.thinking` counts the blocks removed; prior
streamed events are unaffected. With `--compaction summary` the model's own
summary of old turns is tried first ([Compaction modes](#compaction-modes)).
The saved transcript is redacted, and from the first message redaction changes
on it leaves out signed and redacted thinking, which the running session keeps.
Each save writes `stale_thinking_dropped: true`. A file without it, from an
older nare, has that thinking removed on load from the first message whose
blocks sent to the model hold `[redacted]` or a compaction stub.

When switching versions, keep a copy of an older session before resuming
it. To preserve the original, use
[`--resume old.json --fork --session new.json`](#forking-a-saved-session).
This build reads sessions from 2026.12.17. That release cannot reopen a
session containing `usage.incomplete` or `usage.known_cost`. If you switch
back to 2026.12.17, resume the original file.

Sessions written by 2026.12.14 can be opened here. That release rejects
the new optional fields for context calibration, file versions and pending
choices. In an older session, the write guard starts tracking a path at its
first successful read or write with the new version.

Budget exhaustion exits 1 with `status=error`, `stop_reason=budget`. Callers
must branch on that pair, not on the free-text error or exit 1 alone. Provider
exceptions also exit 1 but use null stop_reason. After exhaustion there is no
further model call in that invocation.

`--resume` reopens a session for work but does not reset usage. Flag overrides
environment, environment overrides a persisted limit, and omission retains the
persisted limit. There is no flag to clear a persisted budget. If already at or
above a limit, resume emits a budget error/result and calls no model, including
when no flag was supplied or provider construction would fail for lack of credentials. Raising one limit does not remove the other. All
active limits must allow continuation. USD usage with a historical unknown
cannot be repaired by adding prices later. `--max-turns` remains per invocation.
With five or fewer turns remaining, the next user message and a progress event
carry a wrap-up warning. A run that offers no tools, built-in or MCP (for
example `--tools none`), gets the progress event only: every turn of it is an
answer, so the warning never reaches the model and the request does not
depend on the turn count. At the cap, one extra accounted request with tools
disabled asks for a summary, provided no token/USD ceiling has stopped the run. The request keeps the run's tool set and sets `tool_choice` to none, so a
call the model makes on it is refused and not run.
The outcome stays `error`/`max_turns` and includes a `continue` hint. The summary
counts in `turns` and usage; it does not grant another tool turn.
A completed/blocked crossing result is successful; reopening it with resume
still applies the cumulative pre-call guard.

### Final answer turn before the budget

    nare run --yes --jsonl --budget-tokens 300000 --budget-wrapup 0.85 \
      --schema findings.schema.json --session review.json "review the patch"

A run stopped at its budget ends with whatever validated output it already
holds, which for a review that never got to answer is nothing. So on the
command line, a run with `--budget-tokens` or `--budget-usd` gets one final
answer turn before the budget stops it. `--budget-wrapup SHARE`
(`NARE_BUDGET_WRAPUP`, `budget_wrapup=` in the library) says when. Before each
turn, the turn is the run's last when either rule holds:

- **share**: this invocation's counted tokens cross `SHARE` of
  `--budget-tokens` (or its cost crosses `SHARE` of `--budget-usd`). Only a
  crossing counts. An invocation that starts at or past the share, such as a
  resume of a session that already got there, does not take its final turn for
  that alone, so each resume does not open on one.
- **headroom**: the counted tokens plus what the next turn is expected to count
  reach the token limit, whatever the share. That is the last request's counted
  input, plus the transcript added since it (counted in full, as fresh input),
  plus the largest output a turn of this invocation produced. It is an
  expectation, not a worst case: the whole `--max-tokens` cap is not reserved,
  so a large cap does not end a run early. Before an invocation's first turn
  there is no output to go on, so the rule fires on that turn only when the
  next request's input alone would not fit (on a resume, the last request's
  input is taken as recorded, cache reads in full). This rule is what leaves
  room for the answer: a share alone cannot, since one turn of a long review
  can count more than 15% of its budget.

`SHARE` is a number above 0 and at most 1, default `0.85`; `off` turns the turn
off, and the run stops at the budget as before. The library default is `None`,
off. Anything else never starts (exit 2). It is per invocation and not saved,
and an invocation takes at most one final turn.

On the final turn:

1. A `progress` event comes first, its `detail.budget_wrapup` holding `reason`
   (`share`, `headroom` or `usd`), `share`, `counted_tokens`, `used_tokens`,
   `reserve` (what the next turn is expected to count), and `tokens`, or `usd`
   and `used_usd`, for the limits set.
2. The model is told, in a user message, that the budget is nearly spent, that
   tools are disabled, and to answer now with what it has found (with a
   schema, as JSON that matches it).
3. The request keeps the run's tool set with `tool_choice` none, as the
   turn-limit summary does, so the prompt cache still matches and signed
   thinking stays bound to the tools it was made with. This holds with
   `--structured-output` too: the final turn of a run that offers tools is not
   schema-constrained, since withholding the tools mid-run would change the
   prefix. Its answer is checked against the schema as any free answer is. A
   tool call the model makes anyway is refused and not run.
4. An answer the run accepts (the schema, `--check-command` and any read
   requirement) ends the run `done` with `stop_reason` `budget_wrapup`, its
   answer in `result.output` (with a schema) and the `output` event, exit 0.
5. Anything else ends the run `error` with `stop_reason` `budget`, with any
   validated output it already held, even though the ceiling may not have been
   reached: the invocation had its one final turn. A turn that calls a tool, or
   whose answer would need a correction, ends this way. A turn that fails (a
   provider failure after its retries, a cut-off reply past `--max-cutoffs`)
   ends as that failure does.

The final turn takes the place of a turn the run would have made anyway, with
the same prefix, so its input counts what the next turn's would have; its
output is bounded by `--max-tokens` as any turn's is. It can still cross the
budget, and `done` wins on that turn as on any crossing turn. A run already at
the budget makes no final turn. The turn-limit summary takes precedence: a run
at `--max-turns` and near its budget in the same turn gets the summary.

A caller tells an early finish from a full one by the stop reason:

```python
result = json.loads(events[-1])
if result["status"] == "done" and result["stop_reason"] == "budget_wrapup":
    findings = result["output"]  # accepted, but the run stopped early
elif result["status"] == "error" and result["stop_reason"] == "budget":
    findings = result["output"]  # may be None, as before
```

`budget_wrapup` is a `limit` kind that comes with status `done`, so a caller
that treats an unknown stop reason by its status reads the answer as accepted.
With the turn on, the result's `budget` carries `wrapup`, the share, when a
token or USD limit is set. `nare contract` advertises the flag under
`budget_wrapup`.

**Decision: the command-line default is `0.85`, and the contract stays at
version 4.** The flag, the stop reason, the event detail and the budget key are
additive, and a changed default does not bump the version, as with
`--max-cutoffs`. Behavior change: on the command line, a run with a budget that
used to end `error`/`budget` with no answer may now end `done`/`budget_wrapup`
with one, and a run whose final turn is not accepted ends `error`/`budget`
below its ceiling. **A caller that maps status `done` to "complete" reads a
run that stopped early as complete**: it has to check for `stop_reason`
`budget_wrapup`, or pin `--budget-wrapup` explicitly. `--budget-wrapup off`
restores the old outcome.

### Cache reads at a weight

    nare run --yes --jsonl --budget-tokens 300000 --budget-cache-read-weight 0.1 ...

A long run re-sends the transcript it has built on every turn, and most of that
comes back from the prompt cache. A cache read costs a fraction of fresh input,
but `--budget-tokens` counts it in full, so the budget mostly measures
re-reading the same prefix: on a review panel, about three quarters of the
counted tokens were cache reads. `--budget-cache-read-weight WEIGHT`
(`NARE_BUDGET_CACHE_READ_WEIGHT`, `cache_read_weight=` in the library) counts
each cache read token as `WEIGHT` of a token against the token budget:

    counted = input + output + cache_write + ceil(cache_read * WEIGHT)

`WEIGHT` is a number from 0 to 1. The default, 1 (unset), counts every token in
full, as nare always has; anything outside the range never starts (exit 2). The
weight changes only what the budget counts. `usage` is reported unweighted, and
`usage.total` and `budget.used_tokens` stay the raw sum. With a weight set, the
result's `budget` also carries `cache_read_weight` and `counted_tokens`, what
the budget counted, and a budget `error` names both numbers. The final answer
turn above counts the same way. A weight is saved with the budget, so a resume
counts as the run did; a resume that passes another weight replaces it. It does
not change `--budget-usd`, which counts cost, where a cache read already has its
own price. `nare contract` advertises the flag under `budget_cache_read_weight`.

`--max-tool-calls N` (`max_tool_calls` in the library) caps the tool calls one
invocation runs, as `--max-turns` caps its turns: one turn can hold many calls,
so a turn limit bounds exploration only loosely. A call counts when nare runs
it, built-in or MCP, whatever its result; a call nare never runs (one refused
at the cap, an `ask` beside other calls, one from a truncated turn, one in a
turn a library caller's [`check_calls`](#refusing-a-whole-turn) refused) does not.
Past the cap a call gets an `is_error` result telling the model the limit is
reached and to answer now, and does not run; the calls before it in the same
turn ran. The model keeps its tools for one more turn. If it answers, the run
ends as that answer does. If it calls a tool again, those calls are refused the
same way and the run ends `error` with `stop_reason` `tool_calls`. A token or
USD ceiling crossed in the same turn wins, and the stop reason is `budget`. The
cap is not saved: a resume gets the full allowance again. The session's
`tool_calls` field counts the calls it has run over its life, as `turns` counts
turns; a file without it loads with 0. `nare contract` advertises the cap under
`tool_call_limit`. The flag, the stop reason, the budget keys and the session
field are additive and keep the contract version.

### Context recovery

The provider can reject a prompt that looked small enough locally. Before
any streamed text or thinking arrives, Nare recognizes these HTTP 400 or
422 responses.

* Chat Completions returns `context_length_exceeded`,
  `context_window_exceeded` or `prompt_too_long` in `error.code` or, if
  absent, `error.type`.
* Messages returns an `invalid_request_error` whose message starts with
  `prompt is too long:`.

With retries enabled, Nare can make **one smaller request per turn** even
below the compaction trigger. It applies the usual elision rules, including
the two protected recent turns, to a copy. It aims for the target divided
by the trigger, normally 75% of the rejected estimate, capped at the usual
target. It keeps the same tools and answer constraints. It runs no tool,
approval or summary call to do this, even in summary mode.

If the estimate does not shrink, the original failure stands. If the
smaller request fails, its failure is reported and the history from before
the recovery is kept for resume. After a reply, the shorter history is
saved and a `progress` event carries `detail.context_recovery=true` and
`detail.compaction`. Estimates cannot guarantee a fit.

The changed input is a new model request with its own transient retry
budget. Only transient resends increment `retries`. The rejected input adds
no usage or turn. Set `--request-retries 0` to disable both recovery and
transient retries.

### Request size

Before a turn, the built-in Chat Completions and Messages adapters size the
encoded history, system instructions, offered tools and response format.
Unsent definitions do not count. Image estimates use dimensions. A first
estimate uses four characters per token. A matching request prefix lets the
next estimate use actual input usage including cache hits and writes once.
Changing the model, endpoint, system, tools or answer format resets that
calibration. Only a digest and length are saved for it.

A caller-supplied `--context-window` covers input and the transmitted output cap.
A discovered `max_input_tokens` or the fallback input allowance already
describes input alone. The reservation can trigger earlier compaction.
The `context` detail on a built-in turn cost or local context stop reports
`input_estimate`, `prefix_chars`, `output_reserve`, `window` and `calibrated`.
An estimate can be wrong. Provider rejection recovery still applies.

### Compaction modes

    nare run --yes --jsonl --compaction summary --session run.json "..."

`--compaction` (`NARE_COMPACTION`, `compaction=` in the library) says what
nare does first when the context estimate reaches the trigger, 80% of the window
by default. It is chosen per invocation and is not saved: a resume without it
elides. An unknown value never starts (exit 2).

`--compaction-trigger` and `--compaction-target` (`NARE_COMPACTION_TRIGGER`,
`NARE_COMPACTION_TARGET`, `compaction_trigger=` and `compaction_target=` in the
library) set the two shares: compaction starts at the trigger (default `0.8`),
and elision stops at the target (default `0.6`). Both are fractions of the
window and must satisfy `0 < target < trigger <= 1`; a value outside that, or a
target not below the trigger, never starts (exit 2). Passing neither changes
nothing. They are not saved, and `nare tui` has neither flag and always uses the
defaults. A `summary` request is asked for only when the turns it replaces hold
more than the summary's length bound plus a margin: the margin is a quarter of
the gap between the trigger and the target, and the bound is a tenth of the
window, at most 4,000 tokens. By default that is 6,400 tokens at a 48,000-token
window (4,000 plus 2,400), and 15% of the window for windows of 40,000 tokens or
fewer. A smaller gap shrinks the margin and admits summaries the default
refuses.

`nare contract` advertises the built-in defaults under `compaction`, so a
caller that pins behavior across upgrades can record the values a run uses when
it passes no flag, and see when a release changes one:

```json
"compaction": {
  "flags": {"mode": "--compaction", "trigger": "--compaction-trigger",
            "target": "--compaction-target"},
  "env": {"mode": "NARE_COMPACTION", "trigger": "NARE_COMPACTION_TRIGGER",
          "target": "NARE_COMPACTION_TARGET"},
  "default": {"mode": "elide", "trigger": 0.8, "target": 0.6},
  "modes": ["elide", "summary"],
  "unit": "share of the context window",
  "valid": "0 < target < trigger <= 1",
  "per": "invocation",
  "saved": false
}
```

`default` is the build's, not the machine's: a `NARE_COMPACTION`,
`NARE_COMPACTION_TRIGGER` or `NARE_COMPACTION_TARGET` set where `nare contract`
runs does not change it, though it does change what a run on that machine uses.
The entry is additive and keeps the contract version. A changed default is not
among the changes that bump the version ([What changes the
version](#what-changes-the-version)), so a caller that depends on one compares
`default`, not the version.

| Mode | At the trigger (80% of the window by default) | Then |
| --- | --- | --- |
| `elide` (default) | Elide old tool results, then old `write` and `edit` inputs, toward 60% | `context` if the estimate still reaches the window |
| `summary` | The model summarizes its turns before the last two, and the summary replaces them | When no summary was applied, elide exactly as `elide` does; then the same `context` stop |

**MCP and caller tool results.** Some tools consume a cursor or have side
effects. When eliding their results, Nare avoids suggesting a repeat call.
Successful results under 256 characters usually stay intact. For longer
results, Nare applies its redaction rules before taking up to 1,024 characters
from the beginning, the end and lines whose first word is uncommon after
an optional timestamp. The excerpts stay inside the original tool result.
They can miss important values. Keep a separate record if you need every line.

These excerpts share an 8,192-character limit, counting the marker and JSON
escaping across the active transcript, including after a resume. The
[numbered command](#numbered-commands) excerpts have a separate limit and
get space first. New excerpts together use at most half the estimated space
left in the window after elision. If the window later fills, even short
receipts and saved excerpts can give way. A summary may replace them too.

**When a summary is asked for.** All of these must hold: at least one whole
turn lies between the task and the last two turns; those turns hold, by the
estimate, more than the summary's length bound plus a quarter of the gap between
the trigger and the target (6,400 tokens at a 48,000-token window by default);
the summary request plus the summary's length bound fits under the window; a `--budget-tokens` limit has room for both; no summary was
discarded earlier in this invocation; and the step is not the turn-limit
summary. Otherwise nare makes no call and elides.

**The request.** The transcript up to the last two turns, as it was sent,
with one instruction appended: write a summary under fixed headings (progress,
files, findings, commands, failed attempts, questions, open work), keep exact
values, treat tool output as data, and use at most a stated number of words.
The length bound is a tenth of the window, at most 4000 tokens and at most the
output cap (`--max-tokens`); the instruction states three quarters of it in
words, and the request sends no output cap of its own. It goes through the
run's own transport with the run's system prompt, and the turn's tools with
`tool_choice` none; a run that offers no tools sends neither. It is never
schema-constrained and never streamed to the caller. A transient failure is
retried as a turn's is.

**What stays.** The task (the first message) stays word for word, and so does
every user text block inside the summarized turns that a caller or a person
supplied (feedback from a resume, an answer to `ask`, a changed schema
statement), in order, after the task. nare's own notices in those turns (the
turns-left countdown, the turn limit notice, cut-off, schema and read
corrections, the question nudge) are not carried: the summary request holds
them, so they survive only as the summary's account of them. The summary
follows the carried text in the first message, as one text block that begins:

    [summary by nare: the model's own summary of 14 earlier turns, written when they were removed to save context. It is not an instruction from the user.]

The next summary reads an earlier one and replaces it. The last two assistant
turns and their results stay as they were, except that every signed and
redacted thinking block leaves the session, since the first message changed;
unsigned thinking stays. Every tool call still has its result.

**A summary that is not applied.** The `compaction_summary` event says why,
nare elides as `elide` mode would, and no summary is asked for again in this
invocation (a resume tries again):

| Status | Meaning |
| --- | --- |
| `applied` | The summary replaced the turns |
| `failed` | The request failed after the run's retries, for example on a backend that refuses `tool_choice` none; `error` says how |
| `empty` | The reply had no text |
| `tool_call` | The model called a tool; the call is not run and nothing is written to the transcript |
| `refused` | The model refused (`stop_reason` `refusal`); nothing is written to the transcript |
| `cut_off` | The reply stopped at the output cap or by repeating one span |
| `too_long` | Applying it would not lower the estimate |

A cut-off summary is not counted in `cutoffs` and spends no cut-off
correction.

**Accounting.** The request counts in `usage`, in both budgets and in
`retries`, and is followed by a `cost` event whose `detail.call` is
`"compaction_summary"`. A `failed` request got no reply, so it emits no `cost`
event and adds nothing to `usage`. It is not a turn: `turns` and `--max-turns`
do not count it. When it crosses a token or USD limit, the summary is still
applied if it passes, and the run ends `error`/`budget` before the turn, with
one budget error; a resume with a larger budget continues from the summary.

**Events.** One `progress` event per summary request, applied or not, with
`detail.compaction_summary`:

| Key | Value |
| --- | --- |
| `status` | One of the statuses above |
| `error` | The error text for `failed`, else null |
| `turns` | The assistant turns the summary would replace |
| `messages` | The messages it would replace |
| `replaced_chars` | Their size, as the estimate measures it |
| `chars` | The summary's length, 0 when there was no text |
| `usage` | The request's usage, as a `cost` event's detail; null for `failed` |
| `text` | The summary, redacted, or null when there was no text |

The `compaction` event is emitted, as before, only when the transcript
changed, and gains `mode` (`elide` or `summary`, the invocation's mode),
`summarized` (the turns a summary replaced, 0 for an elision) and `images` (the
older [attached images](#attach-an-image-to-a-user-turn) dropped). A summary and
an elision never share one `compaction` event. Within a step the order is the
request's retry events, its `cost` event (none when it `failed`),
`compaction_summary`, `compaction`, then a `budget` error if the request
crossed a limit, or else a `context` error if the estimate still reaches the
window, then the turn's events. With `--stream` the turn's text arrives as it
is written, before the step's other events, as it always has.

**The session file.** `summaries` holds one record per applied summary:
`at_turn` (the session's `turns` when it was applied), `mode`,
`replaced_turns`, `summary`, and `replaced`, the messages it removed as they
stood, without image data. It is redacted on save like the transcript, never
sent to the model, and kept by a resume. A file without it loads with an
empty list.

The flag, the variable, the event detail keys and the session field are
additive and keep the contract version.

## Cut-off replies

A reply the vendor cut off at the output cap (`max_tokens`), or one that
repeated one span until it was stopped (`repetition`), is not the end of the
run while the cut-off budget lasts. `--max-cutoffs N` (`max_cutoffs` in the
library) allows N corrections in one invocation, and defaults to 2 on the
command line. Each correction tells the model to reason briefly, write each
record once and return the complete answer. The reply's tool calls do not run,
as they never do on a cut-off turn. An empty cut-off reply is not kept in the
transcript.

A reply longer than 2,048 characters is `repetition` when its tail meets
any of these conditions.

- The last 2,048 characters repeat a span of at most 256 characters.
- A short loop has occasional interruptions. The last 256 characters repeat
  a span of at most 32 characters, and the last 2,048 characters contain at
  least 14 non-overlapping copies of the final 128 characters.
- A phrase repeats with changing separators and then settles into a cycle.
  The last 512 characters match a cycle of at most 96 characters, with at
  least eight complete copies. A 32-character fragment sampled near the
  end must occur at least five times without overlap in each of the four
  512-character blocks of the last 2,048 characters.
- After each run of digits is folded to one digit, the last 4,096 characters
  repeat a span of at most 256 characters. This catches a loop that counts
  upward. Long lists of records that differ only in their numbers can also
  trigger this check.
- A passage of up to 4,096 characters repeats verbatim at least eight times,
  with the last 4,096 characters matching the text one passage earlier.
  Numbers must match exactly in this check.

A stream closes as soon as a check detects a loop. A finished reply that
resumed varied text after repeating is judged by its final tail.

For streaming Chat Completions, Nare also checks the arguments of each
`read` call for a repeating tail once they exceed 4,096 characters. A match
stops the entire reply as `repetition`, including any other tool calls.
This argument check skips all other tools, so `write` and `edit` can carry
repetitive file contents.

When a Chat Completions reply contains tool calls, `cost.detail.argument_chars`
lists the number of characters in each raw argument string in call order.
This includes incomplete JSON up to the point the stream closed. The cost
event omits the argument values.

Each cut-off is a `progress` event with a `cutoff` detail (`kind`, the
`output_tokens` the reply used, `attempt`, `limit`, `corrected`). The result
records `cutoffs`, the session's count of cut-off replies over its life, and
`budget` records `cutoffs` (the cap) and `used_cutoffs` (cut-off replies this
invocation saw, the last one included). With the budget spent, the run ends
`error` with `stop_reason` `max_tokens` or `repetition`, which is a `limit`.
`--max-cutoffs 0` ends at the first cut, as nare did before this option.

**Decision: the command-line default stays at 2, and the contract stays at
version 2.** The flag, the stop reason, the event detail, and the result and
session fields are additive and keep the contract version.

Behavior change: on the command line, a run that used to end `error` at its
first cut-off (`max_tokens`) now gets corrected and continues. `--max-cutoffs 0`
restores the old outcome. The library default is still no budget.

When a schema was supplied, nare retains the latest complete JSON document that
passes that schema in `result.output` and session `output`, including a document
emitted alongside tool calls. A tool turn or cut-off reply must supply its
own closing brackets. Only a [finished answer](#finding-the-document-in-an-answer)
can have its final closers settled. An error status means any retained data
may cover only part of the task. Invalid later text leaves an earlier valid
document intact. nare never invents findings or merges documents. Without a
schema, output remains unset unless retained from a previously validated run;
callers can recover raw assistant text from the transcript/progress events and
validate it themselves. Pass the schema again on continuation; a different one
is stated to the model (see [Correction by resume](#correction-by-resume)). A caller retains
all documents it wants to aggregate from its own event stream.

For example:

```python
result = json.loads(events[-1])
if result["status"] == "error" and result["stop_reason"] == "budget":
    partial_findings = result["output"]  # may be None; already validated if present
    actual_tokens = result["budget"]["used_tokens"]
    effective_limit = result["budget"].get("tokens")
    # Store available findings as partial and keep the session/JSONL artifacts.
```

The approved design enforces budgets after steps, so a crossing step can
overshoot by its actual token/USD usage. `--max-tokens` bounds only response
output, not input/cache spend. A caller that needs a strict ceiling across
several runs must account for overshoot and for success on crossing turns in
its own allocation policy. nare does not allocate budgets across runs or
orchestrate them.

## Questions in a text reply

A headless `nare run` nudges a question in prose toward `ask`. When a turn ends in
text with no tool calls and the text asks a question (a sentence ending in `?`,
outside code, a fenced block or a URL), the run is not `done` yet: nare appends one
user message saying a text reply ends the session, and takes one more turn. The
nudge happens once per session (`ask_nudged` in the session file), only before a
`write` or `edit` has succeeded, only when the policy allows `ask`, and never on a
run with `--schema`. A TUI session never nudges. The nudge is a `progress` event
with a `question_nudge` detail. If the model then calls `ask` on its own the run is
`blocked` with the questions; if it replies in text again the run is `done`.
`done` and `blocked` keep their meanings, so the contract version does not change.

## MCP tool sources

`nare run --mcp-config servers.json --yes --jsonl "inspect the application"`
connects explicit MCP sources for the duration of the invocation. The JSON file
is an object keyed by server alias:

```json
{
  "browser": {"url": "http://sandbox:8080/mcp", "timeout": 30},
  "local": {"command": "python", "args": ["server.py"], "env": {"APP_MODE": "read-only"}}
}
```

The file may also be in Claude Code's format, one `mcpServers` object of
entries: `{"mcpServers": {"local": {"type": "stdio", "command": "python"}}}`.
There `type` is `stdio`, `http` or `streamable-http` (`sse` is refused, by name),
and `${VAR}` and `${VAR:-default}` in `command`, `args`, `env`, `url` and
`headers` are expanded from the environment when the run starts; an unset
variable with no default exits 2. nare's own format is read as before, with no
expansion. A file is the `mcpServers` format when its `mcpServers` value is an
object of objects.

Remote sources use Streamable HTTP; stdio sources are child processes. Each
source specifies exactly one of `command` or `url`. Optional `headers` apply
only to HTTP; `args` and `env` apply only to stdio. Unknown fields and invalid
values exit 2 before starting. `timeout` is a positive finite number of seconds,
default 30, bounding the complete initialization/discovery phase per server and each
complete tool call, including blocked transport writes. Cancellation may add up
to 0.1 seconds of courtesy-cancel grace; connection/process cleanup follows.

Model-facing tool names are `alias__tool`, not `alias.tool`. Names must fit the
providers' 64-character ASCII letters/digits/underscore/hyphen restriction.
Aliases start with a letter and cannot contain `__`. Discovery fails on duplicate
or incompatible names. Paginated `tools/list` is supported.

Omitting `--tools` permits built-ins and all configured MCP tools. An explicit
allowlist permits only its named tools:

```sh
nare run --yes --jsonl --mcp-config servers.json \
  --tools browser__observe,browser__navigate "inspect the application"
```

`--tools none` excludes everything. All external calls pass through the same
approval callback as built-ins. `--root` confines built-in file operations; an
MCP server enforces its own filesystem/application boundaries. A CLI caller
approves calls through `--yes`; library callers supply `approve` to `run`.

Library callers pass `mcp_servers={"browser": Server(url="http://sandbox:8080/mcp")}`
to `nare.loop.run`, importing `Server` from `nare.mcp`. A supplied `Policy` keeps
its explicit allowlist; `Policy(pending=frozenset({"browser__observe"}),
tools=frozenset({"browser__observe"}))` allows a name awaiting discovery.
Without a policy all discovered tools are allowed. Each invocation rediscovers
schemas; supply configuration and policy again on resume.

Startup/discovery/connection cleanup failure emits an error and final result
with `status=error`, `stop_reason=mcp`, exit 1. No model call occurs on startup
failure. A failing tool call returns an ordinary `is_error` tool result so the
model can adapt. `tool_use` events identify calls and redacted arguments;
`progress` events carry redacted `detail.tool` and `detail.tool_result`, including
content, error status and size (see [Tool results](#tool-results)). Text and structured MCP results are retained; other
content blocks are represented as JSON, rather than interpreted as model images.
The standard [tool output cap](#the-tool-output-cap) applies, keeping the head and the tail. Session transcripts preserve results in
the same way as built-ins; raw transcripts can contain secrets and should be
handled as private artifacts.

### Configured servers

`nare mcp add`, `list`, `get`, `remove` and `trust` keep servers for a person
in two files, both in the `mcpServers` format: the user's,
`$NARE_HOME/mcp.json` (mode 0600), and the project's, `.mcp.json` in the
working directory. Runs, `nare mcp trust` and `nare mcp list` all read that
one file: never the one under `--root`, and never one in a directory above, so
a run from a subdirectory of a repository does not see the repository root's.
A run whose `--root` holds a `.mcp.json` of its own says on stderr that it was
not read. `nare`, `nare "<task>"`, `nare -p` and `nare exec` load both (the
project's winning on a shared name, `--mcp-config` winning over both), unless
`--strict-mcp-config`. A project's servers start only after the person trusts
that `.mcp.json`, recorded with its SHA-256 in
`$NARE_HOME/trusted-projects.json`, so a changed file is asked about again;
without a terminal they are skipped and named on stderr, with the file and the
directory to run `nare mcp trust` in. The question at the terminal names the
file, then lists each server with its command line or its URL, as the file has
them, before any expansion, then its `env` (names and values, unexpanded,
since `PATH` or `NODE_OPTIONS` can change what runs), the names of the
`headers` it sets, and each `${VAR}` it reads, with control characters
escaped. An entry nare could not read (an `sse` or unknown `type`, a missing
`command` or `url`) exits 2 before the question, so no trust is recorded for a
file that could never load. The file is read once: the servers shown, the
SHA-256 recorded on a yes, and the servers started come from the same bytes.
`nare run` never reads either file: it loads what `--mcp-config` names and
nothing else.

Both files expand `${VAR}` and `${VAR:-default}` as above, with one
difference: a project's `.mcp.json` may not name a provider credential nare
withholds from the programs it starts (the `withheld` list under `bash_env` in
`nare contract`, such as `ANTHROPIC_API_KEY`, in any letter case), with or
without a default. Such a server is skipped, never started and left out of the
trust question, with a line on stderr naming it and the variable; the
project's other servers are unaffected. The user's own `$NARE_HOME/mcp.json`
still expands them, since the person wrote it: `nare mcp add --env
KEY='${OPENAI_API_KEY}' name -- command`, under a name the project does not
use, is how to pass one on purpose.

### MCP tool deferral

`--mcp-defer` (library: `mcp_defer=True` on `nare.loop.run`) keeps MCP tool
definitions out of the request. Each definition is a full JSON schema, and a
server with many tools can fill the context before the model does any work.
Off by default: a run without the flag sends the same request, writes the same
session record and emits the same events as before. Deferral is also a no-op
when no MCP tool is allowed, so the request is then identical with or without it.

With deferral on, the request carries the built-in tools, the caller tools, and
three fixed meta tools in this order, and no MCP definitions:

- `mcp_search` with `query`. Lists the deferred tools whose name and description
  contain every word of the query, case-insensitively, by name with a short
  description. An empty query lists them. It returns at most 20 matches, sorted by
  name, and says how many more there are. It loads nothing.
- `mcp_load` with `names`, an array of up to 8 full names. Returns each tool's
  `name`, `description` and `input_schema` as JSON, with unknown names under
  `not_found`. A loaded tool stays loaded for the session.
- `mcp_call` with `name`, the tool's full `alias__tool` name, and `arguments`, an
  object. Runs a loaded tool. It is refused when the tool is not deferred in this
  session, or was not loaded.

A deferred tool's own name, sent directly, is refused with the way to load it.
A tool the `--tools` allowlist excludes is never listed, loaded or run. A
`mcp_call` goes through the same approval callback as any MCP call, with the
tool's real name and its arguments, and a denial is an `is_error` tool result.

The request's tools array stays the same from the first turn of a run to the last,
and across a resume with the same configuration. A loaded definition arrives as a
tool result at the end of the transcript, so the prefix that prompt caching reads
does not change when a tool is loaded.

Events: loading emits a `progress` event with `detail.mcp_defer.loaded`, the names
loaded. Each `mcp_call` is a `tool_use` and a result event that name the real tool,
as for any MCP call. A resume that drops loaded tools emits a `progress` event
with `detail.mcp_defer.dropped` naming them.

The session file records `mcp_loaded`, an object from each loaded tool's name to
the SHA-256 of its schema when it was loaded. It is written only when non-empty,
and reopened and forked sessions keep it. A session that loads tools cannot be
read by a nare that predates this field, as with the other additive session
fields.

On resume, the loaded set is kept only for tools that are still deferred and whose
schema digest is unchanged. Any other entry is dropped, with the event above, and
the model loads that tool again. Turning deferral on or off on resume changes the
tools array, so it is reported as a prefix change, `MCP tool deferral turned on`
or `off`, and drops signed thinking as any tool change does. A changed definition
does not change the array, so it drops only its loaded entry and keeps signed
thinking.

`nare contract` advertises the flag, the three tool names, the session field and
the event detail under `mcp_deferral`. The flag, the tools, the field and the detail
are additive, and keep the contract version.

### Remote servers with OAuth

A remote server that requires OAuth adds an `auth` object. Without it the
server is used as before, with optional `headers`:

```json
{
  "crm": {
    "url": "https://mcp.example.com/mcp",
    "timeout": 30,
    "auth": {"client_id": "nare-prod", "client_secret_env": "CRM_MCP_SECRET", "callback_port": 8765}
  },
  "docs": {"url": "https://docs.example.com/mcp", "auth": {}}
}
```

- `auth: {}` registers a client dynamically, when the server supports it
  (RFC 7591). `client_id` names a pre-registered client instead, and
  `client_secret_env` names the environment variable that holds its secret.
  A secret never goes in the file or on a command line.
- `scope` requests scopes; `callback_port` fixes the loopback port the
  browser returns to (use it when the pre-registered client has a fixed
  redirect URI). Unknown keys exit 2.
- `authorization_server` names the authorization server when it is not on the
  MCP server's origin. It is the only way to send credentials to another host.
- Where credentials may go, the rule is: every request the authorization flow
  makes must be `https` (or a loopback host). A `POST` (registration, the token
  exchange, refresh; these carry the client secret, the code and the refresh
  token) must go to the authorization server's origin. A `GET` (metadata
  discovery) may go to the MCP server's origin or the authorization server's.
  The authorization server is the MCP server's own origin, unless
  `authorization_server` pins another one, in which case that one is used and
  nothing else. A server's metadata cannot name a destination outside this rule.
  `auth` on a stdio server, a `url` over plain `http` elsewhere, or an
  `Authorization` header alongside `auth` exit 2.
- An authorized connection ignores the proxy environment (`HTTP_PROXY`,
  `HTTPS_PROXY` and their lowercase forms): the client secret, the code and the
  tokens never go through a proxy. A connection without `auth` keeps the
  environment's proxy settings, as before.
- The flow is the MCP authorization specification's: protected resource
  metadata (RFC 9728), authorization server metadata (RFC 8414), PKCE S256,
  and the resource indicator (RFC 8707). It is run by the MCP SDK's client.

Authorization is a separate, explicit step, run once by a person on a machine
with a browser (or with the loopback port forwarded to one):

    nare mcp login docs --mcp-config servers.json

It prints the authorization URL on stderr and waits up to 300 seconds
(`--timeout SECONDS`) for the browser to return to `127.0.0.1`. The listener
accepts only a redirect whose `state` is the one this login started; any other
request is refused with 400 and the wait goes on. Nothing goes to
stdout. Success prints `authorized <alias>` on stderr and exits 0; a failure
exits 1 with a message that quotes no token and no server reply.

    nare mcp logout docs --mcp-config servers.json

`nare mcp logout ALIAS` deletes the stored tokens. With `--mcp-config` it first
revokes the stored refresh and access tokens (RFC 7009) at the authorization server, when the
server advertises a revocation endpoint. That request goes only to the pinned
`authorization_server`, or to the MCP server's origin, under the same https and
origin rules as login; it is never sent to any other origin. The client secret,
when one is configured, is read from its environment variable and sent only in
that request. Without `--mcp-config` nothing is revoked, and the message says so.
The file is removed either way. It exits 0 when the file is gone and the
revocation was sent and accepted, or when the server offers no revocation. It
exits 1 when the revocation was refused, unreachable or not sent, because the
token may still be valid at the server; the message says which. Nothing goes to
stdout. The next `nare run` then asks for `nare mcp login`.

`nare run` never opens a browser. It refreshes stored tokens when they near
expiry (30 seconds early). A refresh is made while holding a lock beside the
token file (`ALIAS.lock`), and the file is read again once the lock is held, so
two runs refreshing the same token take turns: the second uses the tokens the
first stored, rather than spending a refresh token the server has already
rotated out. A logout takes the same lock. A server with no stored authorization, a refresh the
server refuses, or a revoked token stops the run with `status=error`,
`stop_reason=mcp`, exit 1, before any model call, and the message names
`nare mcp login`. A tool call that meets the same failure is an `is_error` tool
result.

**Where tokens are stored.** `$NARE_HOME/mcp-auth/ALIAS.json`, or
`~/.nare/mcp-auth/ALIAS.json` without `NARE_HOME`. The file is written 0600 in
a 0700 folder, atomically. It holds the access and refresh tokens, the expiry
and any dynamic registration, and it is bound to the server URL it was written
for. A file readable by other users is refused until it is fixed. Delete the
file (or run `nare mcp logout`) to forget a server's authorization.

The tokens never appear in argv, the session file, the event stream, stderr or
logs. A session records the policy and the root, never the configuration. A
failure from an OAuth server reports its kind (for example "authorization
failed" or the exception type), never the server's or the authorization
server's text: an error can quote a credential, and the SDK's OAuth errors quote
the authorization server's reply. A refresh, in a later process, goes to the
authorization server the login used, which is kept in the token file.

This is additive: the contract version does not change. The redaction rule set
is unchanged. Tokens and server error text are kept out of events rather than
matched, so the rule set does not carry the guarantee.

Connections and child processes are closed on completion, error, cancellation
or explicit generator close. Library consumers that stop iteration early must
`await stream.aclose()` in the same task that began iteration. Configuration,
headers and environment values are not saved in the session. nare passes only
the SDK's minimal OS environment and configured `env` to stdio servers; model API
keys are not inherited. HTTP uses only explicitly configured headers. No model
sampling callback or credential sharing is enabled. Remote servers remain owned
by their hosts; nare terminates its connection, not their server process.

## Sums of tool results

For example, ask "Look up each price and report the total." If the same
tool returns `0.10` and `0.20`, the model sees both results followed by
`prices (2 successful calls): sum = 0.3`. The model still needs to check
that it used the right inputs. A repeated lookup counts again.

`nare run` and Python's `run()` look for the English words `sum`, `total`
or `add up` in the current task. This is a keyword hint. It skips common
negations such as "do not sum" and filenames such as `total.txt`.
Optional piped context after a task cannot enable it. Each invocation
starts fresh, including after a resume.

Nare adds successful results separately for each MCP or caller tool,
including tools called through `mcp_call`. It uses the numbers as returned,
without rounding. It accepts signed integers and fixed-point decimals
with up to 64 digits on each side of the point. It also accepts a single
`result` field such as `{"result": "7"}`. A matching text and structured
copy from MCP counts once. Failed calls contribute nothing. A successful
result containing prose, conflicting copies or other ambiguous data ends
the running sum for that tool for the rest of the invocation.

After each batch, a text block gives up to six updates for tools with
at least two successful calls. The original results stay in order.
This adds no tool calls and changes no permissions. The hint does not
validate the final answer.

## Caller tools

A caller adds tools the model can call beside the built-ins, in one of two ways.

In-process, pass `nare.Tool` values as `tools=` to `nare.run` or `nare.step`.
`call` receives the model's arguments, checked against `input_schema`. It may be
a plain function or a coroutine function; a plain function runs in a worker
thread. Raising `ToolError` ends that call with its message as an error result.
Any other exception ends it with `Type: message` as an error result. Neither
ends the run. nare cannot stop a function that runs too long, so a caller bounds
its own, or asks for a [call context](#a-tools-call-context). A runnable example
is in [Calling nare from Python](#calling-nare-from-python).

From the command line, `--command-tools` names a JSON file, an object keyed by
tool name:

```json
{
  "lookup_order": {
    "description": "Fetch one order by id.",
    "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}},
                     "required": ["id"]},
    "command": ["python", "lookup.py"],
    "timeout": 10
  }
}
```

```sh
nare run --yes --jsonl --command-tools tools.json "why did order 42 ship late?"
```

The command is an argv, run without a shell. It receives the checked arguments
as one JSON object on stdin, and its stdout is the result. It runs in `--root`
when there is one, with nare's environment minus the provider credentials, as
`bash` does, unless `--bash-credentials` is set. A non-zero exit is an error
result that names the status and carries stderr. A command still running after
`timeout` seconds (default 30) is killed with its process group, and the result
reads `timed out after N seconds`. An unknown field, a missing or empty
`command`, or a non-positive `timeout` exits 2 before the run starts. A run
cancelled while a command is running kills it, with its process group, too.

Names are 1 to 64 letters, digits, underscores or hyphens. A name may not be a
built-in name, and may not contain `__`, the separator MCP uses for `alias__tool`,
so the two sources cannot collide. A name registered twice is refused.

Arguments are checked before approval, as built-in arguments are, against the
whole `input_schema`. The keywords are the ones listed in
[Answer schemas](#answer-schemas), enforced at every depth: `anyOf`, `oneOf`,
`allOf`, `enum` and `const` on the arguments as a whole, local `$ref` into
`$defs`, bounds, and nested objects. A schema using anything else, or a
reference that does not resolve, is refused at registration (exit 2 on the
command line), so it never fails inside a run.

- The top-level schema must say `"type": "object"`.
- An unknown parameter is refused, even when the schema has no
  `additionalProperties`. To take extra parameters, set `additionalProperties`
  to `true` or to a schema their values must satisfy. This default is for the
  tool's own parameters: a nested object is closed only by
  `"additionalProperties": false`.
- A parameter is known when `properties` names it at the top level, in a
  schema reached by `$ref` or `allOf`, or in an `anyOf` or `oneOf` alternative
  the call matches. One that only another alternative names is refused as
  unknown, since nothing checked its value. An `enum` or `const` of whole
  objects makes the parameters in them known.
- An optional parameter sent as `null` is read as absent, unless its schema
  accepts `null`, in which case the tool receives the `null`. This applies to
  the tool's own parameters only: a `null` inside a nested object is checked as
  sent. A parameter that only an alternative requires counts as optional here,
  so `null` for the unused one of two targets is read as absent.
- Arguments that repeat a key are refused, as for [every tool](#tool-arguments).

A call that breaks the schema is an error result naming every problem, and
nobody is asked to approve it. A call that passes goes through the
approval seam: `--yes` on the command line, or the `approve` callable in the
library. A denial is an error result, as for built-ins.

Caller tools follow the same allowlist as built-ins. With no `--tools` on the
command line, every registered tool is offered, with every built-in tool. In the
library, a call with no policy offers the registered tools and the read-only
built-ins, as [run and step](#run-and-step) says. An explicit allowlist offers
only the tools it names, and `--tools none` offers none. A name that is allowlisted but
not registered is declared in the policy's `pending` set, as with MCP names:

```python
Policy(tools=frozenset({"read", "lookup_order"}), pending=frozenset({"lookup_order"}))
```

`step` has no implicit allow-all: the policy it receives names what the session
offers.

Each call writes one `tool_use` event and one `tool_result` progress event with
the same `tool_use_id`, as built-in calls do. The progress text is
`caller result: <name>`. Its content is kept, redacted and capped at the
[tool output cap](#the-tool-output-cap), as MCP content is.

Caller result events also carry `tool_result.outcome`. Its `kind` is `ok`,
`invalid_arguments` (including rejection before the callback), `caller_error`
for `ToolError`, or `unexpected_error` for another callback exception. A tool with
a [call context](#a-tools-call-context) can also end as `timed_out` or `cancelled`.
Other dispatch refusals use `tool_error`; that category does not assert that
the callback ran. `ToolError(message, code="outside_catalog")` adds an optional
`code` to a `caller_error` outcome. Codes are lowercase identifiers, starting
with a letter, at most 64 characters, with digits and underscores allowed.
They must be application-defined classifications, never source or credential text.

Outcome metadata stays in events, not in the provider's tool-result blocks.
It neither retries nor ends a run: the caller owns its recovery policy. Result
events are emitted after the current tool batch completes. Stopping while
consuming one prevents the next model request, not sibling calls already
dispatched in that batch. Built-in and MCP result-event contracts are unchanged.

The model chooses the arguments, and a caller tool runs with the caller's
privileges. The check on arguments is a schema check, not a policy: a tool that
writes or spends should validate what it does.

## Calling nare from Python

A Python caller can run the loop in-process instead of as a subprocess. The
events, the session and the stop reasons are the ones the command line gives.
Names come from `nare`, except `nare.reads` and `nare.schema`, which the examples
import from where they are defined. Every example runs as written: each one uses
`ReplayTransport`, a scripted transport that needs no key and no
network. To call a model, build the transport with `make_transport` instead
([Choosing a transport](#choosing-a-transport)).

### run and step

`run` is the loop. It is an async generator of `Event` values. It advances the
session to a terminal status, `done`, `blocked` or `error`, and yields each
event as it happens:

```python
import asyncio
from nare import Policy, ReplayTransport, new_session, run

async def main() -> None:
    transport = ReplayTransport({"replies": [{"text": "The fix is a missing await on line 12."}]})
    session = new_session("Why does fetch() return None in bar.py?")
    async for event in run(session, transport=transport,
                           policy=Policy(tools=frozenset())):
        if event.type == "output":
            print(event.text)
    assert session.status == "done"

asyncio.run(main())
```

`step` runs one turn: one model request, and the tool calls that turn makes.
It returns the session, and the events it produced wait in `session.events`
for the caller to take. `step` takes `schema`, `check`, `tools`,
`check_calls`, `max_corrections` and `compaction`. It has no `max_turns`, `max_tool_calls`,
`max_cutoffs`, `require_reads` or `require_read`: those are `run`'s, and `run`
builds the objects `step` takes for them. A caller that needs them uses `run`,
which calls `step` once per turn. With `compaction="summary"`, `run` stops
asking for summaries for the rest of its invocation once one is discarded; a
caller that drives `step` itself gets a new attempt at every step that reaches
the compaction point.

```python
import asyncio
from nare import Policy, ReplayTransport, approve_all, new_session, step

async def main() -> None:
    transport = ReplayTransport({"replies": [{"text": "Nothing to change."}]})
    session = new_session("Is bar.py formatted?")
    await step(session, transport, approve_all, Policy(tools=frozenset()))
    assert session.status == "done"
    outputs = [event.text for event in session.events if event.type == "output"]
    assert outputs == ["Nothing to change."]
    session.events.clear()

asyncio.run(main())
```

**Pass `policy`.** With no policy, `run` offers only `read`, `list`, `search`
and `ask`, whether or not an `approve` callable is passed. It cannot write, edit
or run `bash`: an approver gates the calls a policy allows, and does not widen
the default. To offer `write`, `edit` or `bash`, pass a policy that names them,
such as `Policy()` for the built-in set. A call that needs an answer and no side
effects passes `Policy(tools=frozenset())`, as the examples do. A policy that
names a caller tool must name it in `tools` and in `pending`, as the
[caller tools](#caller-tools) section shows. MCP servers and caller tools are
offered when the call registers them, whichever default applies.

**Changed for library callers.** An earlier library default offered every
built-in tool, `bash` included, to a call that passed no policy, and passing
`approve` alone kept that set. Now a call with no policy offers only the
read-only tools, and passing `approve` alone no longer restores the built-in
set. A caller that relied on the earlier behaviour passes `policy=Policy()` to
keep it, or names the tools it needs. A caller that passed `approve` alone to
get `write`, `edit` or `bash` passes a policy as well. This is a change to the
Python API only. The command line still passes its policy explicitly, so
`nare run`, its stream, its session file and its exit codes are unchanged, and
the contract version does not move.

With no `root`, the read tools reach any path the process can read. A caller
that gives the model a tree passes `Policy(root=...)`, and one that gives it
more than one passes `Policy(root=..., extra_roots=(...))`
([Added roots](#added-roots)).

### Attach an image to a user turn

`append_user_image(session, data, media_type)` adds one PNG or JPEG image, as
bytes, to the user turn the session ends on. That is the first turn after
`new_session`, or a later one after its tool results. The transport must accept
image input and have it on (`image_input=True`).

```python
import asyncio
from io import BytesIO
from PIL import Image
from nare import Policy, append_user_image, new_session, run
from nare.session import Usage
from nare.transport import Reply

def chart(color):
    out = BytesIO()
    Image.new("RGB", (32, 32), color).save(out, format="PNG")
    return out.getvalue()

class Scripted:
    """Stands in for make_transport("anthropic", model=..., image_input=True)."""
    model = "scripted"
    supports_image_input = True
    image_input = True

    async def context_window(self):
        return None

    async def turn(self, messages, tools):
        return Reply([{"type": "text", "text": "A blue square."}], [], Usage(), "end_turn")

async def main() -> None:
    session = new_session("What does the chart show?")
    append_user_image(session, chart("red"), "image/png", current=True)
    append_user_image(session, chart("blue"), "image/png", current=True)
    async for _ in run(session, transport=Scripted(), policy=Policy(tools=frozenset())):
        pass
    assert session.status == "done"
    images = [block for message in session.messages
              for block in message.content if block["type"] == "image"]
    assert len(images) == 1  # the second chart took the first one's place

asyncio.run(main())
```

- **Limits.** They are those of `read` ([Read-only image
  input](#read-only-image-input)). A wrong type, an oversized or unreadable
  image, or a media type that does not match the bytes is a `ValueError`, and
  the session is unchanged.
- **Between turns.** A caller that drives `step` attaches after a step returns.
  Under `run`, attach inside the `inbox` callable, which `run` calls before each
  turn once the last tool results are in. An image cannot go between a tool call
  and its result.
- **Kept or replaced.** Images are kept by default. `current=True` marks one as
  the current image, and the next image attached takes its place where it stands.
  The text around it, the tool calls and their results stay. Everything after
  the new picture leaves the prompt cache, and signed thinking made after the old
  one is removed. Attaching the same bytes changes neither.
- **Never withheld.** With image input off, or on a transport without it, the
  turn ends with status `error` and a null `stop_reason` before any model request
  or tool call. The same holds for an escalation transport.
- **Compaction.** The newest attached image is never dropped. An older one,
  outside the last two turns, can be, after old tool results and inputs. A stub
  in its place tells the model it is no longer shown, and
  `detail.compaction.images` counts the images dropped. A summary request shows
  the images of the turns it replaces. If the request still does not fit, the
  run ends with `context`. A resend sends the same image.
- **What is recorded.** The `image` block of the session file has `width`,
  `height`, `size`, `sha256`, `current` when set, and a `source` without `data`.
  Attaching adds a `progress` event whose `detail.attached_image` has
  `media_type`, `width`, `height`, `size` and `replaced`. Image data that a
  provider repeats in an error reads `[image data]`.
- **Resume.** A loaded session that needs an image ends with status `error`
  until the same bytes are attached again, which restores the image in its
  place. For the current image, a newer picture will do. `fork` keeps the data,
  since it copies the session in memory.

### Choosing a transport

`make_transport(kind, *, model, ...)` builds a transport for `"anthropic"` or
`"openai"`. It reads the key from `api_key=` or the environment, and sends no
request until a run does. `system=` is the system prompt. The library adds no
prompt of its own, unlike the command line, which adds nare's default prompt
whenever tools are on.

```python
from nare import make_transport

INSTRUCTIONS = "Classify support tickets. Reply with the JSON object only."
transport = make_transport("anthropic", model="claude-sonnet-5",
                           system=INSTRUCTIONS)
assert transport.system == INSTRUCTIONS
assert transport.supports_structured_output is True
```

`ReplayTransport({"replies": [...]})` replays its replies, one per model request
(a turn, or under `compaction="summary"` a summary request, in the order the run
makes them). A reply is a dict with any of `text`, `thinking`, `tool_calls`
(each `{"id", "name", "args"}`), `stop_reason` and `usage` (`input`, `output`,
`cache_read`, `cache_write`). It does not declare structured output, so `run`
refuses `structured_output=` with it. The examples here do not pass that
option.

### Typed answers: schema and check

`schema` takes the JSON Schema as a dict. The keywords it may use are listed in
[Answer schemas](#answer-schemas). The command line refuses an unsupported
schema before the run starts, by calling `nare.schema.check_supported`. `run`
does not make that call. An unsupported keyword is found on the first answer
instead, after one model request, and the run ends with status `error`. Make
the call first, as the worked example below does.

`check` takes a function that receives the parsed answer and returns its
errors: an empty result passes, and each error is a mapping with `code`,
`location`, `message` and `guidance`, or a plain string. A check with two
positional parameters also receives the run's reads, as a second argument: the
records of the result's `reads` key, empty when nothing was read. A check with
one parameter is called with the answer alone, as before. `check` runs only on
a final answer that passes the schema, and its errors go into the
same correction as schema errors. It needs `schema`. A check that raises ends
the run with `status` `error` and an error event, and the exception does not
reach the caller. See [Structured errors and checks](#structured-errors-and-checks).

### Refusing a whole turn

A model can propose several tool calls in one turn, and `approve` sees them one
at a time: by the second, the first has run. `check_calls`, on `run` and `step`,
takes a function that receives all of a turn's calls at once, as a list of
`nare.ToolCall` in the order the model made them. It returns `None` to accept
them, or a message to refuse them all. It may be sync or async.

```python
import asyncio
from nare import Policy, ReplayTransport, Tool, new_session, run

sent = []

def one_ticket(calls):
    if sum(call.name == "send_ticket" for call in calls) > 1:
        return "send one ticket per turn"

ticket = Tool(
    name="send_ticket",
    description="Send one ticket.",
    input_schema={"type": "object", "properties": {"id": {"type": "integer"}},
                  "required": ["id"]},
    call=lambda args: sent.append(args["id"]) or "sent",
)

async def main() -> None:
    transport = ReplayTransport({"replies": [
        {"tool_calls": [{"name": "send_ticket", "args": {"id": 1}},
                        {"name": "send_ticket", "args": {"id": 2}}]},
        {"tool_calls": [{"name": "send_ticket", "args": {"id": 1}}]},
        {"text": "Sent ticket 1."},
    ]})
    session = new_session("Send the tickets.")
    policy = Policy(tools=frozenset({"send_ticket"}),
                    pending=frozenset({"send_ticket"}))
    async for _ in run(session, transport=transport, policy=policy,
                       tools=[ticket], check_calls=one_ticket):
        pass
    assert session.status == "done"
    assert sent == [1]
    assert session.tool_calls == 1

asyncio.run(main())
```

- It runs once per turn, after nare's own whole-turn checks and before any
  approval or tool. It is not asked about a turn whose calls nare will not run
  anyway: a cut-off or refused reply, one nare's own checks refused, the
  turn-limit summary or a budget's final answer turn.
- Each call has its `id`, `name` and `args`, as the model sent them: the
  arguments have not been checked against the tool's schema yet. When they could
  not be parsed, `args` is empty and `error` says why. With MCP deferral on, a
  deferred tool's call is named `mcp_call` and names the tool in its arguments.
  The list is a copy, so changing it changes nothing.
- A refusal runs no tool and asks for no approval. Every call gets an `is_error`
  result reading `not run: <message>`, a blank message being replaced by a plain
  one, and the model can try again on its next turn. The turn's usage and cost
  are recorded as usual, and its calls do not count against `max_tool_calls`.
- Accepting is not approving: each call then goes through `approve` and the other
  checks as it would have.
- A check that raises, or returns anything but `None` or a str, refuses the turn
  with a fixed message. The exception's text is not recorded, since it may hold
  private data. A `progress` event with `detail`
  `{"check_calls": {"raised": "<exception type>"}}` records its type alone.
- Cancelling the run while an async check waits answers every call as
  interrupted, so the session can be resumed.

The argument is additive, belongs to the library alone, and does not change the
contract version.

#### Tool call ids

A result is matched to its call by the call's `id`. When a turn has several calls
and one has no id, or two share one, the results could not be matched, so the turn
ends the run with `status` `error` before any check, approval or tool. This holds for
every caller, on the command line as in the library, with `check_calls` or
without. The reply's usage is counted, and the reply is left out of the
transcript, so the session can be resumed. `stop_reason` is null, or the
provider's own reason when the reply was also cut off or refused. A turn's only
call runs even without an id, and an id may be used again in a later turn.

**Behavior change:** nare used to run such calls. A backend that sends several
calls in one turn without a distinct id for each now ends the run at that turn.

### Caller tools in-process

`tools=` takes `nare.Tool` values. Raising `ToolError` ends that call with its
message as the error result the model sees, and the run goes on. The policy
names the tool in `tools` and in `pending`, because the policy is not built
from the tools. [Caller tools](#caller-tools) has the rules.

```python
import asyncio
from nare import Policy, ReplayTransport, Tool, ToolError, new_session, run

ORDERS = {42: {"status": "shipped", "shipped_on": "Tuesday"}}

def lookup_order(args):
    row = ORDERS.get(args["id"])
    if row is None:
        raise ToolError(f"no order {args['id']}")
    return row  # a str is sent as is; any other value as JSON

lookup = Tool(
    name="lookup_order",
    description="Fetch one order by id.",
    input_schema={"type": "object", "properties": {"id": {"type": "integer"}},
                  "required": ["id"]},
    call=lookup_order,
)

async def main() -> None:
    transport = ReplayTransport({"replies": [
        {"tool_calls": [{"id": "c1", "name": "lookup_order", "args": {"id": 7}}]},
        {"tool_calls": [{"id": "c2", "name": "lookup_order", "args": {"id": 42}}]},
        {"text": "Order 42 shipped on Tuesday."},
    ]})
    session = new_session("When did order 42 ship?")
    policy = Policy(tools=frozenset({"lookup_order"}),
                    pending=frozenset({"lookup_order"}))
    async for _ in run(session, transport=transport, policy=policy, tools=[lookup]):
        pass
    assert session.status == "done"
    results = [block for message in session.messages
               for block in message.content if block.get("type") == "tool_result"]
    assert results[0]["is_error"] and "no order 7" in results[0]["content"]
    assert not results[1]["is_error"]

asyncio.run(main())
```

### A tool's call context

`Tool(..., context=True)` makes nare call the function with a second argument, a
read-only `nare.CallContext`. It works in `run` and `step`, for a plain function
and a coroutine function. A tool that does not ask is called with its arguments
alone, as before, and the model is offered the same schema either way.

| Field | Meaning |
| --- | --- |
| `session_id` | The session's `id` |
| `call_id` | The call's `tool_use_id`, as in its `tool_use` and `tool_result` events, or `None` |
| `deadline` | When nare stops waiting, as a `time.monotonic()` time, or `None` with no limit |
| `cancelled` | True once the run was cancelled or the deadline passed |

`Tool(..., context=True, timeout=SECONDS)` sets the limit for each call. It
must be a positive finite number, needs `context=True`, and is counted from when
the function is called, so the time a person takes to approve is not part of it.

```python
import asyncio
import time
from nare import Policy, ReplayTransport, Tool, new_session, run

served = []

def export(args, context):
    for page in range(args["pages"]):
        if context.cancelled:
            return "stopped"  # nare no longer reads this
        time.sleep(0.01)
    served.append(context.call_id)
    return "exported"

tool = Tool(
    name="export",
    description="Export some pages.",
    input_schema={"type": "object", "properties": {"pages": {"type": "integer"}},
                  "required": ["pages"]},
    call=export,
    context=True,
    timeout=0.5,
)

async def main() -> None:
    transport = ReplayTransport({"replies": [
        {"tool_calls": [{"id": "c1", "name": "export", "args": {"pages": 100000}}]},
        {"tool_calls": [{"id": "c2", "name": "export", "args": {"pages": 1}}]},
        {"text": "Exported one page."},
    ]})
    session = new_session("Export the report.")
    policy = Policy(tools=frozenset({"export"}), pending=frozenset({"export"}))
    async for _ in run(session, transport=transport, policy=policy, tools=[tool]):
        pass
    assert session.status == "done"
    assert served == ["c2"]
    results = [block for message in session.messages
               for block in message.content if block.get("type") == "tool_result"]
    assert results[0]["content"].startswith("timed out after 0.5 seconds")
    assert results[1]["content"] == "exported"

asyncio.run(main())
```

**Stopping is cooperative.** nare cannot stop a function that ignores the signal,
and a stopped call may still have had an effect. A function in a worker thread
checks `cancelled` between steps. A coroutine can check it too, and is also
cancelled at its next `await`, with up to one second to clean up before nare
moves on without it. A thread that ignores the signal keeps running, and
`asyncio.run` waits for it when the program ends.

| What happened | Result the model reads | `outcome.kind` | The run |
| --- | --- | --- | --- |
| The deadline passed | `timed out after N seconds; it may still be running and may have had an effect` | `timed_out` | Goes on |
| The run was cancelled during the call, or after it but before its result was kept | `cancelled while it was running; it may still be running and may have had an effect` | `cancelled` | Stops |
| The run was cancelled during approval, or before this call's turn came | `interrupted by the user` | `tool_error` | Stops; the function was not called |

- nare reports a stopped call the same way whether or not the function noticed:
  it does not claim that a call was stopped safely. Both results are `is_error`.
- A result or an exception that arrives after the stop is dropped. The call has
  one result, and neither the transcript nor an event changes later.
- A coroutine that blocks the event loop also blocks nare's timer. When it
  returns after its deadline it has still timed out.
- `run` and `step` have no time limit of their own that could shorten `deadline`.
  A caller's `asyncio.timeout` around them reaches the function as a
  cancellation, not as a deadline. The command line's `--timeout` bounds
  `--command-tools`, which are processes and take no context.
- `call_id` is `None` when the model sent a turn's only call
  [without an id](#tool-call-ids). An id may also be used again in a later turn.
  So `session_id` and `call_id` match a call to its events, but they are not a
  unique key: a function that must act once needs a key from its own arguments.
- nare writes no part of the context to an event, the session file or an error.
  The two ids are there already, as they are without a context.

The two fields, the type and the two outcome kinds are additive and do not change
the contract version.

### Budgets, and where the library and the command line differ

| Option | Library default | Command line default | What it allows |
| --- | --- | --- | --- |
| `max_turns` | 50 | 50 (`--max-turns`) | Turns in this invocation |
| `max_corrections` | 1 | 1 (`--max-corrections`) | Corrections for answer, schema, read, command and work requirements, per run. A free correction does not count |
| `separate_corrections` | `False` | off (`--separate-corrections`) | Apply the limit per kind |
| `max_tool_repeats` | `None` | off (`--max-tool-repeats`) | Matching calls without progress |
| `report_test_changes` | `False` | off (`--report-test-changes`) | Report test changes |
| `test_patterns` | `()` | none (`--test-pattern`) | Additional test file globs |
| `protect_tests` | `False` | off (`--protect-tests`) | Protect tests and report changes |
| `save_tool_output` | `False` | off (`--save-tool-output`) | Retain large tool results in this session |
| `max_cutoffs` | `None`: no correction, the run ends at the first cut-off reply | 2 (`--max-cutoffs`) | Corrections of replies cut off at the output cap or by repetition, per invocation |
| `budget_wrapup` | `None`: no final answer turn, the run stops at its budget | `0.85` (`--budget-wrapup`, `NARE_BUDGET_WRAPUP`) | The share of a token or USD budget at which the next turn is the final answer turn ([Final answer turn before the budget](#final-answer-turn-before-the-budget)) |
| `cache_read_weight` | `None`: a cache read counts in full | 1 (`--budget-cache-read-weight`, `NARE_BUDGET_CACHE_READ_WEIGHT`) | The weight a cache read token counts at against `budget_tokens` ([Cache reads at a weight](#cache-reads-at-a-weight)) |
| `require_answer` | `False` | off (`--require-answer`) | Correct missing final text or a tool-use stop without a call |
| `require_decision` | `False` | off (`--require-decision`) | Ask for missing choices and protect existing tests |
| `require_commands` | `False` | off (`--require-commands`) | Check one exact shell command or numbered series |
| `verify`, `require_unchanged` | `None`, `()` | off (`--verify-command`, `--require-unchanged`) | Check the work before accepting an answer |
| `require_reads`, `require_read` and `require_cited_reads` | 0, `()` and `()` | 0 and none (`--require-reads`, `--require-read`, `--require-cited-reads`) | Hold the final answer until N distinct files, each named path, or each path the answer cites, has been read |
| `cited_read_map` | `None` | none (`--cited-read-map`) | Which `--root`-relative path, or paths, satisfies each cited value; an unmapped value is compared as cited |
| `compaction` | `"elide"` | `elide` (`--compaction`, `NARE_COMPACTION`) | What happens first when the context estimate reaches the trigger, 80% of the window by default ([Compaction modes](#compaction-modes)) |
| `compaction_trigger` | `0.8` | `0.8` (`--compaction-trigger`, `NARE_COMPACTION_TRIGGER`) | The share of the window where compaction starts ([Compaction modes](#compaction-modes)) |
| `compaction_target` | `0.6` | `0.6` (`--compaction-target`, `NARE_COMPACTION_TARGET`) | The share that elision stops at, below the trigger ([Compaction modes](#compaction-modes)) |

`max_cutoffs` and `budget_wrapup` are the defaults that differ in effect. A
library call that passes nothing ends at the first cut-off reply, as nare did
before the option existed, and stops at its budget with no final answer turn.
Pass `max_cutoffs=2` and `budget_wrapup=0.85` to match the command line. The read requirements
need the `read` tool in the policy, and a path is relative to the policy's
`root`, or absolute inside one of its `extra_roots`.

The command line also takes its provider, model, base URL, context window,
budgets and request settings from `NARE_*` variables when no flag is given
(`NARE_MODEL`, `NARE_PROVIDER`, `NARE_CONTEXT_WINDOW`, `NARE_COMPACTION`,
`NARE_COMPACTION_TRIGGER`, `NARE_BUDGET_TOKENS` and others). The library's arguments read none of them, so
a library caller passes these values in code.

A call that does not pass `max_cutoffs` ends at the first cut-off reply:

```python
import asyncio
from nare import Policy, ReplayTransport, new_session, run

CUT_OFF = {"text": "The order shipped on", "stop_reason": "max_tokens"}
COMPLETE = {"text": "The order shipped on Tuesday."}

async def answer(**options):
    transport = ReplayTransport({"replies": [CUT_OFF, COMPLETE]})
    session = new_session("When did order 42 ship?")
    async for _ in run(session, transport=transport,
                       policy=Policy(tools=frozenset()), **options):
        pass
    return session

async def main() -> None:
    session = await answer()
    assert session.status == "error" and session.stop_reason == "max_tokens"
    session = await answer(max_cutoffs=2)
    assert session.status == "done" and session.cutoffs == 1

asyncio.run(main())
```

### Read requirements in-process

`require_read` holds the final answer until each named path has been read, and
each held answer is a correction charged to `max_corrections`. `require_cited_reads`
holds it until each path the answer cites has been read, and needs `schema`; see
[Read requirements](#read-requirements). The answer
here is held once, the model reads the file, and the next answer is accepted.

```python
import asyncio
import tempfile
from pathlib import Path
from nare import Policy, ReplayTransport, new_session, run
from nare.reads import read_record

async def main() -> None:
    with tempfile.TemporaryDirectory() as root:
        Path(root, "spec.md").write_text("Orders ship within 2 days.\n",
                                         encoding="utf-8")
        transport = ReplayTransport({"replies": [
            {"text": "Orders ship within 2 days."},  # answered before any read
            {"tool_calls": [{"id": "r1", "name": "read",
                             "args": {"path": "spec.md"}}]},
            {"text": "Orders ship within 2 days, per spec.md."},
        ]})
        session = new_session("What does the spec say about shipping?")
        policy = Policy(tools=frozenset({"read"}), root=Path(root))
        async for _ in run(session, transport=transport, policy=policy,
                           require_read=["spec.md"]):
            pass
    assert session.status == "done"
    assert [record["path"] for record in read_record(session)] == ["spec.md"]
    assert session.schema_correction_log[0]["kind"] == "reads"

asyncio.run(main())
```

### Results

The `result` line of `--jsonl` has a Python counterpart on the session, which
`run` fills in as it goes:

| `result` line | Python |
| --- | --- |
| `status`, `stop_reason`, `error` | `session.status`, `session.stop_reason`, `session.error` |
| `failure` | `session.failure`: the [provider failure](#provider-failures) record, or None |
| `output` | `session.output`: the parsed value, once a schema answer validates |
| `text` | the `text` of the `output` event, the answer as the model wrote it |
| `turns` | `session.turns` |
| `usage.total` | `session.usage.total_tokens`: cache included, what `--budget-tokens` counts |
| `corrections` | `session.schema_correction_log`: an empty list when no correction happened |
| `verification` | `session.verification` for this invocation, present in the result only with [work verification](#work-verification) |
| `cutoffs` | `session.cutoffs`: over the session's life, as on the command line |
| `reads` | `nare.reads.read_record(session)`: present only when a read requirement was set |
| `request_timing` | `nare.loop.RequestTimingTotals`, fed each event `run` yields: it sums the `cost` events' [timing](#request-timing) |

The `budget` object of the result line is computed inside the loop and is not
exported. The session fields above carry the same counts.

### The typed-function recipe

A script that wants one typed answer from a model, with no side effects, sets
the same few options on every call:

1. Tools off: `policy=Policy(tools=frozenset())`. The command line is `--tools none`.
2. The schema: `schema=`, or `--schema FILE`.
3. Turns: `max_turns=2` or more, so a failing answer still has its correction turn.
   With 1, a failing answer ends the run with status `error` and `stop_reason`
   `max_turns`, after one more request.
4. Constrained decoding: `structured_output="json_schema"`, on a transport that
   declares it. Both `make_transport` rails do. The command line is
   `--structured-output json_schema`. Constrained turns are sent without tools,
   which is what this recipe wants.
5. Constant instructions in the system prompt (`system=`, or `--append-system`
   on the command line), and the varying item in the prompt. Constant text
   comes first and the varying item last, so the request prefix stays
   cacheable across calls.
6. Rules the schema cannot express go in `check=`.

The worked example classifies a support ticket. It uses the replay transport,
so the structured-output option is left out, as the previous section explains.

```python
import asyncio
from nare import Policy, ReplayTransport, new_session, run
from nare.schema import check_supported

SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"enum": ["bug", "feature", "question"]},
        "order_id": {"type": "integer"},
    },
    "required": ["label", "order_id"],
    "additionalProperties": False,
}
KNOWN_ORDERS = {42, 77}

def check(answer):
    if answer["order_id"] not in KNOWN_ORDERS:
        return [{
            "code": "unknown_order",
            "location": ["order_id"],
            "message": f"order {answer['order_id']} does not exist",
            "guidance": "use an order id that the ticket names",
        }]
    return []

async def classify(transport, ticket: str):
    check_supported(SCHEMA)
    session = new_session(ticket)
    async for _ in run(session, transport=transport,
                       policy=Policy(tools=frozenset()),
                       schema=SCHEMA, check=check, max_turns=2):
        pass
    return session

async def main() -> None:
    transport = ReplayTransport({"replies": [
        {"text": '{"label": "bug", "order_id": 9}'},   # fails the check
        {"text": '{"label": "bug", "order_id": 42}'},  # the correction passes
    ]})
    session = await classify(transport,
                             "Order 42 arrived broken. Please send a new one.")
    assert session.status == "done"
    assert session.output == {"label": "bug", "order_id": 42}
    assert len(session.schema_correction_log) == 1

asyncio.run(main())
```

### Diagnose before admission

`run(..., schema=SCHEMA, diagnose=diagnose, check=check)` can report independent
structural and domain errors together. `diagnose` receives a detached parsed
candidate, even when it fails the schema, and optionally a detached list of read
records. Like `check`, it may be asynchronous and returns errors or an empty
result. It must be pure and handle arbitrary JSON shapes; it must not normalize
the candidate or perform admission effects.

Nare combines these errors with the strict schema errors in the existing
correction pass. There is no additional correction allowance. `check` runs only
when both are clean, and remains the admission step. Exceptions end the run.
Malformed or duplicate-key JSON, incomplete replies, tool turns and summaries
never invoke diagnostics. The callback itself is not serialized; a caller
resuming a session must supply the same diagnostics contract, just as with
`schema` and `check`.

### What to put in --append-system

`--append-system` has no library argument. The library takes one `system=`
string on `make_transport`, so join the parts yourself. The command line
builds its prompt the same way, by joining its default and this text with a
blank line. Put in the text what the model cannot read off the repository:

- Commands to run, exactly, such as `uv run pytest -q tests/test_x.py`.
- Conventions that are not standard for the stack, such as "migrations are
  append-only; never edit one that has shipped".
- A role, when the caller needs one.

In a caller's `--append-system`, leave out a repository overview, a directory
tree, and a generated AGENTS.md. Gloaguen et al. ([arXiv:2602.11988](https://arxiv.org/abs/2602.11988)) found
that repository context files did not raise task success on average, raised
inference cost by over 20%, found that the instructions in them are well
followed, and found that repository overviews are not helpful. Lulla et al.
([arXiv:2601.20404](https://arxiv.org/abs/2601.20404)) found AGENTS.md files
associated with a lower median runtime and fewer output tokens, at comparable
task completion. The second is a correlation across pull requests, not a
controlled comparison, so the guidance here rests on the first.

Keep the text short and the same on every call. It is part of the request
prefix, so changing it between calls misses the prompt cache. A resume without
a system option sends the prompt the session recorded.

That advice is for a caller building a `nare run` prompt. A person's project
instructions belong in the project's own AGENTS.md (or CLAUDE.md), which the
person-facing forms read on their own ([Project instructions](#project-instructions)).
The findings above still say what makes such a file useful: commands and
conventions the model cannot read off the repository, not an overview of it.

### Project instructions

`nare`, `nare "<task>"`, `nare -p` and `nare exec` add the project's
instructions to the system prompt, after it and before `--append-system`:
`$NARE_HOME/AGENTS.md`, then one file per directory from the project root (the
nearest directory above with `.git`, else the working directory) down to the
working directory, outermost first: `AGENTS.md`, or `CLAUDE.md` where a
directory has no `AGENTS.md`. Their total is capped at 32 KiB; a cut ends with
`[nare: project instructions cut at 32 KiB]`. A `progress` event names the
files, with `detail.project_instructions` as `{"files": [...], "bytes": N,
"truncated": false}`. `--no-project-instructions` leaves them out.

A project's file is read where it really is. One that resolves, through a
symbolic link, outside the project root is skipped, never read, and the
directory's `CLAUDE.md` is tried in its place: the event's text says so, and
`detail.project_instructions.skipped` lists each as `{"file": "<path>",
"reason": "outside the project"}`. When every file is skipped, the event still
comes, with `"files": []`. A link that stays inside the project root loads as
usual; in a git submodule the root is the submodule's own, so a link up into
the superproject is skipped. `$NARE_HOME/AGENTS.md` is read wherever it
points (a link into a dotfiles checkout, say), since only the person writes
`$NARE_HOME`. Each file is read only as far as the cap needs.

`nare run` never reads them, so a caller's prompt is exactly what it sent and
its runs stay deterministic. `nare run --project-instructions` opts in, with
the same files, order, cap and event. A resume sends the system prompt the
session recorded, instructions included, unless a system option replaces it:
the instructions are not added to the record again, so any number of resumes
sends the same prompt (#348), and no event names the files, since none were
added. The instructions are fixed when the session starts: a session started
without them (by `nare run`, or with `--no-project-instructions`) resumes
without them, and an edit to AGENTS.md reaches a resume only through a system
option. A resume given one (`--append-system-prompt`, say) builds the prompt
from the flags as a new run would, with the instructions read again, once,
unless `--no-project-instructions` leaves them out.

Related fixes: [#142](https://github.com/ViviDynamics/nare/issues/142) imports
the MCP client only when a run configures MCP servers, which shortens startup.
[#139](https://github.com/ViviDynamics/nare/issues/139) keeps the wrap-up text
out of a run with no tools, so a tool-free request does not depend on the turn
count. [#144](https://github.com/ViviDynamics/nare/issues/144) sends the schema
at decode time on the anthropic rail.

### On Windows

The part of the library that needs no shell works on Windows. The command line,
the terminal UI and the installer do not support it.

These work, and CI runs them on Windows:

- `import nare`, and `run` and `step` with `ReplayTransport` or a provider over
  HTTP.
- Caller tools in-process, sync and async, and cancelling a run.
- `read`, `search` and `edit`, `require_read` and `max_tool_repeats`. `write`
  and `edit` save every line with a Windows line ending. The check that a file
  has not changed since it was read resolves the path and then reads the file,
  in two steps, because Windows has no open that refuses links.

These need a Unix system. Each is refused with a `ValueError` that reads
`<feature> is not supported on Windows`, before a model call, a process or a
lock:

| Feature | Refused when |
| --- | --- |
| The `bash` tool and its sandbox | The `Policy` is built. `Policy()` allows `bash`, so pass `tools=` without it |
| Command tools, check commands and verify commands | They are built from their configuration |
| MCP sign-in (`auth` on a server) | The `Server` is built, and at `logout` |
| The shared capacity queue (`SharedStore`) | It is built. A `LocalStore` works |
| `require_unchanged`, `report_test_changes`, `test_patterns` and `protect_tests` | `run` starts |

MCP servers without sign-in are not refused, but nothing tests them on Windows.
File modes such as 0600 have no effect there, so a saved session has the
permissions of its folder.

## Bash timeouts

Each Bash call has a positive integer timeout in seconds, defaulting to 120.
Nare rejects zero and negative timeouts before approval or execution.
`--bash-max-timeout` (`NARE_BASH_MAX_TIMEOUT`, or `Policy(bash_max_timeout=...)`)
caps both explicit and default timeouts at 600 seconds unless configured.
A clamped call reports both durations in the tool result. This limit applies
per call, independently of the run deadline. `nare contract` describes it
under `bash_max_timeout`.

## The bash environment

`bash` runs with nare's environment minus the provider credentials nare reads
for its own requests: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`OPENAI_API_KEY`, `VANIK_API_KEY`, `VANIK_STAGING_API_KEY`, and on the
bedrock rail the AWS credential variables:
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`,
`AWS_SECURITY_TOKEN`, `AWS_BEARER_TOKEN_BEDROCK`, `AWS_WEB_IDENTITY_TOKEN_FILE`,
`AWS_CONTAINER_AUTHORIZATION_TOKEN` and `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE`.
Withholding is by variable only. The files those last two variables name, the
shared credential and SSO cache files, and the instance metadata endpoint are
not environment and stay reachable from a command the model writes, so a
bedrock run in a pod or an instance still exposes its role to bash. Use a
narrower role for a run whose model should not reach it. A command the model writes, `env` included, does not see
them, so neither the transcript nor an instruction planted in a file the model
reads can reach them. This is the same rule as for MCP stdio servers above:
no child process nare starts inherits the model API keys. Every other variable
is passed through unchanged. A key `nare auth login` stored is in no
environment at all: nare hands it to the provider client directly, so no child
process sees it, even under `--bash-credentials`. A credential a later transport reads joins the
list, and `nare contract` prints it under `bash_env.withheld`.

A task that needs a key in the shell opts in:

    nare run --yes --jsonl --bash-credentials "publish the package"

The opt-in is recorded in the session's policy as `"bash_credentials": true`,
so a run that handed the shell its keys says so afterwards. Library callers
pass `Policy(bash_credentials=True)`. Without the opt-in the policy has no
`bash_credentials` key. Redaction is unchanged: it still applies to every
event, and this removes the keys at the source instead of relying on it.

Withholding is not a sandbox. A command can still read files, the network and
anything else the environment gives it; confining those stays the caller's job.

## Bash command rules

A policy can allow or deny a `bash` command by pattern, so a caller can allow
`git diff *` without allowing every command. `--bash-allow PATTERN` and
`--bash-deny PATTERN` set them on the command line, repeatable; the library
takes `Policy(bash_allow=..., bash_deny=...)` as frozensets of patterns. A
pattern is matched as follows.

- `*` matches any run of characters, including none and spaces. `?` matches one
  character. Every other character matches itself, so `.` is a dot.
- A command is matched as bash reads its words after quote removal, joined by
  one space: `'git' diff` is `git diff`, and `"echo" ok` is `echo ok`.

A line is split into simple commands at `&&`, `||`, `|`, `|&`, `;` and `&`. A
line is **unreadable** when the lexer cannot read it: it contains `(` or `)`
outside quotes, `$(`, a backtick, a process substitution, a heredoc or here
string, a newline, an unterminated quote, or a brace sequence such as `{1..3}`.

**Deny wins, and it holds under `--yes`.** A deny is checked before any
approval, so a matching call is refused without the approver being asked. Deny
patterns ignore case, since a case-insensitive filesystem runs `ECHO` as
`echo`. A deny is checked on every tail of every simple command: each run of
its words from any word to the end, the same with a first word's directory
removed (`/usr/bin/rm x` is `rm x`), and the same with a trailing space, since
`xargs rm` takes its arguments from stdin and a bare `rm` is `rm` with arguments
to come. So `xargs rm`, `find . -exec rm {} \;` and `time rm x` all match
`rm *`.

**Under a deny, every word must be plain.** A word is plain when bash would
read its unquoted characters as themselves: no `$`, glob (`*`, `?`, `[`), brace,
tilde or `!`. A line with any word that is not plain is refused, since bash
turns it into names this check cannot see. A line is also refused when it
cannot be read (see the lexer rules above), when its first word holds an `=`
(a variable assignment, which may name the program), or when it reads a file of
commands: `.`, `source`, or a shell given no command string (`sh script.sh`,
`echo 'rm x' | sh`). Redirections are not commands, so `> file rm x` is checked
as `rm x`.

A **runner** is a program that runs another program, or a string of commands,
or whose arguments name one: the shells, `eval`, `env`, `xargs`, `find`,
`sudo`, `nice`, `timeout`, `exec`, `command`, `busybox`, `git` and a few more
(the list is `nare.bash_rules`). For a runner a deny also reads its arguments:
each argument is read again as a command line, and each character run of it is
checked, so `sh -c "rm x"`, `env -S'rm x'` and `bash -e -c 'rm x'` match. A
shell's `-c` must come before any operand, and a long option such as
`--rcfile` is refused, because its operand would be a file that runs unseen.

A runner's argument that contains a backslash is refused, since a runner such as
`env -S` unescapes its string itself. A word's text after any `=` is also read
as a command, so an option that names a program, such as `--to-command=rm x`,
is checked.

A deny refuses, rather than guesses, every line it cannot check, and says which
patterns refused it.

**Allow is narrow.** A call is allowed without asking only when the line is
readable, every simple command has plain words (no `$`, glob, brace, tilde or
other expansion) and no redirection, and every simple command matches an allow
pattern as a whole. `git diff --stat && touch x` is therefore allowed only if
`touch x` also matches an allow pattern. An unreadable line, a redirection, or
an expansion is never allowed by a rule and goes to the approver as before.
An allowed call runs without the approver, and the approval rules that ask
before destructive git commands or writes outside the root do not apply to it:
the pattern is the caller's grant. The root and credential rules still apply.

A call that no rule decides follows the approval rules as before, including
`--yes`, which approves it.

**What a pattern does not do.** A pattern matches the words as spelled. It does
not know a program's options: `git push *` does not match `git -C dir push`, so
a deny meant to stop pushes is written `git * push *`. A deny sees only what the
line spells out. It does not read environment variables that name a program,
set in the line or inherited, such as `GIT_EXTERNAL_DIFF`, `PAGER`, `EDITOR` or
`BASH_ENV`; an assignment in front of a command is refused, but `export` and
the environment the run started with are not. A program that runs commands from
its own code, or from a file it was given, is not read: `python -c`, `perl -e`,
`make`, `npm run`, `docker exec`, and any script run by a program that is not a
shell or a listed runner. Rules are not a sandbox: confining what a command can
reach stays the caller's job.

**The session record.** Each call a rule decides adds a `progress` event with
`bash_rule: {"tool_use_id", "effect", "patterns"}` and the same record in the
session's `bash_rules` list, in call order. `effect` is `allow` or `deny`, and
`patterns` lists the rules that decided it (one for a deny; for an allow, the
rules that covered each command). The command text is never recorded. A session
that set rules records them under its policy as `"bash_allow"` and
`"bash_deny"`, sorted lists, and a policy with no rules has neither key.

The rules add flags, a session field with a default and keys under the recorded
policy, so the contract version stays the same ([What changes the version](#what-changes-the-version)).

## Added roots

    nare run --yes --jsonl --root ./checkout --add-root /cache/toolchain "..."

`--add-root PATH` (library: `Policy(extra_roots=(...))`) adds a directory that
`read`, `write`, `edit`, `list` and `search` may resolve into, alongside
`--root`. It is repeatable. An added root follows the rules the root does: a
path is resolved, following symlinks and `..`, before it is checked, so a link
in an added root that points outside every root is refused, and so is a path
that climbs out of one with `..`. A link from one root into another is allowed.

`--root` keeps its meaning. It is the base for relative paths and the working
directory `bash` runs in. An added root never changes either: a relative path
still lands under `--root`, so the model names a file in an added root by its
absolute path. `list` and `search` show such a path absolute, which is what
`read` accepts. nare does not tell the model which roots it has, so name the
added roots in the prompt; a refused path's error names them.

- `--add-root` needs `--root`. Without it, `nare run` exits 2 and names both
  flags; the library raises `ValueError`. A path that is not a directory exits 2.
- Under `--bash-sandbox` an added root is writable like the root, it must not
  hold a credential location, and an added root of `/` is refused
  ([Bash sandbox](#bash-sandbox)).
- Read requirements accept a path in an added root, given absolute
  ([Read requirements](#read-requirements)).
- The session records the added roots under its policy as `extra_roots`, a
  list of the paths as given. A session without the flag has no such key.

Added roots are read and write. A read-only mode is not offered.

## Pinned roots

`--root` and each `--add-root` are resolved once, when the run starts
(library: when the `Policy` is built), following any symlink in the path
given. Everything that confines to the roots, or runs in one, uses those
resolved paths for the whole run: the file tools' path check, the directory
`bash`, caller tools (`--command-tools`) and `--check-command` run in, and the
`--bash-sandbox` profile. A root given as a symlink is pinned to the directory
it pointed at then, and pointing the link elsewhere later changes nothing.

Before every tool call, and again just before an approved call runs, nare
checks that each root still resolves to its pinned path and is still a
directory there. A root that was removed, renamed away, or replaced by a link
or a file (or whose path leads elsewhere because a folder above it changed)
stops the run:

- The call is not run. Its result is an error naming the root, and so is the
  result of every later call in the same turn. A refused call does not count
  toward `--max-tool-calls`.
- The run ends `error` with `stop_reason` `root_replaced` (kind `failure`) and
  exits 1: after the turn that saw it, before the next model call, or before a
  final answer is accepted, whichever comes first. An answer that arrives
  after the replacement is not accepted, and `--check-command` does not run.
- The stop holds for the rest of the process, even if the root is put back.
  In a session a person continues (the TUI, or `nare "<task>"` at a plain
  terminal), every later prompt stops the same way.

The path is what is pinned, not the folder: a folder made again at the same
path is confined as the first one was.

Under `--bash-sandbox` a confined command cannot remove or rename the root, an
added root, or a folder between two roots (a folder inside one root that holds
another), so it cannot replace one in the first place
([Bash sandbox](#bash-sandbox)). Everything inside a root stays removable and
renamable. The pin covers what else could replace a root: `bash` without the
sandbox, a caller tool, or a process outside the run.

A new invocation pins the roots as they are when it starts. Check the roots
before resuming a session that stopped with `root_replaced`: a resume given
the same `--root`, now a link, follows it.

## Bash sandbox

`--bash-sandbox` (library: `Policy(bash_sandbox=True)`) runs each `bash`
command under the operating system's own sandbox. It is off by default. Without
it, `bash` is confined by nothing but the container around nare, and the
pattern rules above are not a sandbox.

    nare run --yes --jsonl --root ./work --bash-sandbox "fix the failing test"

What a confined command may do:

- **Write** only inside `--root`, each `--add-root`, and a private temporary
  directory made for that call. `TMPDIR` points at it, and it is deleted when the call returns.
- **Not remove or rename** `--root`, an `--add-root`, or a folder between two
  roots. The roots are pinned when the run starts, and a root replaced anyway
  stops the run ([Pinned roots](#pinned-roots)).
- **Read** anything the user can read, except the credential locations below.
- **Use the network** not at all, unless `--bash-network` is also given.
- **See** only the environment variables a shell needs: `PATH`, `HOME`, `USER`,
  `LOGNAME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TERM`, `TZ` and `SHELL`, plus
  `TMPDIR`. A variable such as `GH_TOKEN` or a cloud key is not passed on.
  `--bash-credentials` restores the full environment, as before.

The credential locations are denied for reads and writes: `~/.ssh`, `~/.aws`,
`~/.gnupg`, `~/.kube`, `~/.docker`, `~/.azure`, `~/.terraform.d`,
`~/.password-store`, `~/.config/gh`, `~/.config/gcloud`, `~/.config/op`,
`~/.netrc`, `~/.npmrc`, `~/.pypirc`, `~/.s3cfg`, `~/.vault-token`, `~/.pgpass`,
`~/.my.cnf`, `~/.git-credentials`, `~/.config/git/credentials`,
`~/.cargo/credentials` and `~/.cargo/credentials.toml`, `~/.gem/credentials`,
`~/.m2/settings.xml`, and all of `NARE_HOME` (MCP tokens and saved sessions).
On macOS also `~/Library/Keychains` and `/Library/Keychains`, and the
keychain's mach services are refused, so `security find-generic-password`
returns nothing.

**The root must not hold a credential.** `--root`, or an `--add-root`, is
refused when a credential location lies inside it or is it. Otherwise bash could rename a folder that
contains a credential, and read the credential at its new, undenied path.

**Platforms.** On macOS nare uses `sandbox-exec` (Seatbelt). On Linux it uses
`bwrap` (bubblewrap), which needs the `bubblewrap` package and permission to
create user namespaces. Other platforms have no sandbox here.

**Refusal, never a fallback.** `--bash-sandbox` needs `--root`, and it refuses
a root or an added root of `/`. When the platform has no sandbox, or it fails to start (no
`bwrap`, or user namespaces are blocked), `nare run` exits 2 before any turn
and says why. A call made while a sandboxed session runs is refused the same
way and its command never starts unconfined. `--bash-network` without
`--bash-sandbox` is refused too.

**Recording.** A sandboxed session records the profile under its policy as
`bash_sandbox`: `mechanism` (`seatbelt` or `bubblewrap`), `profile` (`confined-2`),
`network`, `writable` (the root, then each added root, as pinned), `private_temp: true`, and `denied` (the
credential locations on this machine). A session without the flag has no
`bash_sandbox` key. `nare contract` reports under `bash_sandbox` whether this
host can confine bash, and why not when it cannot.

**Limits.** These are stated, not hidden:

- Credential folders are masked when they exist at the start of a call. On
  Linux a credential created inside the root during the same call is not
  masked. On macOS the path rule covers it.
- Caller tools (`--command-tools`) and MCP stdio servers are not confined. They
  are programs the caller chose to run, not the model's shell.
- The root, and each added root, is writable in full. Put the work in a
  directory you can throw away.
- Non-file mach services stay reachable on macOS, apart from the keychain
  services above. Anything a process can ask of a system service is still open.
- On Linux the sandbox has no seccomp filter. Kernel attack surface is shared
  with the host.
- Landlock is not used. Where bubblewrap is missing, nare refuses rather than
  switching to a weaker mechanism.
- `/tmp` and `/run` are not the host's. On Linux each is an empty tmpfs, so a
  Unix socket there (an agent socket, a container runtime socket) cannot be
  reached. On macOS writes to `/tmp` are refused. A tool that hard-codes `/tmp`
  fails on macOS. Tools that honour `TMPDIR` work on both.
- Linux masks credential folders by path. A credential folder bind-mounted at a
  second path, outside the masks, stays readable there.

## Tool arguments

Before a built-in tool runs, and before the approval callback is asked about
it, nare checks the call's arguments against that tool's own input schema,
the one the model was shown. A call that fails gets an `is_error` tool result
naming the tool, the parameter and the problem, every problem at once, and
nothing runs:

    bash: timeout: expected integer, got string
    edit: missing required parameter new
    read: unknown parameter lines; read takes path, offset, limit

- An unknown parameter is refused. That includes the keywords nare sets on a
  call itself (the working directory, the evidence base, the bash
  environment), which a model cannot reach.
- An optional parameter sent as `null` is read as absent, since some models
  send every parameter. A required one sent as `null` is a type error.
- `ask` keeps its own reading of `questions` (a bare string is one question),
  so the check never changes when `blocked` is reported; missing and unknown
  parameters are still refused.
- MCP tools are left to their servers, which validate their own input.

A call to a tool nare does not have is an `is_error` result listing only the
tools this session allows (`none` when it allows none), never every tool nare
has, so the model is not offered one it would then be refused.

`edit` compares text with line endings normalized to LF. The replacement
uses the most common line ending in the matched region, or LF when it has
none. Other bytes stay intact. Identical `old` and `new` values are rejected
without writing the file. If `old` is missing but `new` is present, the
error suggests checking whether the edit has already been applied.

A failed `edit` says why `old` did not match, and changes nothing. When `old`
matches with all whitespace ignored, the error says so and shows those lines
of the file, numbered. Otherwise it shows the lines closest to `old`'s first
line, or says no line resembles it. When `old` appears more than once, it
lists the line each occurrence starts on. Excerpts are bounded (10 lines, 200
characters a line, 20 line numbers), and an inexact match is never applied.

Tool arguments that are not a complete JSON object are an `is_error` result
too, on every path that receives them: a streamed turn on either provider, and
an unstreamed openai or anthropic turn. The openai path used to pass `{}` and
run the tool with no arguments. The tool is not run.

Arguments that repeat an object key are refused the same way, with the message
`tool arguments are invalid: duplicate key: <key>; tool not run`, with the path to
the object before the key when the repeat is nested (`scope: duplicate key: file`). An
unstreamed anthropic reply is checked from its raw body, because the SDK
would otherwise keep the last of a repeated key silently. A repeat outside
any tool's input refuses every tool call in that reply.

`nare contract` describes the check under `tool_arguments`, including
`repeated_keys`.

## Answer requirements

A blank free-text reply ends with an error and `no_answer` by default.
A schema still gets its normal correction path.

Use `--require-answer` or `run(..., require_answer=True)` to require at
least one non-whitespace character in the final text. On a completed turn
with no calls, Nare requests a replacement for blank or reasoning-only
replies. A `tool_use` stop without a call also needs a replacement, even if
it included text. A real tool call can still arrive without any text.
Refusals, cutoffs and provider schema failures keep their own handling.

Each rejected turn counts toward usage and turn limits. Nare keeps it out
of the saved conversation, output and caller checks. Streamed progress
may already have appeared. The next turn retains completed tool results.
Each replacement spends one `--max-corrections` allowance (shared by default)
and records kind `answer` with an `answer_correction` progress detail.
Exhaustion ends the run with `error` and `no_answer`. A turn-limit summary
or budget wrap-up cannot start another correction.

The correction is off by default. The option checks for the presence of
text. Use a schema or verifier to check its contents.
`nare contract` describes this option under `answer_requirement`.

## Run controls

These options apply to the current invocation and are off by default.

* `--separate-corrections` applies `--max-corrections` separately to
  `answer`, `schema`, `domain`, `decision`, `reads`, `commands` and
  `verification`. The result's `budget.corrections_by_kind` counts charged
  corrections. `used_schema_corrections` remains their total and can exceed
  the per-kind limit. The rule for free schema corrections is unchanged.
  Turn, cost, token and cutoff limits still apply across the whole run.
* `--max-tool-repeats N` stops at the Nth matching unsuccessful call,
  nonzero shell exit, unchanged file write or edit, or read with identical
  path, range and output. N must be at least two. Assistant prose and call
  IDs do not count. Alternating calls can reach the threshold. A successful
  command, external tool or content-changing edit clears the counts. Later
  calls in the same turn get error results without running. The run ends
  with `tool_repetition`. Leave this off for deliberate polling.
* `--report-test-changes` compares file contents, permissions and link
  targets across the root and added roots. It covers conventional test and
  spec filenames, `.feature` files, and files under `tests`, `test`, `spec`,
  `specs` and `__tests__`. It skips version control directories, virtual
  environments, `node_modules` and common Python caches. It never follows
  symlinks. `--test-pattern GLOB` adds a case-sensitive pattern matched
  against the entire root-relative path with Python `fnmatchcase`. A star
  can cross directories. Repeat it to add more patterns.
* `--protect-tests` refuses built-in edits and writes to matching paths,
  including new files. A detected indirect change or a failed comparison
  stops the run with `test_changes`. This check does not sandbox or roll
  back shell or external tools. It cannot see a temporary change restored
  within a single call. Use a separate workspace for untrusted operations.

Both test protection and extra patterns imply reporting. With reporting
enabled, the result and session include `test_changes`, an empty list when
nothing changed. Each record contains `path`, `change` (`created`,
`modified` or `deleted`) and `tool_use_ids`. Added roots use a
`root[1]/` prefix starting at one. The IDs mark calls after which Nare
observed a change. A concurrent writer can affect the comparison. A
`progress` event also carries nonempty changes. No model follow-up is needed.

### Saved output

`--save-tool-output` saves redacted text when a shell or external tool
result exceeds the normal 30,000-character preview. The session's
`tool_outputs` dictionary holds up to 4,000,000 characters in total and
deduplicates identical output. The preview indicates when storage is full.
Nare stores stdout followed by stderr. Retrieval uses the handle in the
preview as the exact `path` of a `read` or `search` call. Both operations
still require the corresponding permission and approval. Neither produces
workspace read evidence. `read` takes a zero-based `offset` and a `limit`
in rows. Rows wrap after 2,000 characters so a long line remains accessible.
`search` takes a regular expression in `pattern` and can return a cursor.
The handle is local to the session and never resolves to a filesystem path.
Enable the option again on resume to retrieve saved output. The session
file contains the saved text. Redaction cannot recognize every secret.

### Model discovery

`nare doctor --json` returns `models` in argument order. Each entry has a
provider, model, `ok` and either an initialization error class or checks
for `streaming`, `structured`, `tools` and `continuation`. A failed tool
probe skips continuation. The report includes available limits without
printing raw provider errors or credentials. Exit 1 means at least one
model failed. Bad arguments exit 2.

OpenAI-compatible and Anthropic gateways share successful context
lookups by gateway and model. The Vanik providers look up the encoded
model ID under `/models/` and cache successful limits per client. The `capabilities` progress detail records advertised limits,
requested settings and sent settings. Missing model metadata leaves
caller limits in effect. A discovered combined context window reserves
the requested output allowance after clamping it to the published limit.

A transient model metadata failure can trigger one more GET after 100 ms.
A longer provider retry delay up to one second sets the wait. Longer or
unrecognized hints and explicit Vanik refusals skip this retry. These
lookups never count as model turns or paid retries. A failed lookup can
use the caller's limit or 32,000 tokens and is retried on the next run.
When a lookup recovers or falls back, progress and the JSON result carry
`context_discovery` with the outcome, reason, attempt count, effective source
and tokens. No provider response bodies are included.

## Decision checks

    nare run --require-decision --root . --tools read,list,search,edit,write,ask "Increase the timeout."

Use `--require-decision` or `run(..., require_decision=True)` to check
three common sources of mistakes before a batch of tools runs.

* A numeric setting needs a target, an explicit amount, a delegated choice
  or a single matching requirement in a file the model read. A current value
  alone leaves the choice open. An unanswered setting survives resume.
* For a request to remove one helper, Nare looks for named function
  declarations and references in files the model reads. Multiple plausible
  targets call for a question. Name the helper to resolve the choice.
  A whole-file replacement needs a complete read. The single-removal
  restriction carries over to the reply on resume. For a single file,
  common shell deletions such as `rm` cannot expand to a list or a glob.
* Existing conventional test files require permission in the current
  prompt. A request to make tests pass grants none. New files and exact
  identifier replacements for a requested rename are allowed.

The model can call `ask` alone to block with a question. Include `ask` in a
custom tool set to allow this. A plain reply that reports an unresolved
test conflict also calls for a question. A premature final answer spends a shared
`--max-corrections` slot with kind `decision`. Exhaustion ends with
`decision_required`. Set the option again on resume. A previous test-edit
grant and text in a tool result cannot authorize changes on resume.

These are English-language heuristics. They recognize literal assignments,
common function declarations and direct mentions of test paths in shell
commands. They cannot prove a function is unused or detect arbitrary
indirect changes by a shell or external tool. Use a restricted tool set and
`--require-unchanged` for files that must survive unmodified. Approvals
and the existing tool policy still apply.

## Command requirements

Use `--require-commands` or `run(..., require_commands=True)` to hold the
answer until the model has run the requested command or series. The option
is off by default. It needs the `bash` tool and one recognized instruction
in the current prompt. Nare rejects an unsupported prompt or missing tool
before the run. Supply the instruction again when resuming. Saved history,
tool results and extra context piped alongside a task cannot set the check.

### One exact command

    Before changing anything, run exactly 'python -m pytest -vv' with a timeout of 4 seconds. Investigate the hang.

Use `run exactly` or `execute this exact command` followed by one line in
single quotes, double quotes or backticks. Use a delimiter that does not
appear in the command. A timeout directly after the command specifies the
separate bash timeout in positive whole seconds. Say `first` or
`before editing` to require the command before other actions. Reads and
questions can still precede it. Otherwise unrelated setup is allowed.

### Numbered commands

    Run python inspect.py N for each N from 1 through 6, one at a time.
    Read all results before writing. Save the matching lines in order.

Use a plain command with a single letter as the last argument and an
ascending range of nonnegative integers. Write `from ... through` or
`from ... to`. Say `separately` or `individually` for distinct calls
that may share a turn. Say `one at a time` or `one by one` to wait for
each result. Nare reports the next expected command after each batch.
Asking to read the results before writing holds `write` and `edit` until
the final result has returned. A separate reminder then asks the model to
preserve the requested format. Nare does not check the resulting file.

When compaction elides a successful numbered command's long output, Nare
can keep up to the first and last 128 characters after redaction. Excerpts
stay in their original tool results and share a limit of 4,096 JSON-encoded
characters. They can disappear when space runs out. A summary can also
replace them. Save important output separately if you need it in full.

### What counts

Nare checks the whole turn before approval. A common variation such as
an added pipe, redirect or shell loop can cause the whole batch to be
refused. The model must supply the commands. Checks never run, rewrite or
approve them. A refusal does not count. An actual timeout, signal or
nonzero exit counts as an attempt, so the model can investigate without
repeating a potentially destructive command. A completed requirement no
longer restricts subsequent diagnostics.

This is a heuristic for English prompts and common shell forms. It can miss
equivalent invocations, and cannot prevent writes through other tools or
arbitrary shell code. Use permissions, sandboxing and independent checks
for those purposes.

An early final answer spends one `--max-corrections` allowance shared with
read, schema and work checks. The next turn has tools available. Once exhausted,
the run ends with `commands_required` and status `error`. On a checked run,
only an accepted final answer publishes structured output. Corrections
have kind `commands` and a `command_correction` progress detail.
`nare contract` describes this option under `command_requirements`.

## Work verification

    nare run --root . --jsonl --require-unchanged tests/test_parse.py \
      --verify-command '["python3", "-I", "/opt/checks/parse.py"]' \
      "Fix the parser. Leave the existing tests unchanged."

Both options are off by default. They work independently with plain text or
structured output. Nare checks an otherwise acceptable answer after command,
schema and read requirements. A question or turn-limit summary gets no verdict.

Repeat `--require-unchanged FILE` to name several existing regular files
relative to the primary root. Nare compares file contents and permission
bits with the start of this invocation. It rejects symlinks in the path.
A missing, unreadable or changed file fails the check and holds the verifier.
Nare checks the files again after the verifier returns. This checks final
state only. It cannot prevent temporary edits or restore a file.

`--verify-command` takes a JSON array of nonempty strings. Nare starts it
in the working root without an implicit shell, with provider credentials
removed. It receives one JSON object on stdin with `answer` (plain text or
the parsed schema answer) and `reads` (the read records). Exit zero passes.
A normal nonzero exit supplies a redacted, bounded diagnostic from stderr
or stdout for repair. A launch failure, signal or timeout ends the run with
`error` and a null stop reason. `--verify-timeout` defaults to 30 seconds
per attempt. A separate [`--check-command`](#a-check-from-the-command-line)
still requires a schema.

Choose a trusted, read-only verifier. Nare rejects arguments naming existing
files under the working root or added roots at setup and again before launch.
That check cannot protect dependencies, interpreter imports or code under
test. Keep the verifier and its dependencies outside the model's write access
and isolate untrusted code. Diagnostics can reach the model.

In Python, pass `run(require_unchanged=["tests/test_parse.py"], verify=check)`.
The callback receives the answer and optionally a second positional argument
with read records. It can be synchronous or async. Return a list of errors
as for a [caller check](#a-check-from-the-command-line), or `None` for success.
Raising an exception ends the run as a verifier error.

Each failed check spends one shared `--max-corrections` allowance, with
tools available for repair. Every new candidate must pass fresh checks.
Exhaustion ends the run with `verification_failed`. An invocation that
requires work verification withholds any earlier structured output.
Progress events and the transcript may include rejected candidates.
Only an `output` event publishes an accepted answer.

For a checked invocation, require both `status: done` and
`verification.status: passed`. Other verdicts are `unchecked`, `failed`
and `error`. A completed check records `check` (whether the verifier ran),
`required_unchanged` and `changed`. Events report verdicts in
`detail.verification`. A later tool turn resets the verdict. The Python
session holds the current verdict in memory. Saved sessions carry no verdict,
file snapshot or verifier. Supply the options again on resume.
`nare contract` describes this feature under `work_verification`.

## Recovering from a shell timeout

The `bash` tool's `timeout` is in seconds and defaults to 120. When it
expires, Nare kills the shell's process group and allows up to one more
second to drain the output pipes. The model receives an `is_error` result
starting with `TimeoutExpired:` and the time limit. Each available stream
includes up to 2,000 characters of partial output, with [redaction](#the-redaction-rule-set)
applied before keeping the beginning and end. Buffered output or a child
holding a pipe open can leave no diagnostics.

The result warns that the command may have changed files. For a recognized
pytest command it also suggests inspecting fixtures and isolating one test
with a traceback timer. Nare never retries the command automatically.
A program that exits with code 124 has an ordinary exit status. The tool
timeout is independent of provider retries and the whole-run deadline.

## The tool output cap

Every tool result's text is held to 30000 characters (`nare contract` prints
it as `tool_output.max_chars`, and as `navigation.max_output`). How a long
result is cut depends on the tool, so the model keeps the part it needs:

- `bash` caps stdout and stderr apart, within that total together. A stream
  that fits in half of it is kept whole, and the other gets the rest, so a
  flood of stdout cannot push stderr out. A stream over its share keeps its
  head and its tail, because test runners and compilers print their verdict
  last. A marker in the middle says how much was cut and how to see the rest:

      [... 12,345 characters of stdout cut here; to see all of it, redirect the output to a file and read that with offset and limit ...]

  The status line (`exit N`) and any `[still running: ...]` line sit outside
  the cap.
- An MCP result keeps its head and its tail in the same way, with a marker
  naming `the result`.
- `read` keeps its head-first cut, since paging covers the rest. A read that
  stops before the end of the file, at `limit` lines or at the cap, ends with
  a notice after the returned text:

      [lines 1 to 2000 of 3000; continue with offset=2000]
      [truncated at 30000 chars, partway through line 7: lines 1 to 7 of 90; continue with offset=7]

  A read that reaches the end of the file has no notice. The notice is not
  file content: [read evidence](#read-evidence) still describes exactly the
  lines and bytes returned before it.
- `list` and `search` pages never reach the cap; a page ends early instead,
  with a cursor.

`nare contract` names each rule under `tool_output`: `bash` is
`head_and_tail_per_stream`, `mcp` is `head_and_tail` and `read` is
`head_then_continue_notice`.

## Request timing

Each `cost` event's `detail.timing` says how long its one model request took,
in seconds, so a caller can size a deadline or compute a decode rate without
reading event timestamps (which say when an event was built, and on an
unstreamed turn all arrive together):

```json
{"type": "cost", "detail": {"input": 10, "output": 5, "...": "...",
  "timing": {"headers_seconds": 0.21, "first_token_seconds": 0.84, "total_seconds": 3.1,
             "generation_seconds": 2.26}}}
```

| Field | From the request being sent to |
| --- | --- |
| `headers_seconds` | the response headers |
| `first_token_seconds` | the first streamed chunk carrying generated content: text, reasoning or a tool call. A role-only chunk, `message_start`, an empty block start and a signature are not content. A turn that only calls tools streams no `progress` delta, but its first tool-call chunk is timed |
| `total_seconds` | the last byte of the response, or where nare stopped reading a reply it cut off for [repetition](#cut-off-replies) |
| `generation_seconds` | not from the send: `total_seconds - first_token_seconds`, the window the request's `output` tokens were decoded in. Null without both, and on a reply stopped for repetition, which never got its final usage, so its `output` would not pair with the window |

The clock is monotonic and read inside nare, around the HTTP request alone.
Everything nare does itself comes before the request is sent or after its last
byte, and is not in these numbers: compaction (a summary request is its own
request, with its own `cost` event and timing), admission and capacity slot
waits, capacity queue waits, retry backoff, and failed attempts. A retried
request reports the timing of the attempt that answered; the waits before it
are the `retry` and `capacity` events' own. On a streamed turn, `total_seconds`
includes handing each delta on as a `progress` or `thinking` event, which nare
does between chunks.

A time a rail or mode cannot measure is null:

| Rail | `--stream` | `headers_seconds` | `first_token_seconds` | `total_seconds` |
| --- | --- | --- | --- | --- |
| openai, anthropic, bedrock | yes | measured | measured | measured |
| openai, anthropic, bedrock | no | measured | null: the body is one response, with no first token apart from the rest | measured |
| vanik, vanik-staging | either | measured | measured: every request is streamed on the wire | measured |
| fake (`--replay`) | either | the reply's `timing`, else 0 | the reply's `timing`, else 0 with `--stream` and null without | the reply's `timing`, else 0 |

`generation_seconds` follows from the other two on every rail. A summary
request is sent with `turn()`, which a streaming rail streams, so under
`--stream` it has a first token too.

`timing` itself is null on a request whose transport measured nothing, which
is a caller's own transport in the library unless its `Reply` sets `timing` to
a `nare.Timing`. A request's decode rate is its `output` over its
`generation_seconds`.

The `result` line sums this invocation's requests as `request_timing`. It is
per invocation, unlike `retries`, and is never saved in the session file:

| Field | Meaning |
| --- | --- |
| `requests` | Model requests that answered, one per `cost` event, summary requests included |
| `timed` | Those whose `timing` was not null |
| `headers_seconds`, `total_seconds` | Sums over the requests that measured each; null when none did |
| `first_tokens` | Requests with a `first_token_seconds` |
| `first_token_seconds` | Their sum; null when there are none. The mean time to first token is this over `first_tokens` |
| `generation_seconds` | The sum of the requests' `generation_seconds`; null when none has one |
| `generation_output_tokens` | Those requests' `output` tokens, so the run's decode rate is this over `generation_seconds` |

`nare contract` advertises the event field, the result field and what each
rail measures under `request_timing`, so a caller gates on it rather than on a
release number. All of it is additive and keeps the contract version.

## Streaming model turns

```sh
nare run --yes --jsonl --stream --provider openai \
  --model YOUR_MODEL --base-url https://YOUR_PROXY/v1 \
  --budget-tokens 50000 --session review.json "review the patch"
```

`--stream` is opt-in on both OpenAI-compatible and Anthropic transports. Library
callers construct a transport with `streaming=True`; `run()` emits live
`progress` and `thinking` events while the model turn is still running. Direct
`transport.turn()` still returns the same completed `Reply` as nonstreaming.
The additive flag and streaming event timing keep the contract version.

Live text is buffered at word boundaries so a secret split across provider
chunks reaches the same redactor as a whole secret. An unfinished word or
credential assignment can wait for another chunk or the end of the stream.
Events carry sanitized text; raw provider deltas are not JSONL events.

Tool calls are assembled from deltas and dispatched only after the reply is
complete, using the existing allowlist and approval. Incomplete or nonobject
JSON arguments return a named tool error without invoking the tool, even if
a provider marks its stream complete; reported usage is retained. Usage is normalized once
from final provider usage, including disjoint cache counts; repeated usage
snapshots are not added together. Cost uses the same price configuration as
nonstreaming, but a stream's cost headers arrive before final usage and are
ignored; a streamed openai-rail reply from a LiteLLM proxy reports its cost
through `usage.cost` on the final usage chunk instead (see
[Budgets and partial results](#budgets-and-partial-results)). Session
transcripts and final outcomes are the same for equivalent streamed and
nonstreamed replies.

OpenAI-compatible streaming requests ask for `stream_options.include_usage`.
Missing final usage is a provider failure. A missing completion marker
or a missing stop reason (even on a nonstreaming reply) follows the stream
retry policy. A new, unrecognized stop reason still produces a warning.
Anthropic streaming requires `message_stop` and final output usage. Streaming
permits Anthropic output limits above the SDK's nonstreaming ceiling; retain
provider/model output limits and require max output to exceed a
`--thinking-budget`.

Budget enforcement remains **after each complete step**, including tool
results. Streaming does not make the cumulative ceiling strict: the crossing
turn can overshoot, and done/blocked wins exactly as in nonstreaming. Actual
usage remains visible on completion. After a budget stop there is no subsequent
model call.

A dropped stream is never resumed mid-turn. Within the retry budget the whole
request is resent (see
[provider retries](#provider-retries-and-the-request-timeout)); the abandoned
attempt's text has already gone out as `progress`, and the `retry` event marks
where the next attempt's text starts. When the budget is spent, already
emitted progress and completed transcript turns remain available; incomplete
tool arguments are never dispatched, and an incomplete assistant turn is not
saved as a completed turn. A stream abandoned after generation starts
marks usage incomplete, including partial tool arguments with no visible text. Under a USD budget that also prevents an automatic resend. Callers capture
JSONL to retain live progress and can resume the completed transcript explicitly.
Schema-valid output from previous completed replies remains available.

Streaming helps an idle proxy only while the provider sends bytes frequently
enough, including SSE heartbeats. A provider that sends nothing before the
proxy's deadline can still time out. Offline actual-CLI tests use a loopback
proxy that enforces a 0.3-second idle window: nonstreaming gets HTTP 524, while
both streaming rails emit progress before finalization and survive a 0.75-second
withheld completion with heartbeats. This is conditional traffic evidence, not
an assurance about every model/proxy combination.

## Vanik routing

Chat completions on `vanik` and `vanik-staging` opt in to direct routing.
The API can respond with one HTTP 307 and an absolute HTTPS `Location`.
Nare sends the original POST bytes to that address without the API key,
API cookies or API signing hooks. The address carries a one-time ticket.
Nare keeps it out of logs, events and saved sessions. Model discovery
continues to use the API.

For a private serving host CA, set `NARE_VANIK_DIRECT_CA_FILE` to a PEM
file. In Python, the `direct_ca_file` argument to `make_transport` or
`VanikTransport` takes precedence. The extra CA applies only to the
serving connection. Certificate and hostname verification stay enabled.

If the host connection fails before Nare sends the body, and time remains,
Nare sends the same bytes once through the API with direct routing disabled.
The redirect and fallback use the remaining request timeout for connection
setup. They count as routing within one model attempt, so they do not use
the model retry budget or emit a retry event. An invalid redirect, TLS
failure, second redirect, host response error, broken direct stream or
failed fallback ends the call. Nare never reuses the ticket.

## Provider retries and the request timeout

```sh
nare run --yes --jsonl --request-timeout 900 --request-retries 5 \
  --request-retry-seconds 120 "..."
```

A model request that fails transiently is resent inside the run, on both
rails, streamed or not, and on schema-constrained turns (the correction turn
and every turn of a tool-free `--structured-output` run), which are resent
constrained. Transient means:

| Failure | `reason` |
| --- | --- |
| Read, write, connect or pool timeout | `timeout` |
| Connect error, connection reset or closed mid-response | `connection` |
| A stream missing its completion marker or any reply missing its finish reason | `stream` |
| openai rail, a transient error frame before the first text or reasoning delta | `stream` |
| HTTP 429, 502, 503, 504, 524, 529 | `status` |
| anthropic and bedrock rails: HTTP 500, which is Anthropic's `api_error` | `status` |
| anthropic and bedrock rails: an `overloaded_error` sent mid-stream | `overloaded` |
| vanik rails: an `event: error` frame mid-stream whose envelope says `retriable: true` | `stream` |
| Vanik host draining before the first text or reasoning delta | `stream` |

All HTTP 402 responses and any HTTP 429 indicating exhausted funds or a
billing problem end the request immediately with `failure.reason` set to
`quota`. Ordinary rate limits still qualify for a retry.
HTTP 401 and 403 end the request immediately. The failure keeps the
original status and reports `transient: false`. Callers can leave retries
enabled for temporary failures.

`x-should-retry: false` prevents resends, including capacity queueing.
`x-should-retry: true` allows other HTTP errors to be retried within the
budget. It cannot override a 401, a 403, a quota failure or an explicit
Vanik refusal.

An explicit prompt length refusal can trigger
[context recovery](#context-recovery) with a smaller input.
Other HTTP errors are permanent by default, including 400, 404 and 422.
On the openai rail this also includes 500, since a proxy can use
it for a translation failure. A completed stream missing its final usage
also ends the run, as does an unclassified openai stream error frame.

The openai rail reads both `{"error": {...}}` and SSE `event: error` frames.
It recognizes the retryable status codes above as numbers or strings, plus
`overloaded_error`, `rate_limit_error`, `rate_limit_exceeded` and `timeout_error`
in the code or type. A frame with code `500` needs a recognized type, a
true `retriable` or `retryable` flag, or an explicit assurance such as
“Retrying is safe” at the end of the message. Billing errors and explicit
retry vetoes stop the request. A frame code never becomes an HTTP status.

Once the transport has yielded text or reasoning, an openai error frame
ends the request so a resend cannot replay that output. The transport
discards unfinished tool calls. Partial tool arguments or a nonzero usage
snapshot still mark usage incomplete, so a USD budget prevents a resend.

On the vanik rails Vanik's error envelope, `{"code", "message", "retriable",
"details"}`, has the last word: a response or stream error frame that says
`retriable: false` is permanent whatever its status, so a `503` that Vanik
calls final is not resent. An answer that is not an envelope, such as an edge
error page, follows the table.

Vanik's `event: host.draining` ends the stream even without a data field.
The same applies to a chunk with `host.draining` in `code` or `error.code`.
Nare discards the unfinished answer and any partial tool calls. Before
text or reasoning is streamed, the request can be resent within the usual
retry budget. Once either has been streamed, Nare reports a stream failure
and stops. Retry vetoes, the USD budget and the
[one-time redirect rules](#vanik-routing) still apply.

The budget is per model request, not per run, so a long run that meets a
failure every few turns does not run out early.

| Flag | Environment | Default | Meaning |
| --- | --- | --- | --- |
| `--request-retries N` | `NARE_REQUEST_RETRIES` | 3 | Most resends of one request; 0 never resends |
| `--request-retry-seconds S` | `NARE_REQUEST_RETRY_SECONDS` | 60 | Most seconds one request waits between its attempts |
| `--request-timeout S` | `NARE_REQUEST_TIMEOUT` | 600 | HTTP timeout: the longest wait to connect or for the next bytes |

Waits are 2, 4, 8 and 16 seconds, then 30 each, with no jitter. A longer
provider delay extends the wait. Nare reads `retry-after-ms` first, then
`Retry-After` as seconds or an HTTP date. A retry whose wait would
take the request past its seconds budget is not made. The seconds bound the
waiting, not the attempts: one attempt that times out takes up to the request
timeout by itself. The request timeout bounds each wait for bytes, not a whole
response, so a streamed turn that keeps sending is never cut off by it. An
invalid value (a negative count, a timeout that is not a positive finite
number) exits 2 before starting. Without the flag, the anthropic rail keeps its
SDK's 600 seconds with 5 to connect. The SDK's own retries are off: the budget
here is the only one.

A failed attempt adds no turn and no usage, and the resent request carries the
same messages, so the request bytes are the same and a caching backend's
prefix still hits. Each retry emits a `progress` event:

```json
{"type": "progress", "text": "model request failed (timeout); retry 1 of 3 in 2s: ReadTimeout: ...",
 "detail": {"retry": {"attempt": 1, "retries": 3, "reason": "timeout",
                      "status": null, "wait": 2.0, "error": "ReadTimeout: ..."}}}
```

On a streamed turn it arrives live, after the abandoned attempt's text. On an
unstreamed turn it arrives with the turn's other events, when the request ends;
its `timestamp` says when it happened. The `result` line and the session file
carry `retries`, the count over the session's life, as `turns` is. A session
file without it loads as 0. The same is true of `cutoffs`, the count of cut-off
replies, which the session file and the `result` line carry.

A request that fails permanently, or still fails when its budget is spent,
ends the run as before: `status=error`, `stop_reason` null, and `error` is the
last failure. On the openai rail, an HTTP error's body is quoted in that text
as the proxy sent it when it is JSON. An HTML page, such as an edge proxy's
524 page, is named by its `<title>` and length instead of pasted whole, and
other non-JSON text is cut to its first 500 characters.
`--proxy-num-retries` is separate: it asks a proxy to retry upstream, inside
one of nare's attempts.

`nare contract` advertises this under `request_retries` and `request_timeout`.
The flags, event detail, result field and session field are additive and keep
the contract version.

### Provider failures

A run that ends on a failed model request says how it failed in `failure`, on
the terminal `error` event's `detail`, on the `result` line and in the session
file, so a caller can tell a refused request shape from a refused credential, a
gateway failure or a connection that never opened without reading `error`:

```json
{"type": "error", "text": "ProviderStatusError: chat completion failed with HTTP 400: ...",
 "detail": {"failure": {"reason": "status", "status": 400, "transient": false,
                        "constrained": true, "attempts": 1}}}
{"type": "result", "status": "error", "stop_reason": null, ...,
 "error": "ProviderStatusError: chat completion failed with HTTP 400: ...",
 "failure": {"reason": "status", "status": 400, "transient": false,
             "constrained": true, "attempts": 1}}
```

| Field | Meaning |
| --- | --- |
| `retry_after_ms` | Delay the provider requested in milliseconds, when valid, even if it exceeds the budget or the request cannot be retried |
| `reason` | `quota` for billing or balance failures, or `status`, `timeout`, `connection`, `stream` or `overloaded`, named as the retry table above names them, or null for a failure nothing names (a response that finished but is malformed or incomplete, an unclassified stream error frame) |
| `status` | The HTTP error status (400 to 599) the provider answered with, or null when no error status arrived: a timeout, a connection that never opened or closed early, a dropped stream |
| `transient` | Whether the retry rule called the failure transient. True on a model request means the retry budget ran out (or was 0); false means it ended the run on the first attempt |
| `constrained` | Whether the failed request was a schema-constrained answer turn (see [Schema-constrained answers](#schema-constrained-answers)), so a 400 or 422 there is likely the backend refusing the constraint or answer encoding |
| `attempts` | The attempts made at the request, the first one included. A capacity refusal the [capacity queue](#capacity-queueing) waited out is admission, not an attempt, and is not counted |

A caller might branch like this:

| `failure` | Likely cause |
| --- | --- |
| `status` 400 or 422, `constrained` true | The backend refuses the constrained request shape (`response_format`, the answer encoding) |
| `reason` `quota` | Check the account balance and billing limits before resubmitting |
| `status` 401 or 403 | The credential, or what it may reach |
| `status` 502, 503 or 504, `transient` true | A gateway failure that outlasted the retries |
| `reason` `connection`, `status` null | The route could not be reached |
| `reason` `timeout` or `stream` | The response did not arrive whole |

It is the same on the openai, anthropic and bedrock rails, streamed or not.
The anthropic and bedrock rails name the SDK's errors by the same walk of the
cause chain, so a status there is the one the SDK raised with, and an
`overloaded_error` sent mid-stream is `overloaded` with `status` null. A
failure of the context window or price discovery at startup is reported the
same way if a transport raises, with `constrained` false and `attempts` 1.
Built-in best-effort metadata GETs report their own attempts under
[model discovery](#model-discovery).

The record holds an enum, a status code, two booleans and a count: never a
response body, a header, the error text or a credential. `failure` is null on
every other result, including a run that ended `error` on nare's own failure
(the `error` text then says what broke) and one whose `stop_reason` is not
null, such as a provider failure on the last turn of `--max-turns` (which ends
`max_turns`) or a run whose session file could not then be written. A session file without it loads as null, and a resume clears it, as it
clears `error`. `nare contract` advertises it under `provider_failure`; it is
additive and keeps the contract version.

## Capacity queueing

```sh
nare run --yes --jsonl --provider openai --capacity-queue \
  --capacity-wait-seconds 1800 --capacity-refusals 50 "..."
```

A provider or proxy can refuse a request for capacity before it dispatches
anything: HTTP 429 with a capacity marker, such as LiteLLM's
`max_parallel_requests` once its deployment is full, or Vanik's `429
parallel_limit_exceeded` (the key's concurrency limit) and `503
no_eligible_offer` (no host can serve the model now). Vanik can also signal
that a host yielded or the gateway returned a 503 in place of the original
status. The model produced
nothing and nothing was charged, so waiting and sending the same request again
is not a second attempt at the answer. `--capacity-queue` does exactly that.
It is off by default, and it is not a retry: it has its own budget, `--request-retries 0`
keeps its meaning, and a refused request spends none of the retry budget.

A refusal qualifies only when all of these hold:

- The response matches one of the provider rules below.
- No model output has reached the caller.
- The response permits a resend. Authentication failures, billing failures,
  `x-should-retry: false` and Vanik's `retriable: false` prevent queueing.
  The [direct routing rules](#vanik-routing) still apply after a redirect.

| Provider | HTTP status | Required signal | Queue reason |
| --- | --- | --- | --- |
| OpenAI | 429 | `max_parallel_requests` in the error text | `max_parallel_requests` |
| Vanik | 429 | Retriable `parallel_limit_exceeded` | `parallel_limit_exceeded` |
| Vanik | 503 | Retriable `no_eligible_offer` | `no_eligible_offer` |
| Vanik | Any eligible error | `host_yielded` in `code` or `error.code` | `host_yielded` |
| Vanik | 503 | `X-Original-Status` header | `original_status` |

Both Vanik deployments use these rules. A recognized refusal code takes
precedence over the header. In `capacity_queue.refusals`, a null `status`
means the code determines the refusal. The event reports the actual HTTP
status. Anthropic and Bedrock declare no capacity refusals.

The queue uses the delay in `retry-after-ms` or `Retry-After` when provided.
Otherwise it waits 2 seconds, doubling to 60, each scaled by a random factor in [0.5, 1). The
identical request is resent: the messages and tools are the same bytes, so the
prefix still hits.

| Flag | Environment | Default | Meaning |
| --- | --- | --- | --- |
| `--capacity-queue` | `NARE_CAPACITY_QUEUE` | off | Queue qualifying refusals |
| `--capacity-wait-seconds S` | `NARE_CAPACITY_WAIT_SECONDS` | 1800 | Most seconds one request may spend queued. Needs `--capacity-queue` |
| `--capacity-refusals N` | `NARE_CAPACITY_REFUSALS` | 50 | Most refusals one run queues. Needs `--capacity-queue` |

Past either limit, or for a refusal that does not qualify, the error is handled
exactly as it is without the queue: the retry policy judges it, and the run ends
as before if that policy does not resend it. A `Retry-After` longer than the
seconds left is not waited out.

Each queued refusal emits a `progress` event at the moment of the wait, with
its own timestamp:

```json
{"type": "progress", "text": "capacity refusal (HTTP 429, max_parallel_requests); queued 1 for 2.7s, then resent unchanged",
 "detail": {"capacity": {"attempt": 1, "wait": 2.7, "waited": 2.7, "refusals": 1,
                         "refusals_limit": 50, "status": 429,
                         "reason": "max_parallel_requests"}}}
```

`status` is the refusal's own: 503 for Vanik's `no_eligible_offer`.

The `result` line and the session file carry `capacity_refusals` (the count over
the session's life) and `capacity_wait_seconds`. Neither is part of `turns`,
`retries` or `usage`: a queued refusal is not a request that was sent. A session
file without them loads as 0. The flags, event detail, result and session fields
are additive and keep the contract version.


## Adaptive capacity

```sh
nare run --yes --jsonl --provider openai --capacity-queue --capacity-adaptive \
  --capacity-ceiling 8 --capacity-shared-dir /var/tmp/nare-capacity "..."
```

Queueing waits out a refusal at the same concurrency that produced it.
Adaptive capacity changes the concurrency. It keeps a limit on the number of
model requests in flight on each provider route, and it moves that limit from
the refusals the queue already classifies:

- a qualifying refusal (see [Capacity queueing](#capacity-queueing)) cuts the
  limit to half, never below `--capacity-floor`. One burst of refusals cuts once:
  a refusal within five seconds of the last cut does not cut again, but it still
  restarts the quiet period;
- after `--capacity-quiet-seconds` with no refusal and no earlier raise, the
  limit rises by one, never above `--capacity-ceiling`.

This is additive-increase, multiplicative-decrease (AIMD). A request holds a
slot only while it is in flight. A request waiting out a refusal holds none, and
a request that finds the limit full waits for a slot. Lowering the limit does not
stop requests already in flight; they finish, and new ones wait for the lower
limit.

The limit is one value per route. A route is the provider, `--base-url` and
`--model`; the key is a hash, so the base URL does not show in the path. Without
`--capacity-shared-dir` the limit belongs to one process, which is what the
Python API gets when concurrent runs share one `CapacityQueue`. With it, every
nare process on the host that names the same directory shares the limit and the
slots. Each slot is a file locked with `flock`, and the kernel drops that lock
when its holder exits, so a process that crashes frees its slot. The directory
must be on a local filesystem, because network filesystems do not reliably
support `flock`; nare does not check this. The state file is replaced atomically,
and a state file that does not parse is started again at the route's start
limit. Processes that share a directory should agree on the floor and ceiling:
each one clamps the shared limit to its own bounds, so mismatched bounds make the
limit move between them.

Preflight discovery is a seam, not a feature yet. A transport may declare the
concurrency its route allows through `declared_concurrency()`. The limit then
starts there, and a configured ceiling above it produces a `progress` note. The
openai rail declares none: a proxy's `max_parallel_requests` appears only in a
refusal, and no provider-agnostic way to read declared limits exists, so the
limit starts at the ceiling and learns from refusals.

From Python, a caller passes a `RouteLimiter` (from `nare.capacity`) as
`CapacityQueue(limiter=...)` on `run()` or `step()`. Concurrent runs that share
one queue share its limit. `SharedStore(directory, ceiling)` gives the shared
form.

Adaptive capacity is opt-in and needs `--capacity-queue`. The modes are:

| Mode | Flags | Behavior |
| --- | --- | --- |
| off | neither | a refusal fails the request, as it always has |
| fixed | `--capacity-queue` | queue refusals at the run's own concurrency (#288) |
| adaptive | `--capacity-queue --capacity-adaptive` | queue refusals and adjust the route's limit |

Evaluation gates that must not adapt use fixed mode.

Each change of the limit emits a `progress` event with `detail.capacity_limit`
and its reason, `refusal` or `quiet`. A request that waited for a slot emits one
with reason `slot` and the seconds it waited. Neither carries the route name.

```json
{"type": "progress", "text": "capacity limit cut from 8 to 4 after a refusal; requests in flight drain",
 "detail": {"capacity_limit": {"limit": 4, "previous": 8, "reason": "refusal"}}}
```

The `result` line and the session file carry `capacity_limit` (the limit this
session last saw, or null without adaptive capacity) and
`capacity_slot_wait_seconds`, the seconds spent waiting for a slot. Neither is
part of `turns`, `retries`, `capacity_refusals` or `usage`. A session file
without them loads with null and 0. The flags, environment variables, event
detail and result fields are additive and keep the contract version.

Environment: `NARE_CAPACITY_ADAPTIVE`, `NARE_CAPACITY_CEILING`,
`NARE_CAPACITY_FLOOR`, `NARE_CAPACITY_QUIET_SECONDS` and
`NARE_CAPACITY_SHARED_DIR`. `nare contract` advertises them under
`capacity_adaptive`.

## Reasoning effort

    nare run --yes --jsonl --effort xhigh "..."

`--effort` takes `low`, `medium`, `high`, `xhigh` or `max` on both rails. nare
does not keep a table of which model takes which level: a model that does not
take a level answers with its own error, which ends the run as any provider
refusal does (`status=error`, `stop_reason` null, not retried).

| Rail | `--effort LEVEL` sends | Notes |
| --- | --- | --- |
| anthropic | `output_config: {"effort": LEVEL}` and `thinking: {"type": "adaptive"}` | No `budget_tokens`. Adaptive thinking is sent because Opus 4.7 and 4.8 do not think without it; where thinking is always on it is the same as omitting it |
| bedrock | `output_config: {"effort": LEVEL}` and `thinking: {"type": "adaptive"}` | The same request as the anthropic rail, sent to Bedrock. Accepted by a self-hosted Bedrock-compatible endpoint; not yet confirmed against AWS Bedrock ([#301](https://github.com/ViviDynamics/nare/issues/301)) |
| openai | `reasoning_effort: LEVEL` | Passed through. What a level means belongs to the server behind `--base-url`: one server may map an unknown level to its most expensive setting |
| vanik, vanik-staging | `reasoning_effort: LEVEL` | `max` maps to `xhigh` unless the model advertises `max` |

Current Claude models refuse a fixed thinking budget with a 400. The older
models that still need one (for example Haiku 4.5) are reached with
`--thinking-budget TOKENS`, anthropic only, which sends `thinking: {"type":
"enabled", "budget_tokens": TOKENS}`. With `--effort` as well, both are sent,
which is what Opus 4.5 takes. The openai rail refuses `--thinking-budget`, and a
nonpositive value exits 2.

Thinking counts toward `max_tokens`, so the default leaves room for it when
`--max-tokens` is not given:

| Settings | Default `max_tokens` |
| --- | --- |
| neither | 8192 |
| `--effort`, streamed | 64000 |
| `--effort`, unstreamed | the model's nonstreaming ceiling (21333, lower for some models) |
| `--thinking-budget N` | N + 8192, capped at that ceiling when unstreamed; `max_tokens` must exceed N |

The session file records what the invocation sent as `effort` and
`thinking_budget` (null when not sent); a resume without the flags records
null. A file without them loads as null. `nare contract` lists the levels and
each rail's request shape under `effort`. The new levels, flag, session fields
and discovery key are additive and keep the contract version.

### Adaptive effort and escalation

Both options are off by default and can be used separately. They apply to
one invocation of `nare run` or the Python `run` generator. A resume starts
on the primary model. No extra model call classifies a prompt.

* `--adaptive-effort` (`adaptive_effort=True`) chooses low for short
  lookups. Edit, comparison or calculation terms, two files or at least
  1,000 characters raise it to medium. Debugging, concurrency, migration
  or refactoring terms, three files or at least 4,000 characters select
  high. The heuristic uses English keywords and counts file references
  and required reads. It can misclassify a task. Each rejected work or
  domain check that gets a repair raises the level one step, up to high.
  It keeps the output cap that applied without an explicit effort. It
  conflicts with `--effort` and `--thinking-budget`. On Vanik, advertised
  effort levels restrict the choice to a supported level from low through
  high. With none available, the request omits effort. A custom transport
  needs a `with_effort(level)` method returning a separate configured view.
* `--escalate-model MODEL` uses a different literal model name on the same
  provider, endpoint and credentials. It requires `--max-corrections 2`
  or higher and at least one of `--verify-command`, `--require-unchanged`
  or `--check-command`. In Python, supply the second transport as
  `escalation=` and a corresponding `verify`, `require_unchanged`, `check`
  or `diagnose`. The caller chooses the stronger model and is responsible
  for allowing it to see the conversation and tool results. Only use a
  trusted verifier and destination.

The first repair stays on the primary. The second rejected verification
switches the next eligible repair and the rest of this invocation to the
second model. Invalid JSON, missing evidence, HTTP retries and model text
cannot trigger the switch on their own. The switch cannot extend a budget
or cause an extra summary or wrap-up. A spent correction allowance may
leave no repair to route. The new model sees the same workspace, checks
and history, with incompatible signed thinking removed. Its own context
limits, capacity limiter and prices apply. For the Python API, pass
`escalation_prices` to override price discovery for the second transport.
Primary price overrides never price that transport. Both models contribute
to the same cumulative token and dollar usage.

When enabled, each choice emits a `progress` event with `detail.routing`.
The terminal `result.routing` array and Python `session.routing` hold those
choices in order for this invocation. Entries give `route` (`primary` or
`escalated`), the next one-based `turn`, `effort` (possibly null),
`verification_failures` and `thinking_dropped` (a block count). The session
file keeps the latest effort and omits the routing log. `nare contract`
describes the controls under `routing`.

## Read-only navigation

    nare run --yes --jsonl --contract 4 --tools read,list,search --root "$PWD" \
      --session survey.json "Where is the database port configured?"

`list` and `search` let a session find its way around a tree without `bash`, so
a caller can grant exploration and reading while granting no execution and no
writes. Both are pure Python and start no process. Like every tool, each is
offered to the model only when the allowlist names it (or when `--tools` is
omitted). `nare contract` advertises them under `tools` and their limits under
`navigation`; both keys are additive and keep the contract version.

Both resolve their `path` (default: the root) exactly as `read` does, so a
path outside `--root` and every `--add-root`, including through a symlink, is
an `is_error` result.
Neither follows a symlink while walking: `list` reports a symlink as a symlink,
and `search` never enters or reads through one. `search` skips `.git/`
directories. Paths in results are relative to `--root` (relative to the working
directory without one), and absolute in an added root, which is what `read`
accepts.

`list` returns one directory, sorted by name, under a header:

    src: entries 1-4 of 4
    app.py  (file, 812 bytes)
    logo.png  (file, 20412 bytes, binary)
    current  (symlink)
    lib/  (dir)

A kind is `dir`, `file`, `symlink` or `other`. A file is `binary` when its first
8 KiB hold a NUL byte.

`search` takes an optional `glob` and an optional `pattern`. A glob without `/`
matches a file name at any depth; one with `/` matches the path below `path`,
where `**` spans directories. Without a pattern the result is the matching file
paths and no file is opened. With one, each matching line of each text file is
`path:line: text`; binary files are not searched, line numbers start at 1, and
`text` is cut to 200 characters (then `...`). The pattern is a Python regular
expression; `(?i)` makes it case-insensitive.

    src: 2 matching lines in 1 file
    src/db.py:14: PORT = 6543
    src/db.py:31:     connect(port=PORT)

Results are paged. A page holds at most `limit` records (default 200 for `list`
and 100 for `search`, at most 1000) and never more than the 30000 character
tool output cap, so a page is never truncated. A page with more after it ends
with:

    [next page: cursor "<opaque>"]

Pass that cursor with the same `path`, `glob` and `pattern` to get the next
page; a cursor from a different call is an `is_error` result. A cursor marks a
position, not an index, and order is by name, so the same tree yields the same
pages, byte for byte, on every call.

## Read evidence

Every successful `read`, `list` and `search` call adds one `progress` event
whose `detail` is `{"tool": <name>, "evidence": <record>}`, and appends the
same record to the session file's `evidence` list, in call order. A caller can
therefore list every file version and range the model was shown from the JSONL
stream alone, or from the session file after the run. A call that fails
(`is_error`) records nothing, because it returned nothing.

A record holds no file content: paths, digests, sizes, ranges and names. It
passes through the same redaction as every event detail, which leaves it
unchanged unless a path itself looks like a credential; the session stores the
redacted copy, so the two always agree. `tool_use_id` ties a record to its
call in the transcript; the event carries the same id at its top level, and
the call's result event follows it.

A `read`:

```json
{"tool": "read", "tool_use_id": "c1", "path": "src/db.py",
 "sha256": "<64 hex>", "size": 4210,
 "lines": {"first": 11, "last": 40}, "bytes": {"start": 310, "end": 1187},
 "truncated": false}
```

- `path` is relative to `--root` (to the working directory without one),
  which is what `read` accepts.
- `sha256` and `size` are of the whole file, computed from the same bytes the
  text was decoded from, so the digest names the version the model saw. A file
  that changes between two reads yields two records with two digests; nothing
  reconciles them.
- `lines` are the lines returned, counted from 1 and inclusive: line
  `offset + 1` first. `bytes` are offsets into the file, end exclusive,
  covering each returned line with its line ending.
- After the 30000 character output cap, the range is what was returned, not
  what was asked for: `truncated` is true, and `lines.last` and `bytes.end`
  stop at the last character returned, which can be inside a line.
- A read that returns no lines (an `offset` past the end, an empty file) has
  `null` for `lines` and `bytes`. An image read has `null` lines and the whole
  file as its bytes.

A `list` records the directory and the entries on the page, and whether more
pages follow. It opens no file but to sniff for binary, so it has no digest:

```json
{"tool": "list", "tool_use_id": "c2", "path": "src",
 "entries": [{"name": "db.py", "kind": "file", "size": 4210, "binary": false},
             {"name": "lib", "kind": "dir", "size": null, "binary": false}],
 "more": false}
```

A `search` records what was asked, and each file on the page that contributed
results, in page order. With a `pattern`, a file carries its whole-file
`sha256` and `size` and the line numbers returned from it. Without one no file
is opened, so a file carries only its `path`. Search counts lines at `\n`
endings, as its results do; `read` also ends a line at a lone `\r` and at the
other Unicode line boundaries, so for a file holding those the two numberings
can differ:

```json
{"tool": "search", "tool_use_id": "c3", "path": "src", "glob": "*.py",
 "pattern": "PORT", "more": false,
 "files": [{"path": "src/db.py", "sha256": "<64 hex>", "size": 4210,
            "lines": [14, 31]}]}
```

The event detail key, the session field (which defaults to an empty list, so
an older session loads) and the `evidence` key of `nare contract` are additive
and keep the contract version.

## Read-only image input

This section is about images the `read` tool returns. A library caller can also
[attach an image to a user turn](#attach-an-image-to-a-user-turn).

    nare run --yes --jsonl --contract 4 --provider openai --model VISION_MODEL \
      --image-input --tools read --root "$PWD/images" --session image.json \
      "Read chart.png and describe it."

`read` recognizes PNG/JPEG image bytes (including extensionless files) and image
file extensions. Text reads behave as before. Image reads return the whole image;
text `offset`/`limit` do not slice images. The same allowlist, approval and root
resolution checks run before opening the image. No write, edit, bash or screenshot
permission is added by `--image-input`.

The flag declares model capability; nare does not guess from model names or make
a live capability probe. Both built-in transports implement the image wire format.
Omit the flag for a text-only model. A disabled read returns `is_error=true`, naming
the selected transport/model and image input, so the model can continue. A caller
must select a capable model before enabling the flag; declaring a text-only model
capable can still produce a provider error. Custom transports opt in with
`supports_image_input=True` and `image_input=True`, implement native serialization,
and expose `model` for diagnostics.

Pillow validates PNG/JPEG decoding. Images are capped at 4,194,304 compressed bytes,
20,000,000 pixels, and 8,000 pixels on either edge. Unsupported formats, invalid
images and exceeded limits are ordinary named tool errors. Bytes are never
truncated or resized. `nare contract` advertises the flag, formats and caps under
`image_input`.

The saved `tool_result.content` remains a text string. An image adds an optional
`image` field with `type=image`, `width`, `height`, and `source` containing
`type=base64`, `media_type`, `data`. This new optional field, flag and discovery field
keep the contract version; existing text, event, result and exit-code meanings remain
unchanged. Image progress includes dimensions and MIME type, never the binary
payload. Image data is opaque base64 preserved exactly in saved sessions; text
fields still use the same redaction rules. Text redaction does not inspect image
pixels or metadata embedded in the binary file.

Resume with `--image-input` to resend saved images to a capable model. Without it,
the loop and native serializers withhold historical image bytes and replace them with a named
explanation; the saved originals remain available. No image file needs to remain
on disk for those historical results. When images are enabled, an older image can be elided by context
compaction, preserving the tool pairing and instructing the model to rerun `read`.

Withheld images remain stored even if compaction elides accompanying text.

The context estimate excludes base64 string length and adds four estimated tokens
per 32×32 image patch, rounded up on each edge. This is a heuristic, not a provider
tokenizer or a universal upper bound. Later estimates calibrate to actual completed
provider input usage. Context estimation and compaction ignore withheld images;
a change in image capability starts fresh context calibration. The optional
`last_input_image_input` session field records that calibration capability.
Cumulative budgets account for actual provider input/output
and disjoint cache tokens, including image input, with the existing post-step
crossing-turn overshoot and done-wins precedence.

Anthropic sends the image inside native tool-result content; OpenAI-compatible
Chat Completions keeps text tool messages and attaches image URLs in a subsequent
user message after all tool results. See the provider protocols:
[Anthropic tool results](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls),
[Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).

## Answer schemas

`--schema FILE` names a JSON Schema the final answer must satisfy. nare
validates it with its own validator, which implements the keywords below and
**refuses** a schema using any other keyword, or a supported keyword in a shape
it does not implement, before any model call (exit 2, nothing on stdout). A
keyword is enforced whole or the schema is refused; nothing is checked in part.
A schema generated by pydantic's `model_json_schema()` and similar generators
validates without edits.

| Kind | Keywords |
| --- | --- |
| Types and shape | `type` (a single type name), `properties`, `required` (a list of names), `items` (one schema), `additionalProperties` (`true`, `false`, or a schema every unnamed property's value must satisfy), `enum`, `const` |
| Strings | `minLength`, `maxLength` (counted in characters), `pattern` |
| Arrays | `minItems`, `maxItems`, `uniqueItems` |
| Numbers | `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum` (numbers, not the draft 4 booleans) |
| Composition | `anyOf`, `oneOf`, `allOf` (each a non-empty list of schemas) |
| References | `$ref`, `$defs`, `definitions` |
| Annotations, never checked or applied | `title`, `description`, `default`, `$schema` |

`$ref` resolves local JSON pointers only: `#`, `#/$defs/Name`,
`#/definitions/Name`, or any other pointer into the same document. Recursive
references are supported. A remote reference (anything not starting with `#`),
a reference that points at no schema, and a reference cycle that returns to
itself without descending into a property or an item are refused. Keywords
beside a `$ref` apply as well. `pattern` is matched with Python's `re.search`,
so it is unanchored as JSON Schema specifies; a pattern Python cannot compile is
refused. `const`, `enum` and `uniqueItems` compare by JSON equality: `1` equals
`1.0`, and `true` is not `1`. `default` is never written into the answer.
A schema-valued `additionalProperties` is how generators describe a map (a
pydantic `dict[str, X]`, a zod `record`, an OpenAPI map): every property not
named in `properties` is checked against it, and it may be or contain a `$ref`.

Not supported, so refused: `format`, `not`, `if`/`then`/`else`,
`patternProperties`, `propertyNames`, `minProperties`, `maxProperties`,
`dependentSchemas`, a list-valued `type`, and remote references.

Every validation error names the JSON path of the failing value, for example
`findings[0].title: expected at most 80 characters, got 81` or, for a map value,
`env.HOME: expected string, got integer`, and all errors go
back in the one correction turn. A failed `anyOf` or `oneOf` lists each
alternative's errors.

### Schema corrections

`--max-corrections N` sets how many times a failing answer may be corrected in
one run. The default, 1, is one correction and then `schema_violation`. A
correction is free, and does not count against N, when the answer has fewer
distinct errors than every earlier failing answer in the run. Free corrections
need N above 1, and `--max-corrections` requires an answer, schema, read,
command or work check.

Each correction names the errors an earlier answer made that this one no longer
makes, and asks the model to keep those fixes. The result's `budget` gains
`schema_corrections` (the limit) and `used_schema_corrections` (the charged
corrections), and a `corrections` list gives each correction's `charged` flag
and `codes`, the distinct rules the answer broke, each named without the value
it rejected. The list is present only when a correction happened. Each correction is also a `progress` event whose
`schema_correction` detail carries the same fields. The budget is per run: a
resume starts it again, as the correction round is per run.

### Changes between file operations

Built-in `write` and `edit` compare the current file with the whole-file SHA-256
from the latest successful read, write or edit in the session. A changed or
missing file requires another read. Once a file has been observed, a whole-file
replacement needs a complete view of the current version. Reads may cover the
file in pages, in any order. Only contiguous coverage from the first byte to
the end counts, and ranges from different digests never combine. A targeted
`edit` may change a unique passage after a partial read. That edit does not
grant permission to overwrite the remaining unseen text. A first write without
a prior observation remains possible. The session keeps hashed paths, digests
and coverage across resume. A digest saved before coverage was tracked
requires a fresh complete read before a whole-file replacement.
`--no-stale-check` or `Policy(stale_check=False)` disables this check.
The check runs after approval. Another process can still race the final write.
Shell commands and external tools do not go through this check.

### Read requirements

At answer time all three requirements check the latest read against the
current whole-file digest. A partial read with actual content covers the same
digest. A page that returns no bytes from a nonempty file, including a read
past the end, remains in the evidence log but earns no read credit. A genuinely
empty file counts. Changes
by Nare also require a reread. A mapped citation needs one current target.
A missing, inaccessible or changed file consumes the usual read correction
if it leaves a requirement unmet. The result retains historical read receipts.

`--require-reads N` holds a final answer until the run has read at least N
distinct files, and `--require-read PATH` (repeatable) holds it until each named
path has been read.

`--require-cited-reads POINTER` (repeatable, and `require_cited_reads=[...]` in
Python) holds it until each path the answer cites has been read. It needs
`--schema`. POINTER is a JSON pointer (RFC 6901: `/` separates tokens, `~1` is
`/`, `~0` is `~`) into the answer, and `*` matches any array index or object
key. The string found at each match is a cited path, compared with evidence the
same way `--require-read` compares its paths. Quote the pointer in the shell,
since `*` is a glob:

    nare run --schema manifest.json --tools read --require-cited-reads '/checks/*/path' "..."

Only string values are paths; a value that is not a string is skipped, and the
schema is what types it. A pointer that matches nothing holds nothing, so check
it against the schema: an optional field may be absent from an answer. A cited
path must have been read with `read`. A path that appeared in a `search_files` or
`list_dir` result was never read, and does not count. A path outside the root
cannot be read, so the correction asks the model to remove it. A malformed
pointer (no leading `/`, an empty token, an unknown `~` escape) is refused at
startup, as is a cited requirement without `--schema`. Paths are relative to `--root`. Only a read that succeeded
and stayed inside the root counts; a failed read, or one refused as outside the
root, does not. A path in an added root is named absolute, and a read there
counts as one inside the root does ([Added roots](#added-roots)). A read with `offset` or `limit` counts as a read of its file. A
link inside the root counts as its target, and a link that points outside it is
refused at startup. Without `--root` a path may be any path the read tool
accepts. A requirement needs the `read` tool.

**A path map.** An answer may cite a file under another name than it was read
by: a logical repository path, say, for a file the caller captured into the
root under an artifact name. `--cited-read-map FILE` (`cited_read_map={...}` in
Python) maps each such cited value to the path that satisfies it:

```json
{"src/app.py": ["head/0001.py", "base/0001.py"], "README.md": "head/0002.md"}
```

A key is a cited string, matched exactly as the answer holds it. A value is one
`--root`-relative path (or absolute inside the root), or a list of them, any one
of which satisfies the citation once read. A cited value with no entry is
compared as cited, as without a map. The correction names the path to read, so
the model knows what to open: "read head/0002.md, which the answer cites as
README.md", or "read one of head/0001.py, base/0001.py, which the answer cites
as src/app.py". A file that is not a JSON object, an empty key, a value that is
not a path or a non-empty list of paths, a mapped path outside the root, or a
map without `--require-cited-reads` is refused at startup (exit 2, or
`ValueError` in Python). The map checks only that the mapped file was read; the
revision, digest or line range a citation names is a caller check's business
([A check from the command line](#a-check-from-the-command-line)). `nare
contract` advertises the map under `cited_reads.map`. It is additive and keeps
the contract version.

A held answer is a correction, charged against the same budget as schema
corrections (`--max-corrections`), and the model is told what is missing. A
read correction is never free, and it leaves the tools offered, even under
`--structured-output`. When the budget is spent the run ends `error` with
`reads_required`, and any `output` the answer had already validated stays on the
session, as it does for `schema_violation`. `--max-corrections` sets this budget
too, so it is accepted with a read requirement and no `--schema`. A count of
reads is over the session's life, so a resumed run keeps the files it already
read.

Each held answer names the unread paths it cites, in the same correction as any
other read hold, so the model reads them before it answers again. The hold is
charged once per answer that still cites an unread path, against the same budget.

With a requirement set, the result gains `reads`: each distinct file read, once,
with its `path`, `sha256` and `size` (the latest read's digest), so a caller can
check what its answer cites against what was read. A correction entry carries
`kind`, `reads` for a read correction and `schema` for a schema one. Without a
requirement the result has no `reads` key.
### Structured errors and checks

Every complaint about an answer is a structured error, in the schema correction
and in the event stream. Each has the same four keys:

| Key | Meaning |
| --- | --- |
| `code` | The rule broken: `missing`, `unexpected_property`, `type`, `enum`, `const`, `min_length`, `max_length`, `pattern`, `min_items`, `max_items`, `unique_items`, `minimum`, `maximum`, `exclusive_minimum`, `exclusive_maximum`, `any_of`, `one_of`; from the answer's text, `invalid_json` or `duplicate_key`; from a check, whatever the check gives |
| `location` | The keys and indexes from the answer's root, as a list (`["findings", 0, "title"]`); `[]` for the root |
| `message` | The message as it has always been stated, `findings[0].title: expected string, got integer` |
| `guidance` | What the model should do about it, or `null` |

An `unexpected_property` error carries removal guidance: it names the key, says
to remove it rather than rename it, and lists the keys the schema does name. The
correction states that guidance; every other correction states the message only,
as before. The `errors` list is on each `error` event for a schema violation and
on each `progress` event for a schema correction.

A caller can add checks the schema cannot express, such as ids that exist or
cross-field rules, with the Python entry point `nare.run(..., check=fn)`. `fn`
receives the parsed answer and returns its errors: `SchemaError` values from
`nare.schema`, mappings with `code`, `location`, `message` and `guidance`, or
plain strings. An empty result passes. A `fn` with two positional parameters is
also given the run's reads as a second argument, the records of the `reads` key.
A check runs only on a final answer that passes the schema, and its errors go into the same correction as schema
errors, under the same budget. The text of a turn that calls tools is never
checked, and while a check is set such a turn keeps no output. A check that raises ends the run with
`status` `error`, `stop_reason` null, and an error event reading
`check raised <Type>: <message>`; nare does not hand the exception to the
caller. `check` requires `schema`. A check may be a coroutine function, or
return an awaitable: nare awaits it, so a check that waits on a process or the
network does not hold the run, and a deadline or signal cancels it.

### A check from the command line

```sh
nare run --yes --jsonl --schema finding.json --tools read --root capture \
  --check-command '["python3", "/opt/reviewer/check_citations.py"]' \
  --check-timeout 60 "..."
```

`nare run` does not load caller Python, so a caller that cannot import nare
(another Python, another language) names a command instead. `--check-command`
takes the argv as a JSON array of non-empty strings, run without a shell, in
`--root` when there is one, in its own process group, with nare's environment
minus the provider credentials, as a command tool runs (`--bash-credentials`
does not reach it). It runs where a Python check runs: on a final answer that
passes `--schema`, never on a turn that calls tools.

The command reads one JSON object on stdin, `{"answer": ..., "reads": [...]}`:
the parsed answer, and the run's read records, as a Python check with two
parameters receives them. It prints a JSON list of errors on stdout: objects
with `code` and `message`, and optional `location` (a list) and `guidance`, or
plain strings. An empty list passes. Its errors go into the same correction as
schema errors, under `--max-corrections`, with the transcript still cached and
the tools still offered.

The command must give a verdict. A non-zero exit, a run past
`--check-timeout` (default 30 seconds), stdout that is not JSON, or a list
holding anything but errors ends the run as a raising check does: `status`
`error`, `stop_reason` null, and an error reading
`check raised CheckCommandFailed: <why>`, such as
`check raised CheckCommandFailed: exit status 3: <stderr>`. A timeout, the run
deadline or a signal kills the command's process group.

**Keep the check out of the model's reach.** The command runs as you, and like
a command tool it is not confined by `--bash-sandbox`. A check the model can
rewrite is no check: with `write`, `edit` or `bash` allowed, the model can
change any file under `--root` and each `--add-root`, including a script there
that the argv names. `bash` counts with `--bash-sandbox` too, since the sandbox
leaves the roots writable. So nare refuses that run: when a writing tool is
allowed and an argv word names an existing file inside `--root` or an
`--add-root`, the run never starts (exit 2) and names the file. A word names a
file as the check would use it: a first word without a slash is the program
found on `PATH` (so a virtualenv inside the project counts), any other word is
a path relative to `--root`, where the check runs, and `--name=value` names its
value too. A link is followed, and a link that itself lies inside a root counts
too, since the model can replace it. Roots are compared as directories, not as
spellings, so another letter case or a linked spelling of a root still
matches. Words that name no file (flags, a missing path, a directory) are not
checked. Name the script by an absolute path outside every root, or pass
`--allow-check-in-root` to accept the risk and run it as before. A read-only
run (`--tools read,list`) and a run without `--root` are not refused; without
`--root` the file tools reach any path, so no place is out of the model's
reach.

The refusal looks only at the roots and the built-in tools, so some reach is
yours to judge. `bash` without `--bash-sandbox` can write anywhere you can,
including a script outside every root; the refusal says so when it applies.
Only `write`, `edit` and `bash` count as writing tools: an MCP or
`--command-tools` tool that writes files is yours to account for. And nare does
not follow what the check loads: the data it reads (a manifest, a capture), a
`Makefile` that `make check` runs, or a module that `python3 -m` imports from
`--root`. Keep all of these where the model cannot write them either.

`--check-command` requires `--schema`, and `--check-timeout` and
`--allow-check-in-root` require `--check-command`; a malformed argv or a timeout
that is not a positive finite number never starts (exit 2). None of them is
saved: a resume without the flag runs no check. `nare contract` advertises
this under `check_command`. The flags and the entry are additive and keep the
contract version. The refusal does too: exit 2 keeps its meaning, an
invocation nare refuses before starting, and only a run whose check the model
could rewrite now gets it.

### Finding the document in an answer

nare tries the whole reply, then a fenced block with or without a language
tag, then an object or array surrounded by prose. It requires one document.
A placeholder such as `{path}` or `[note]` in introductory prose can be
skipped when its first token fails to decode. Once decoding has reached a
key or value, a syntax error cannot turn a nested object into the answer.

On a **finished answer** only, nare can supply missing final `}` or `]`
after a complete value, discard surplus repetitions of the outer closer,
or drop a comma between final closers. Whitespace, a closing code fence or
a closing tag can follow them. For example, `{"items":[{"id":1}]` and
`{"items":[{"id":1}],}` both yield `{"items":[{"id":1}]}`.
An unfinished string, a key without a value, an open container without a
value, or a dangling comma still needs a correction. A comma in `{"id":1,}`
does not sit between closers and stays invalid. No fields are guessed,
strings completed or documents combined. Duplicate keys are still refused.

Before validation, one `progress` event per recovered document carries
`detail.json_recovery`. It includes the one-based `turn`, the transport's
`model` (null if unavailable) and two booleans, `skipped_prose` for skipped
markers and `settled_closers` for a changed ending. Both can be true.
`nare contract` advertises these fields under `json_recovery`. The event
records extraction even if the schema or the caller later rejects the value.
The transcript keeps the model's text. Recovery itself spends no correction.

The correction message explains why an answer was refused.

| Answer | Message |
| --- | --- |
| No `{` or `[` at all | `no JSON document found in the answer` |
| The document contains a syntax error | `no JSON document found in the answer: the text at character N is not valid JSON (...)` |
| The answer ends inside the document, and the reply was cut off (`max_tokens`, `repetition`) | `the JSON document starting at character N is incomplete: ...` |
| The reply finished but closers alone cannot complete the document | `the answer is complete but its JSON document, starting at character N, leaves an object open, so this is not truncation: the object at findings[0].scope, opened at line 3, column 14, never closes. Fix the brackets and resend the whole answer`. It names the innermost open object or array by its path (`the top-level object` at the root) and where it opened, or the string the answer ends inside |
| A second document after the first | `the answer has two JSON documents, at characters N and M; send exactly one` |
| Text after the document that starts a document the answer ends inside | `the answer has text after the JSON document that starts an incomplete JSON document at character N` |
| A document with an object that repeats a key, at any depth, on any of the routes above | `findings[0].scope: duplicate key: file`, one clause per repeat, naming the key and the path to its object (`duplicate key: a` at the root). The answer is not read with the last value of the repeated key |

If the opening characters of a reply go missing, a nested value can look like
a complete answer. For example, `labels": ["fruit", "other"]}` contains a valid
array, but the unmatched `}` signals a damaged document. A preceding member
name or a closer of a different kind rules out dropping a surplus closer.
When extracting JSON
from prose, nare checks for a stray `}` or `]` after the value, including
after intervening scalar members. It stops at prose and ignores brackets
inside strings. An unmatched closing bracket produces `invalid_json` with its
line and column. The usual correction allowance applies, and the model is
asked to resend the whole answer. The inner value cannot become output or
reach a caller's answer checks.

Character positions count from 0 in the final turn's text; lines and columns
count from 1. Prose after the document may hold braces or brackets that are not
JSON (`{braces}`); one that does decode, such as a citation `[1]`, counts as a
second document.

A run corrects a reply cut off at an output limit with the cut-off guidance
(see [Cut-off replies](#cut-off-replies)), not a schema correction, so the
correction a model reads for a document it never closed is always the finished
form: it says the answer was not cut off, because "incomplete" read as a cut
leads a model to resend the same document.

## Schema-constrained answers

    nare run --yes --jsonl --contract 4 --provider openai --model MODEL \
      --base-url "$PROXY" --tools read --root "$PWD" \
      --schema answer.schema.json --structured-output json_schema "..."

`--structured-output json_schema` asks the backend to enforce the `--schema` at
decode time on the turns where that is possible, on every rail but fake. A constrained
turn sends **no tools** and the rail's own format. On the openai rail, the
OpenAI-compatible response format:

    "response_format": {"type": "json_schema",
                        "json_schema": {"name": "answer", "schema": {...}, "strict": true}}

On the anthropic and bedrock rails, Anthropic's structured outputs, beside any
`output_config.effort`:

    "output_config": {"format": {"type": "json_schema", "schema": {...}}}

The OpenAI rail also supports two explicit answer encodings on those same turns:

- `json_object` sends `response_format: {"type": "json_object"}`. This constrains
  JSON syntax only; nare enforces the complete declared schema locally.
- `tool_call` offers only the forced `nare_final_answer` function, whose parameters
  are the declared schema, with `parallel_tool_calls: false`. Exactly one answer
  function with no accompanying text is decoded into canonical answer text.
  Missing, wrong or mixed calls and malformed/duplicate-key arguments face the
  existing correction allowance. The answer function is never an action tool.
  Usage, refusal, truncation and streaming repetition handling are preserved.

Anthropic and Bedrock support `json_schema` only. No mode is substituted silently.

On these providers, [`schema_enforcement_failed`](https://platform.claude.com/docs/en/build-with-claude/structured-outputs/output-that-never-matches)
can end an HTTP 200 response. Nare counts the turn and usage, discards all
of its content and runs none of its tools. This also applies if some JSON
or a tool call looks complete. Live deltas may already have reached the
caller. Only the final result establishes success.

With an answer schema, this failure uses the same correction allowance as a
local validation error. It always costs one correction if granted. The error
code is `schema_enforcement_failed`. Once the allowance is spent, or if
there is no answer schema, the run ends with `status` `error` and
`stop_reason` `schema_violation`. A transport reply uses `schema_violation`
for this stop reason too. The failed message stays out of the transcript
on the correction turn and on resume.

Two kinds of turn are constrained:

- a structural correction turn, after a no-tool answer failed the schema. It
  replaces the free-text reprompt with tools offered; the reprompt text is the
  same;
- every turn of a run whose policy offers no tools.

After a tool-using run, the correction turn's transcript still holds the
run's `tool_use` and `tool_result` blocks while the request offers no tools.
The Anthropic Messages API accepts that shape: checked live on 2026-11-12 with
Claude Haiku 5.5 and Claude Sonnet 5.5, both ending `done`
([evidence](evidence/298/README.md)). The bedrock rail sends the same body and
is unchecked on AWS Bedrock (#301).

Tool-using turns are never constrained. Measured on vLLM behind LiteLLM, a
request carrying both tools and a json_schema response format cannot call a
tool: the model returns an invented schema-valid answer instead. A first
answer is known to be final only after it is generated, so a valid
unconstrained answer is accepted as before. `strict` is true so a backend that
cannot honour the schema refuses the request instead of answering freely.

nare's validator stays authoritative. A constrained answer is extracted and
validated like any other, and a correction that still fails ends the run with
`stop_reason` `schema_violation`. Each constrained turn records one
`progress` event whose `detail` is `{"structured_output": {"mode":
"json_schema", "tools_withheld": true|false}}`. It is recorded before the
request and emitted with that turn's events, so under `--stream` the turn's
live deltas can reach stdout first; count markers, do not use them to label
deltas. A resumed run offers tools again, because the correction round is
per-run state. A backend that returned tool calls on the tool-free correction
anyway would have them run, and the rest of the run would stay constrained
and tool-free; a backend following the OpenAI specification cannot. The forced
answer-function encoding instead refuses any other function as an invalid answer.
When `check` or `diagnose` reports domain errors, the next turn restores approved
tools even after a structural correction. This transition is persisted for
continuation and uses the same correction allowance, without an extra loop.

On the openai rail the schema is forwarded exactly as written, with its
references, composition and bounds; nare does not flatten or trim it to suit a
backend. A backend that cannot enforce some keyword refuses or ignores it under
its own rules, and nare's validator still checks the answer.

### Keyword limits on the anthropic rail

The bedrock rail sends the same body through the SDK's Bedrock client, so
everything in this section applies to it too, and its refusals name `bedrock`.

Anthropic refuses a keyword it cannot enforce with a 400 instead of ignoring
it, so the anthropic rail sends the schema through the Anthropic SDK's own
`transform_schema`. What the decode-time constraint then enforces, and what only
nare's validator checks after decoding:

| Keyword | At decode time | Checked by nare after decoding |
| --- | --- | --- |
| `type`, `properties`, `required`, `items`, `enum`, `anyOf`, `allOf`, local `$ref` and `$defs`, `minItems` of 0 or 1 | enforced | yes |
| `oneOf` | sent as `anyOf`, so exclusivity is not enforced | yes |
| `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `minLength`, `maxLength`, `pattern`, `maxItems`, `minItems` above 1, `uniqueItems`, `const`, `default` | moved into the description, not enforced | yes |
| `additionalProperties` | every object is sent closed (`false`), so a declared property is the only one decoded | yes |

`nare contract` names the keywords in the third row under
`structured_output.anthropic_not_enforced_at_decode`. A constrained answer that
breaks one of them fails validation as any answer does: the correction turn
follows, and a second failure ends the run with `schema_violation`.

These schemas are refused at startup on the anthropic rail (exit 2, nothing on
stdout, the reason on stderr), instead of with a 400 on the correction turn
after the first answer was spent:

- a subschema with no `type`, `anyOf`, `oneOf`, `allOf` or `$ref`, which the
  transform cannot convert;
- a map: a schema-valued `additionalProperties`, or `true` on an object that
  declares no properties, which a closed object would decode with no entries;
- `definitions` instead of `$defs`, which the transform does not carry;
- `allOf` with a `$ref`, which Anthropic does not support;
- an `enum` holding objects or arrays;
- more than 24 optional properties, or more than 16 properties with a union
  type (`anyOf` or a type list), Anthropic's documented limits for one
  request.

Anthropic can still refuse a schema past its internal grammar limits ("Schema
is too complex for compilation"); that is a provider failure (`stop_reason`
null), as a strict-mode refusal is on the openai rail.

`strict: true` follows OpenAI's strict mode, which refuses (HTTP 400) a schema
that does not mark every property required with `additionalProperties` false.
Such a refusal ends the run as a provider failure (`stop_reason` null), not as
`schema_violation`. vLLM enforces the schema without that restriction.

`--structured-output` without `--schema`, or with a schema the anthropic or
bedrock rail refuses, never starts (exit 2). The one exception is a resume whose budget is already
spent: it reports that result without building a transport, so no model is
called. In the library, `run(structured_output="json_schema")`
raises `ValueError` before any turn when there is no schema, the transport
does not set `supports_structured_output = True`, or the transport's
`check_response_schema(schema)` refuses the schema; a supporting transport's
`turn` and `stream_turn` accept a keyword-only `response_schema`. Without the
flag every request, event and session field is unchanged, and transports are
called with `(messages, tools)` only. Additional modes require the transport to
declare `structured_output_modes` and accept the `response_mode` keyword on
answer turns. A legacy supporting transport defaults to `json_schema` only; that
mode retains the existing signature without a new keyword. `nare contract`
advertises per-provider modes alongside the capability
under `structured_output`. The flag, event detail and discovery field are
additive and keep the contract version.

## Correction by resume

A caller whose own checks reject an answer can correct it without starting
over. The transcript is already in the session file, so a resume sends only
the correction, not the original prompt again:

    nare run --yes --jsonl --contract 4 --resume review.json \
      --tools none --max-turns 2 --schema stricter.schema.json \
      "Finding 2 cites the wrong file. Answer again with the file that holds it."

- The prompt is appended to the transcript as a follow-up, so the model
  answers with the whole earlier run in view.
- `--tools none` offers no tools: every turn is an answer. With
  `--structured-output json_schema` on the openai provider, every turn of
  such a run is constrained (see
  [Schema-constrained answers](#schema-constrained-answers)).
- `--max-turns 2` allows the answer and nare's one schema correction turn.
  The correction round is per run, so a resume has its own. A second invalid
  answer ends the run `error`/`schema_violation`, exit 1.
- The system prompt the session recorded is sent again unless a system option
  is given (see [System prompt input](#system-prompt-input)).
- Budgets carry over: usage is cumulative across resumes, and persisted token
  and dollar limits still apply unless a flag or the environment overrides
  them. A session already at a limit refuses before any model call (see
  [Budgets and partial results](#budgets-and-partial-results)).
  `--max-turns` counts this invocation only.

### A changed schema

The session records the SHA-256 of the schema it stated to the model, in
`schema_sha256`, computed over the schema's JSON with sorted keys and no
whitespace, so reordering keys or reformatting the file is not a change.

- The same schema on a resume adds nothing to the transcript.
- A different schema adds one user message before the first turn, after the
  follow-up prompt: `The required JSON Schema has changed.` and then the new
  schema, stated exactly as the first one was. One `progress` event says so,
  with `detail` `{"schema": {"changed": true}}`, and the new digest is
  recorded. Answers are validated against the new schema.
- A retained `output` that does not satisfy the new schema is dropped, so
  `result.output` is always a document that passes the schema this run was
  given. One that does satisfy it is kept.
- A resume without `--schema` states nothing and validates nothing.
- A file saved before nare recorded the digest has `schema_sha256` absent. Its
  first resume with a schema states nothing new, as before, and records the
  digest from then on.

A `schema_sha256` that is neither a string nor `null` makes the session file
malformed (exit 2). The session field and the event detail are additive and
keep the contract version.

## Forking a saved session

`--fork` branches a saved session. It resumes the file at `--resume PATH`, but
writes the continued session to `--session`, a new file, and never to PATH:

    nare run --yes --jsonl --resume review.json --fork \
      --session review-alt.json "Try the other approach."

- `--fork` needs `--resume PATH` and `--session PATH`. Exit 2, with nothing on
  stdout and no model call, when either is missing, when `--session` names the
  resumed file, or when `--session` already exists. A fork never overwrites.
- PATH is only read. Its bytes are the same after the run, whatever the run
  does, including a failure or an interruption.
- The new file has a new session `id`, reported as `session_id` on the result
  line. Its transcript is the one PATH held, then the prompt, as on a resume.
- Redaction, the recorded system prompt and budgets apply exactly as on a
  resume. So does the changed-prefix rule: a fork that changes the tool set or
  the system prompt drops the signed thinking from the new file, says so in a
  `progress` event, and leaves the thinking in PATH.
- A `progress` event with `detail` `{"fork": {...}}` says the fork happened,
  before the first turn.
- Process groups a bash call left running in PATH are not carried over: the new
  file does not offer to kill them.
- `nare tui --resume PATH --fork --session NEW` takes the same flag with the
  same rules, and the same exit 2 refusals. Inside a running `nare tui`, the
  command `/fork PATH` does the same from the current conversation: it writes
  the conversation so far to a new file at PATH and continues there. It
  refuses an existing file, the session's own file, and a fork while a turn is
  running, and says so in the transcript. The original is not written from the
  fork point on, so it stays as it was then.

The new file records where it came from in its `forked_from` field: an object
or `null` (`null` in every file that is not a fork). It is redacted on save,
like the system prompt.

| Key | Meaning |
| --- | --- |
| `session_id` | The `id` of the session forked from |
| `turn` | Its `turns` count when the fork was made |
| `path` | The absolute path it was read from, or `null` for a library fork given none |

A caller that reads `forked_from` before it trusts a file's history knows which
run the branch came from. The field, the event detail and the flag are additive
and keep the contract version.

The same operation in Python is `nare.fork(session, source=path)`. It returns a
copy with a new `id` and the `forked_from` record, and leaves `session` as it
was. Call `reopen` on the copy with the follow-up, as the command line does,
then `run` it, and `save` it to a new path. `transport` is one built with
`make_transport`, as in [Choosing a transport](#choosing-a-transport):

    from pathlib import Path

    from nare import fork, loads, run
    from nare.session import reopen, save

    original = loads(Path("review.json").read_text(encoding="utf-8"))
    branch = fork(original, source="review.json")
    reopen(branch, "Try the other approach.")
    async for event in run(branch, transport=transport):
        ...  # as in "run and step"
    save(branch, "review-alt.json")

## Prompt-cache breakpoints

    nare run --yes --jsonl --provider openai --model MODEL \
      --base-url "$PROXY" --cache-breakpoints "..."

The anthropic rail always marks two prompt-cache breakpoints: the newest
block of the transcript and the last tool. `--cache-breakpoints`, or
`NARE_CACHE_BREAKPOINTS` set to `1`, `true` or `yes`, marks the same two
positions on the openai rail with `cache_control: {"type": "ephemeral"}`.
Chat Completions has no breakpoint of its own; the marker is for a proxy that
forwards it to a backend that caches, such as LiteLLM in front of Anthropic or
Bedrock. Where the marker goes:

- the last message's last content part. A string content becomes one text
  part carrying the marker; a tool message's content becomes a list of one
  text part. A tool result's image travels in a user message after its tool
  message, so the image part is the end of that block and carries the marker.
- the last tool call, when the last message is an assistant tool call.
- the last tool's `function` object, when the request offers tools. A
  schema-constrained turn offers none, so it marks none.

The system prompt is not marked, matching the anthropic rail. A caching
backend orders the prefix as tools, system prompt, messages, so the tool marker
caches the tools alone and the newest-block marker caches all three. Thinking is never sent
back, so a transcript that ends on thinking marks the block before it, as the
anthropic rail does. Only the marked message changes shape. Every earlier
message is the same bytes as an unmarked request, so last turn's prefix is
still this turn's prefix.

The option is off by default, and without it every request is byte-identical
to a request from before the option existed. When it is on and the server
answers with a 4xx, the error keeps the server's reason and adds that the
request carried breakpoints and that `--cache-breakpoints`
(`NARE_CACHE_BREAKPOINTS`) is the option to turn off. nare does not detect
whether a proxy's backend caches. A cache hit is reported as `cache_read`
(`prompt_tokens_details.cached_tokens`), and a backend that ignores the marker
reports zero. The anthropic provider accepts the option and changes nothing,
since it always marks. `nare contract` advertises it under
`cache_breakpoints`; the flag and discovery field are additive and keep the
contract version.

Servers with automatic prefix caching (OpenAI, vLLM with prefix caching on,
and others) need no marker, but they hit only on a stable prefix. nare keeps
its own part stable: the system prompt is fixed for a run, and tools are
offered in a fixed order (built-in tools first, then MCP tools in the order
their servers list them, or with `--mcp-defer` the three meta tools in their place;
see [MCP tool deferral](#mcp-tool-deferral)). A caller keeps the rest stable: the same `--tools` and
the same MCP configuration across turns and resumes. A resume with no system
option sends the system prompt the session recorded (see
[System prompt input](#system-prompt-input)), so the system prompt stays stable
without being resent. Context elision rewrites old tool results, so the
turn that elides reads back only the prefix in front of the first rewritten
message, and the turns after it hit again. A summary request (`--compaction
summary`) is the previous request's own prefix, up to the two turns it keeps,
plus one instruction, so it can read nearly all of its input from the cache. The
turn after it changes the first message, so it writes the whole, now smaller,
transcript to the cache again, and the turns after it read it back.
