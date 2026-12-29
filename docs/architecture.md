# nare architecture

Written after the skeleton ran, describing what is there.

## The shape

The core is a library. Every surface is a thin adapter over it.

    cli.py            argparse, JSONL out, session file in and out
      |
      v
    loop.py           step() and run() — turn counting, status, events
      |          \
      |           v
      |         tools.py     seven tools, their schemas, dispatch, approval,
      |                      and the policy that narrows both
      v
    transport/        everything vendor-shaped, turn() plus context_window()
                      anthropic.py, openai.py and the scripted replay.py;
                      which rail is configuration

`events.py` depends on nothing at all, and `images.py` on nothing else in nare.
`session.py` depends on `events.py`, because a session carries the events its
steps produced, and on `images.py`, for the image block a user turn can hold.
`session.py` also imports the contract identity. Events drain to callers rather than persisting in sessions.
Everything else sits on those two.

## The layer boundary

The transport owns client construction, base_url and auth, the request and
response wire format, tool schema translation, sampling parameters, the
request timeout, which failures are transient (`transient()`, which a
transport may refine with its own `transient` method), and `stop_reason` and
`usage` normalization.

Everything else stays above it: the loop, turn counting, status, tool
execution, approval, events and redaction, and cost in dollars. Resending a
transient failure is the loop's (`RetryPolicy`), because a retry is an event
and a count, and because only the loop knows a failed attempt left no turn
and no usage behind. The SDK's own retries are off, so the caller's budget is
the only one.

Tool schema translation is the easy one to misplace. `TOOL_SCHEMAS` are
Anthropic-shaped; a future OpenAI transport converts them at its own edge. If
that conversion lands anywhere but the transport, the layer leaks on the day
the second transport arrives.

## What nare knows nothing about

Git, GitHub, pull requests, branches, cards, roles, review cycles, lifecycle.
A caller derives all of that from four statuses plus work it does itself. A
change that teaches nare any of those words is crossing the boundary.

Nor does nare know its callers. It names no other product in its code, flags,
tools or documentation, and defines its contracts on its own terms; a caller's
adapter maps them onto that caller's types. See
[ADR 0008](adr/0008-caller-agnostic.md). A test fails when a caller's name
appears.

## Determinism

`step()` is a function of a session and a transport. `FakeProvider` replays a
scripted list of replies, inherits nothing, and imports no vendor code, so
every path is an ordinary unit test with no mocking framework and no network.
The one live test is deselected by default.

`transport/replay.py` is the shipped counterpart for callers:
`--provider fake --replay FILE` replays a JSON script through the real CLI, so
a caller tests its integration with no key. It sits below the transport line
like the vendor arms, imports no vendor code, and checks the whole script at
startup. The scripts in `docs/replay/` run in nare's own tests, so the
examples a caller copies cannot rot.

## Known ceilings

Extension points are marked in the source with `ponytail:` comments.

- Tool calls dispatch sequentially in `loop.py`. `asyncio.gather` is the
  upgrade once a run is measurably slow because of it.
- `make_transport()` has one `match` arm per rail. The arms are the extension
  point; a registry is slice 4.
- `search` holds each text file in memory whole while it matches it, so the
  digest in its evidence is of the bytes it matched. Hashing while streaming
  is the upgrade for files larger than memory.

## Read evidence

`dispatch()` hands each successful `read`, `list` and `search` a record of
what it returned through an `evidence` callback, as it hands a left-running
process group to `left_running`: never on the `tool_result` block, which a
transport sends as it is. `loop.py` turns the record into a `progress` event
and appends the event's (redacted) copy to `Session.evidence`, so the stream
and the file agree. A read reads its file once and hashes the buffer it
decodes. See [the contract](contract.md#read-evidence).

## Tool results

`step()` emits one `progress` event per tool result once the turn's results are
final: after nare has answered every call it wrote itself (a truncated turn, an
`ask` beside other calls, a dispatch that died) and rewritten an undelivered
`ask`, so the event and the transcript never disagree. Every event of a call
carries its `tool_use_id` as a top-level `Event` field; `Event.wire()` leaves
the key out of any other line. See [the contract](contract.md#tool-results).

## Measuring it

`tests/` proves the harness honours its contract given a scripted model.
`benchmarks/` asks the other question - whether real tasks get done, at what
quality, for how many tokens - by running the real thing in a container. It is
development tooling, excluded from the wheel, and it is where a change to a
tool description or the turn budget is shown to have helped. See
[benchmarks/README.md](../benchmarks/README.md) and ADR 0007.

## Context and accounting

`compact.py` elides old tool-result bodies, and then old `write` and `edit`
inputs, before each call. The 80%/60% thresholds use measured last input plus
appended serialized characters at four characters per token. Persisted
message-count and character boundaries allow the estimate to account for merged
feedback and prefix elision across resumes. A fresh/legacy session estimates
the whole transcript. The estimate is a heuristic; protected context can still
cause a `context` stop, and provider rejection still maps to `max_tokens`.

With `--compaction summary` (library `compaction="summary"`) a model-written
summary comes first: at the same 80% point the model summarizes its turns
before the last two, and the summary replaces them in the first message, after
the task and the user's own words. `compact.py` plans the request
(`plan_summary`) and applies the reply (`apply_summary`), and stays pure;
`loop.step()` makes the call through the run's transport and accounts for it.
When no summary is applied, `compact.py` elides as in the default mode,
`elide`.

Transports report normalized token categories and raw reported cost. Backend
window discovery stays below the transport boundary. `accounting.py` prices
normalized usage above that boundary; unknown dollars propagate through totals.
`loop.run()` owns cumulative budget enforcement, including the exhausted resume
guard and done/blocked precedence. The CLI validates settings before vendor
construction, records effective limits and emits machine-readable usage.

The CLI subprocess tests replace only transport construction. Parsing, tools,
step/run, persistence, JSONL rendering and exit codes all execute normally. The
[issue 41 evidence](evidence/41/README.md) includes an offline 32000-window
benchmark probe. No claim about live model quality follows from scripted replies.
