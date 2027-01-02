# nare

A standalone agent harness: a headless CLI and a library that run a model
against a project's tools and report what happened as typed events, a session
file and an exit code.

    curl -fsSL https://github.com/ViviDynamics/nare/releases/latest/download/install.sh | sh
    nare auth login                     # VanikAI, model glm-5.3-flash
    nare "fix the failing test"         # the terminal UI, with that first task
    nare -p "what does this repo do?"   # one-shot: the answer on stdout

Programs drive `nare run --yes --jsonl`, the [machine contract](docs/contract.md).

## Install

On Linux or macOS, one command installs the newest release with its terminal UI:

    curl -fsSL https://github.com/ViviDynamics/nare/releases/latest/download/install.sh | sh

**Set up Nare in this project** · Copy this prompt into your coding agent, or
follow the [first-session guide](docs/first-session.md) yourself.

```text
Set up Nare in this project. Follow the guide at
https://github.com/ViviDynamics/nare/blob/main/docs/first-session.md
Reuse my installation and provider settings. Ask only for missing choices,
and let me enter credentials privately. Verify the installed version and a
read-only model session, then show me how to open the TUI.
```

Once your [provider](#providers) is configured, run `nare tui` from the
project directory to open the terminal UI.

It needs only `curl`. nare installs as a [uv](https://docs.astral.sh/uv/) tool
in its own environment, and the script uses the uv it finds. When there is
none, it says so and installs uv into `~/.local/bin` with Astral's official
installer (`https://astral.sh/uv/install.sh`, which also adds that directory to
your shell profile, as it does by default), without asking; install uv yourself
first if you would rather run that step on your own. uv brings Python 3.12 or
newer if the machine has none. The `nare` command lands in uv's tool bin
directory (`uv tool dir --bin`, usually `~/.local/bin`), and when that is not
on `PATH` the script prints the exact `export PATH=...` line for the current
shell. Running the command again reinstalls cleanly, and moves to the newest
release when there is one. `uv tool uninstall nare` removes nare.

Without the terminal UI, for CI and other callers with no terminal, add
`--no-tui` (after `sh -s --`, since the script comes in on stdin), or set
`NARE_INSTALL_NO_TUI=1`:

    curl -fsSL https://github.com/ViviDynamics/nare/releases/latest/download/install.sh | sh -s -- --no-tui
    curl -fsSL https://github.com/ViviDynamics/nare/releases/latest/download/install.sh | NARE_INSTALL_NO_TUI=1 sh

To pin a release, put its version where `latest/download` was. This is the
line to copy into docs and scripts:

    curl -fsSL https://github.com/ViviDynamics/nare/releases/download/<version>/install.sh | sh

The script is bound to the release it came from: it downloads that release's
wheel by its exact tag, checks it against the SHA-256 written into the script
when the release was built, and refuses to install anything else; on a
mismatch it installs nothing, uv included. The verified wheel is kept in
`~/.local/share/nare/wheels` (under `XDG_DATA_HOME` when that is set), because
uv reads it again on `uv tool upgrade`. Releases since 2026.11.113 carry the
script. The ones from before it learned to install uv and to take `--no-tui`
need uv already installed and take no options; `sh install.sh --help` says
what a release's script accepts.

For anything that records what produced a result, pin a version: `latest` is
fine for a look around and wrong for that. A published release is never deleted or moved,
so a pin keeps working; see [the release policy](docs/contract.md#releases).
The newest release is on the [releases page](https://github.com/ViviDynamics/nare/releases/latest),
or `gh release view --repo ViviDynamics/nare --json tagName --jq .tagName`.
`nare --version` prints the installed release, the `result` line carries it as
`nare`, and so does the session file. A caller records the version that
produced a result rather than whatever main was that day.

On Windows, only the part of the Python library that needs no shell works. The
command line and the installer do not support it. See
[on Windows](docs/contract.md#on-windows).

### Other ways to install

Every release also publishes a wheel and a container image, which is how
releases older than the installer are installed. nare is not on PyPI, so
`pip install nare` does not work and this file will not pretend it does.

    # wheel, from the release (add the tui extra for the terminal UI)
    V=2026.12.24
    uv tool install --python 3.12 "https://github.com/ViviDynamics/nare/releases/download/$V/nare-$V-py3-none-any.whl"
    uv tool install --python 3.12 "nare[tui] @ https://github.com/ViviDynamics/nare/releases/download/$V/nare-$V-py3-none-any.whl"

    # container, same argv as the CLI
    docker run --rm -e VANIK_API_KEY -v "$PWD:/work" \
      ghcr.io/vividynamics/nare:$V run --yes --jsonl --provider vanik --model glm-5.3-flash "..."

    # from source, at a tag
    pip install "git+https://github.com/ViviDynamics/nare@$V"

**From the container image's dist directory.** The image runs Python 3.12,
so a build on another Python cannot copy nare's installed environment out of
it. It can copy the release's own wheel: every image after 2026.12.2 keeps it
in `/opt/nare-dist/`, with a `requirements.txt` that pins nare's base runtime
dependencies (no extras) with their hashes, exported from the release's
`uv.lock`:

    /opt/nare-dist/nare-<version>-py3-none-any.whl
    /opt/nare-dist/requirements.txt

An image named in `COPY --from` is pulled with the build's other images, so
the install itself fetches from pypi.org and files.pythonhosted.org and from
nothing else: no clone, no release download, no fetch from github.com. Pin the
image by digest (`docker buildx imagetools inspect
ghcr.io/vividynamics/nare:<version>` prints it), so the bytes cannot change
under the tag:

    FROM python:3.14-slim
    COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv
    COPY --from=ghcr.io/vividynamics/nare:<version>@sha256:<digest> /opt/nare-dist/ /tmp/nare-dist/
    ENV UV_PYTHON_DOWNLOADS=never
    RUN uv venv --python /usr/local/bin/python3 /opt/nare \
        && uv pip install --python /opt/nare/bin/python --require-hashes \
           -r /tmp/nare-dist/requirements.txt \
        && uv pip install --python /opt/nare/bin/python --no-deps \
           /tmp/nare-dist/nare-<version>-py3-none-any.whl \
        && rm -rf /tmp/nare-dist
    ENV PATH=/opt/nare/bin:$PATH

`--require-hashes` refuses any dependency that is not the exact file the lock
names, and `--no-deps` keeps the wheel from pulling anything the file does not
list. `UV_PYTHON_DOWNLOADS=never` keeps uv on the base image's Python rather
than downloading one. The release workflow installs these two files this way,
on Python 3.12 and 3.14, before it pushes the image, and again from the
published image after. The `tui`, `acp` and `bedrock` extras are not in the file; a
caller that needs one adds its packages with their own hashes.

## Providers

Nare defaults to **VanikAI** with **glm-5.3-flash**. For staging, run
`export NARE_PROVIDER=vanik-staging` before `nare auth login`. Production
and staging have separate keys. If one is missing, Nare stops and names it.

If you previously relied on the Anthropic default, set
`NARE_PROVIDER=anthropic` to keep using that account and `claude-sonnet-5`.
A custom `--base-url` or `NARE_BASE_URL` without an explicit provider
keeps its Anthropic protocol and key. The two standard VanikAI endpoints
select their corresponding deployment. A provider flag takes precedence
over the environment.

`--provider anthropic` speaks Anthropic's API and reads `ANTHROPIC_API_KEY`. `--provider
openai` speaks Chat Completions, which is also what a LiteLLM proxy, vLLM,
llama.cpp and Ollama speak, and reads `OPENAI_API_KEY`; point it anywhere with
`--base-url`. `--provider bedrock` is the Anthropic rail reached through AWS,
and `--provider vanik` is the Chat Completions rail on the Vanik AI API.

To keep a key without exporting it in every shell, store it once:

    nare auth login                      # typed with the input hidden
    printf %s "$KEY" | nare auth login --provider openai --with-api-key
    nare auth status                     # where each key comes from, never the key
    nare auth logout --provider openai

`nare login` and `nare logout` are the same commands, as Codex spells them, and
`nare login status` is `nare auth status`. The key goes to
`~/.nare/credentials.json` (under `NARE_HOME`), mode 0600, and never through
argv. The environment variable, when set, wins over a stored key, for every
command including `nare run`. `nare auth status` exits 0 when the default
provider (`NARE_PROVIDER`, normally `vanik`) has a key and 1 when not; for
bedrock it reports whether the AWS credential chain resolves, and `fake` needs
none. Under `NARE_PROVIDER=fake`, `nare auth login` stores a VanikAI key;
`nare auth logout` under fake or bedrock removes nothing unless `--provider`
names a key; and a `NARE_PROVIDER` nare does not know is an exit 2 for all
three, never taken for VanikAI. Nothing prompts without a terminal:
`nare auth login` there needs `--with-api-key`. `nare`, `nare "<task>"` and
`nare -p` with no key say so in one line, naming `nare auth login`.

### Claude on Amazon Bedrock

`--provider bedrock` calls Claude on Amazon Bedrock directly, with no API key
and no proxy. The request, streaming, tools, thinking, usage and retries are
the anthropic rail's. Credentials come from the standard AWS chain: the
`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` pair, `AWS_PROFILE` (SSO
profiles included), IRSA web identity in EKS, or an instance role. An
`AWS_BEARER_TOKEN_BEDROCK` bearer token works too. The region comes from
`--region`, then `NARE_AWS_REGION`, `AWS_REGION`, `AWS_DEFAULT_REGION`, and the
active profile's region in the AWS config file. A missing region or credential
exits 2 and names both.

    nare run --yes --provider bedrock --region us-east-1 \
      --model us.anthropic.claude-sonnet-4-5-20250929-v1:0 "..."

`--model` takes a Bedrock model or inference-profile ID. The base install does
not carry the AWS signer: `pip install 'nare[bedrock]'` adds it, and the
container image includes it. `--base-url` sets the Bedrock runtime endpoint,
for a VPC interface endpoint. Context-window discovery is skipped, so pass
`--context-window` when the model's window matters. `--structured-output` sends
the anthropic rail's `output_config.format`, and `--temperature` is refused, as
on the anthropic rail. Bash commands do not see the AWS credential variables, as they do not see
the provider keys. The IAM actions the rail needs are `bedrock:InvokeModel` and
`bedrock:InvokeModelWithResponseStream` on the model or inference profile.

For recognizable Claude 3 and Claude 4 through 4.6 IDs, nare sends
`anthropic_version` as `bedrock-2023-05-31` before the SDK signs the request.
[These models require the older API version on Bedrock](https://platform.claude.com/docs/en/build-with-claude/claude-on-amazon-bedrock-legacy).
Newer models and opaque profile IDs keep the installed SDK's default. If an
opaque profile points to an older model, use an ID that includes the model
name or an SDK version compatible with that model.

The rail is tested offline, with the real SDK client, real SigV4 signing and an
AWS event stream. Against a self-hosted Bedrock-compatible endpoint, the wire path
is verified: SigV4 signing, the InvokeModel request bodies, tool calls and their
results, structured output, effort, thinking, the turn-limit summary request and
usage ([evidence](docs/evidence/269/README.md)). Streaming did not complete on that
endpoint, because its stream framing differs from AWS's.

Against AWS Bedrock itself, no turn has completed yet, so none of these features is
verified there. Still open on AWS: streaming, prompt-cache counters, cut-off stop
reasons, a fixed thinking budget on Haiku 4.5, and bash credential withholding
([#301](https://github.com/ViviDynamics/nare/issues/301), tracking
[#269](https://github.com/ViviDynamics/nare/issues/269)).

### Vanik AI

`--provider vanik` calls the [Vanik AI](https://vanikai.com) inference API at
`https://api.vanikai.com/v1` and reads `VANIK_API_KEY`. `--provider
vanik-staging` is the same provider on the staging deployment,
`https://api.vanikai.dev/v1`, with its own key in `VANIK_STAGING_API_KEY`,
since the two deployments issue separate keys. Request keys in the Vanik console. `nare auth login --provider vanik` (or
`vanik-staging`) stores one, as for the other providers.

    nare run --yes --provider vanik --model glm-5.3-flash "..."
    nare run --yes --model vanik-staging/glm-5.3-flash "..."

Vanik uses Chat Completions. Nare streams requests to keep the connection
open during long turns. `--stream` controls whether you see partial replies.
Nare honors `retriable: false` in HTTP and streaming errors. With
`--capacity-queue`, Nare waits for capacity when a key reaches its concurrency
limit, no host can serve a request, a host yields (`host_yielded`), or a
gateway returns HTTP 503 with `X-Original-Status`. See the
[queue rules](docs/contract.md#capacity-queueing) for retry limits and delays.

Vanik can route a chat to your own serving host with an HTTP 307. Nare
follows one absolute HTTPS redirect and sends the exact request body
without your API key. If the host cannot be reached, Nare can fall back
to the API once. A certificate failure stops the request.

If your serving host uses a private certificate authority, set
`NARE_VANIK_DIRECT_CA_FILE` to the path of its PEM CA bundle. In Python,
pass `direct_ca_file` to `make_transport` or `VanikTransport`. This adds
trust only for the serving host. The API keeps its usual TLS settings.
See [Vanik routing](docs/contract.md#vanik-routing) for the fallback rules.

When available, the model resource supplies the combined context limit and
maximum output size. Nare respects smaller limits you set. Without
`--max-tokens`, Vanik chooses the output cap. `--effort max` maps to `xhigh`
unless the model explicitly advertises `max`. These providers take text only.

`--base-url` overrides either endpoint. To run the optional staging test,
set `VANIK_STAGING_API_KEY` and run
`uv run pytest -m live tests/test_vanik_transport.py`. Set
`VANIK_STAGING_MODEL` to select a different model.

### Checking a model

    nare doctor --provider vanik-staging --model glm-5.3-flash --json
    nare doctor -m vanik/glm-5.3-flash -m anthropic/claude-sonnet-5

`doctor` makes up to four billable model requests per model. It checks a
streamed reply, a schema-constrained answer and a tool call with known
arguments. It then saves and reloads the conversation in memory and checks
whether the model returns a fresh random tool result. The probes use
synthetic data and have no access to project tools. Exit 0 means all
requested checks passed. `--timeout` limits each probe in seconds.

### Proxy settings and retries

For a LiteLLM proxy, `--proxy-num-retries 0` sends `num_retries: 0` on every
OpenAI-compatible request, including streamed and schema-constrained turns.
The option accepts a nonnegative integer and is omitted by default, preserving
the existing request. It controls proxy retries only; verify fallbacks and the
proxy's support separately. Other providers refuse the option.

    nare run --yes --provider openai \
      --base-url https://your-proxy/v1 --model some/model "..."

Nare retries timeouts, lost connections, replies missing their finish
reason, rate limits and common gateway failures. A billing or balance
failure stops immediately with `failure.reason` set to `quota`.
`--request-retries N` (default 3, 0 turns it off) and
`--request-retry-seconds S` (default 60) bound it per request, and
`--request-timeout S` (default 600) sets the HTTP timeout. Each has a
`NARE_REQUEST_*` environment variable. Providers can request or veto a
retry with `x-should-retry`. Nare never retries HTTP 401 or 403, even
when the provider asks it to. When a failure includes a valid retry delay,
`failure.retry_after_ms` reports it even if it exceeds the wait budget.
Each retry emits a `progress` event, and `result` counts them in `retries`.
See [provider retries](docs/contract.md#provider-retries-and-the-request-timeout).

If the provider says the prompt is too long before it starts answering,
Nare can shorten older tool history and try once with a smaller request.
It keeps the last two turns and never repeats a tool call to recover.
`--request-retries 0` disables this fallback. See
[context recovery](docs/contract.md#context-recovery).

A provider or proxy that refuses a request for capacity before it dispatches
anything (HTTP 429 with a capacity marker) can be waited out with
`--capacity-queue`, which resends the same request. It is off by default and is
not a retry: it has its own limits (`--capacity-wait-seconds`,
`--capacity-refusals`) and its own counts in the `result` line. See
[capacity queueing](docs/contract.md#capacity-queueing).

`--capacity-adaptive` (with `--capacity-queue`) goes further: it keeps a limit on
the requests in flight to each provider route and cuts it on refusals, then
raises it again after a quiet period. `--capacity-shared-dir` shares that limit
across the nare processes on one host. See
[adaptive capacity](docs/contract.md#adaptive-capacity).

`--effort` takes `low`, `medium`, `high`, `xhigh` or `max`. On the anthropic
rail it sends `output_config.effort` with adaptive thinking; on the openai rail
it is passed through as `reasoning_effort`, and what a level means is the
server's. For an older Claude model that still needs a fixed thinking budget,
`--thinking-budget TOKENS` (anthropic only) sends one instead. See
[reasoning effort](docs/contract.md#reasoning-effort).

Use `--adaptive-effort` to pick low, medium or high effort from the task
and increase it after a failed work or domain check. This is opt-in and
keeps the original output limit. Use it on an endpoint that supports
reasoning effort. Measure your workload with the [verified task
comparison](benchmarks/README.md#cost-per-verified-task).

Which rail matters for reasoning models. A model whose reasoning and answer
arrive together can lose words or whole answers when a proxy translates to
Anthropic's shape. LiteLLM can drop the start of an answer where reasoning
switches to text, making replies start mid-sentence or appear silent. nare
warns once per transport when a reply contains unsigned thinking, a sign of
proxy translation. Use `--provider openai` for these models, or configure the
proxy to route them through its OpenAI adapter. The routes use different API
keys, so nare does not switch automatically. On the openai rail the reasoning
arrives as a `thinking` event and the answer stays the answer.

On the anthropic rail nare marks the newest message and the last tool for
prompt caching, so a backend that caches reads each turn's history back at its
cache price. Thinking that arrives without a signature, which is what a proxy
makes when it translates a reasoning model, is kept in the session but not sent
back to the model, and neither is empty text.

The openai rail marks nothing by default, because some OpenAI-compatible
servers reject a field they do not know. `--cache-breakpoints` (env:
`NARE_CACHE_BREAKPOINTS=1`) marks the same two positions with
`cache_control: {"type": "ephemeral"}`, for a proxy such as LiteLLM that
forwards it to a backend that caches. If a server refuses the request, the
error names the option to turn off. See
[prompt-cache breakpoints](docs/contract.md#prompt-cache-breakpoints).

There is no `--api-key` flag on either: argv is world-readable through `ps`
and `/proc`.

The fake rail is for tests. `--provider fake --replay script.json` replays a
scripted list of replies, with no key and no network, through the real tools,
session file, events and exit codes, so a caller's CI can cover a blocked run,
a truncated turn and a transport error. See
[scripted runs](docs/contract.md#scripted-runs) for the format and the four
example scripts.

## Use

For a person, nare takes the shape Claude Code and Codex share:

| Command | What it does |
| --- | --- |
| `nare` | Opens the [terminal UI](#terminal-ui) |
| `nare "<task>"` | Opens it with that first task. Without the `tui` extra, a plain line-mode session at the terminal that asks before each change and each command, then takes follow-ups until Ctrl-D |
| `nare -p "<task>"`, `--print` | One-shot: the answer on stdout, progress on stderr |
| `nare exec "<task>"` | The same as `nare -p`, in Codex's spelling |

All four work in the current directory, which is the root the file tools are
confined to (`--root` changes it). A task that is a command's name goes after
`--`: `nare -- run`.

`nare -p` and `nare exec` take every `nare run` flag. Piped stdin is extra
context, added after the task in a `<stdin>` block (`cat f.py | nare -p
"explain"`), if it starts or ends within 1 second; a pipe left open and idle is
skipped with a note on stderr, so it cannot hang them (`NARE_STDIN_WAIT_SECONDS`
waits longer for a slow producer). With no task, or `-`,
stdin is the whole prompt (`git diff | nare -p`), and on a resume the
follow-up (`echo "now fix it" | nare -p -c`). The exact rules are in
[the contract](docs/contract.md#the-person-facing-commands).
`--output-format text` (the default) prints the answer alone, `json` the
`result` line alone, and `stream-json` (or `--json`, or `--jsonl`) the event
stream and the result line exactly as `nare run --jsonl` prints them. With no
permission flag, a tool call that would change something or run a command is
denied, reported on stderr and told to the model, and the run goes on; reads
and read-only commands run. `--yes`, `--dangerously-skip-permissions` or
`--yolo` approves every call.

In a project with an `AGENTS.md` (or a `CLAUDE.md`), the person-facing forms
follow it: they read `~/.nare/AGENTS.md`, then one file per directory from the
project root down to the working directory, after nare's system prompt and
before `--append-system-prompt`, 32 KiB at most. `--no-project-instructions`
leaves them out. `nare run` never reads them unless given
`--project-instructions`. See [project instructions](docs/contract.md#project-instructions).

nare also takes Claude Code's and Codex's spellings of its flags:
`--append-system-prompt`, `--system-prompt`, `--dangerously-skip-permissions`,
`--yolo`, `--allowedTools "Bash(git log:*),Read"`, `--permission-mode`, `-a`,
`-s`, `--max-budget-usd`, `--json-schema`, `--output-schema`, `-m
provider/model` and `--add-dir`, each onto the nare flag it stands for. As in
Claude Code, `--allowedTools` approves the tools it names and leaves the others
available; `--tools` is what narrows the set. That is contract version 4:
under version 3 the flag narrowed, so a caller moving to `--contract 4` moves
any narrowing `--allowedTools` to `--tools`. See
[other tools' spellings](docs/contract.md#other-tools-spellings).

Sessions are kept for you. `nare`, `nare "<task>"`, `nare -p` and `nare exec`
save to `~/.nare/sessions/<project>/`, one folder per working directory, unless
`--session PATH` says otherwise. `-c` (`--continue`) continues the newest
session started in this directory, `-r <id>` (`--resume`) the one with that id
or at that path, and `--fork-session` with either writes the continuation as a
new session and leaves the original as it was. `nare sessions` lists this
directory's sessions (id, started, status, first prompt; `--json` for data).
Codex's spellings work too: `nare resume [--last|<id>]`, `nare fork
[--last|<id>]` and `nare exec resume [--last|<id>] "<prompt>"`. `nare resume`
with neither opens the picker.

    nare -p "find the flaky test"
    nare -p -c "now fix it"

For a program, `nare run` is the [machine contract](docs/contract.md):

    nare run --yes --jsonl "add a docstring to foo() in bar.py"

Stdout is typed JSONL, terminated by one `result` line carrying status,
questions, usage, and stop_reason. `usage.total` is the token count to use
(cache included, what `--budget-tokens` counts), and a `done` run carries its
final reply in `text`. Stderr is logging. `--session PATH` writes
the session, and `--resume PATH` continues it. The file is redacted, and from
the first message redaction changes on it leaves out signed and redacted
thinking, because newer Claude models reject thinking whose earlier context
changed. A file an older nare saved has that thinking removed when it loads.

Use `--prompt-file prompt.txt`, or positional `-` with stdin, to send a prompt
without putting its text in argv. Both routes read UTF-8 exactly and work with
`--resume`; choose one source. See [the input contract](docs/contract.md#prompt-input).

`--yes` approves every tool call, including `bash`. nare runs
model-generated shell commands with your privileges. Unless you pass
`--bash-sandbox`, it has no sandbox of its own, so treat it like piping a
script you have not read: run it in a container, a VM, or a throwaway checkout.

Without `--yes`, `nare run` at a terminal asks before each tool call the
terminal UI would ask about (**y**, **n** with an optional reason, **a** for
always), on stderr. With no terminal on stdin, as when a program spawns it, it
refuses to start and exits 2, as it always has.

nare sends a short default system prompt that keeps the agent in scope: no
installs, long-lived services or commits unless asked, claims limited to what
tool output showed, and a list of anything it left running. `--system TEXT`
replaces that prompt, and `--system ''` sends none. `--append-system TEXT`
adds to whichever prompt is in effect, which is how a caller adds a persona
and keeps the rules. A run with `--tools none` gets no default, because every
rule in it is about tools. Some OpenAI-compatible servers refuse a system
message, such as o1-mini or a model whose chat template has no system role;
run those with `--system ''`. `--system-file PATH` and
`--append-system-file PATH` read the same text from a UTF-8 file, which keeps a
long prompt out of argv. The session records the system prompt it sent, and a
`--resume` without a system option sends that one again.

Two flags narrow a run. `--tools read,bash` allows only the tools you name,
and `--tools none` allows no tool at all, which is what a caller wants when
it needs one answer and no side effects. `--root DIR` confines `read`,
`list`, `search`, `write` and `edit` to a directory, refusing any path that
leaves it, including through a symlink. Both are recorded in the session, so a
run's permissions can be read afterwards rather than inferred. `--add-root DIR`
(repeatable) lets the file tools reach another directory under the same rules,
while relative paths and `bash` stay in `--root`. See
[added roots](docs/contract.md#added-roots).

`--tools read,list,search` is a read-only session that can still find its
way around: `list` pages through a directory and `search` finds files by glob
and lines by regular expression, both in pure Python, never following a
symlink, so exploring a tree needs no `bash`. See
[the navigation contract](docs/contract.md#read-only-navigation).

Every `read`, `list` and `search` also leaves an evidence record, in a
`progress` event and in the session file: the path, the SHA-256 and size of
the whole file, and the lines and bytes actually returned, so a caller can
check an answer against exactly what the model was shown. The records hold no
file content. See [the evidence contract](docs/contract.md#read-evidence).

`--image-input` declares that the selected model accepts PNG/JPEG input. It lets
`read` return capped images under the same root and permissions; omitted, image
reads return a named tool error. See [the image contract](docs/contract.md#read-only-image-input).

`--root` gives `bash` that directory to start in. It is not a jail: a shell
can still walk upward. `--bash-sandbox` (with `--root`) runs each `bash`
command under the OS sandbox instead: sandbox-exec on macOS, bubblewrap on
Linux. Writes stay in the root and a private temp dir, credential folders are
unreadable, and the network is off unless `--bash-network` allows it. It is
off by default, and where the sandbox cannot start nare refuses to run rather
than run unconfined. See [the bash sandbox](docs/contract.md#bash-sandbox).

`bash` runs without the provider keys nare reads (`ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`), so a command cannot print them.
`--bash-credentials` passes them through for a task that needs one, and the
session's policy records it. See [the bash environment](docs/contract.md#the-bash-environment).

`--schema FILE` requires the final answer to satisfy the JSON Schema in that file.
nare reads one document from the reply, including a fenced answer or one after
prose containing placeholders like `{path}`. For a finished answer it can
[settle the final closing brackets](docs/contract.md#finding-the-document-in-an-answer)
after a complete value. It preserves the original text and reports recovery
in a progress event. A violation is reported back to the model once, and a
second violation ends the run with `stop_reason=schema_violation`
without promoting the invalid object. Any earlier schema-valid output remains
available. A validating answer is parsed onto the session, carried
in the `output` event's detail, and included in the final `result` line.

`--structured-output json_schema` (anthropic, bedrock and openai) also asks the backend to
enforce that schema at decode time on the correction turn, which is then sent
without tools, and on every turn of a run that offers no tools. Tool-using
turns stay unconstrained, because a constrained request cannot call a tool, and
nare still validates every answer. On the anthropic rail some keywords (bounds,
lengths, patterns) are checked only by nare after decoding, and a schema
Anthropic cannot take is refused at startup. See
[docs/contract.md](docs/contract.md#schema-constrained-answers).

On the OpenAI rail, `json_object` requests JSON syntax only and `tool_call`
forces one `nare_final_answer` function whose arguments are validated as the
answer, never dispatched. Unsupported modes refuse before inference. A domain
check or diagnostic that rejects an answer restores approved tools on the next
turn, within the same correction allowance.

Python callers can run the same loop in-process, with `nare.run` and
`nare.step`, typed answers through `schema=` and `check=`, and caller tools.
Its budget arguments default to the command line's except `max_cutoffs` and
`budget_wrapup`, the
command line reads its defaults from `NARE_*` variables, and the library adds no
default system prompt. With no `policy`, `nare.run` offers only `read`, `list`,
`search` and `ask`, whether or not it gets an `approve` callable. Pass a policy
such as `Policy()` to offer `write`, `edit` and `bash`; `approve` then gates each
call the policy allows.
See [calling nare from Python](docs/contract.md#calling-nare-from-python).

### Requiring an answer

A blank free-text reply ends the run with `no_answer`. Add
`--require-answer` to give the model a chance to supply the missing answer.

    nare run --tools none --require-answer "What is 19 + 23?"

The default allowance is one correction. A second empty reply ends with
`no_answer`. This also covers a tool-use stop that supplied no call.
See [answer requirements](docs/contract.md#answer-requirements) for the
shared budget and Python option.

### Keeping an unattended run on track

    nare run --yes --jsonl --require-answer --separate-corrections \
      --max-tool-repeats 3 --protect-tests --save-tool-output \
      "Fix the fee calculation without changing tests."

With `--separate-corrections` an empty reply and a malformed JSON answer
can each get a retry. `--max-tool-repeats 3` stops on the third matching
read, failed command or unchanged edit without progress.

Use `--report-test-changes` to see which tests changed and which calls
coincided with each change. `--test-pattern 'acceptance/*.golden'` adds
project-specific checks. `--protect-tests` also blocks direct test writes
and fails the run if tests change indirectly. It cannot undo shell commands.

`--save-tool-output` keeps large redacted command and external tool results
in the session. The model can use `read` or `search` on a saved result if
you allow those tools. Treat session files as private. See
[run controls](docs/contract.md#run-controls) for storage and detection limits.

### Checking shell commands

If another process changes a file after Nare reads or writes it, the built-in
`write` and `edit` tools ask for a fresh read. Use `--no-stale-check` to opt out.
When you require reads with `--require-read`, `--require-reads` or
`--require-cited-reads`, Nare checks the current file contents before
accepting an answer, including after its own edits.

For tasks with choices that affect behavior, add `--require-decision`.

    nare run --require-decision "Increase the worker count."

Nare asks for a missing value, checks ambiguous single-function removals
and guards existing tests against changes without permission. See
[decision checks](docs/contract.md#decision-checks) for the limits.

When the exact invocation matters, add `--require-commands` to `nare run`.

    nare run --require-commands "Run exactly 'make check'. Report the result."
    nare run --require-commands "Run python inspect.py N for each N from 1 through 6, one at a time. Read every result before writing the report."

Nare checks the model's proposed commands before asking for approval. It
tracks what actually ran, including timeouts and nonzero exits. A premature
answer gets one correction by default. The check grants no permissions.
See [command requirements](docs/contract.md#command-requirements) for the
supported wording and limits.

### Checking the final workspace

Use `--require-unchanged` to catch changes to a file the model should leave
alone. Add `--verify-command` to check the work before accepting the answer.

    nare run --root . --require-unchanged tests/test_parse.py \
      --verify-command '["python3", "-I", "/opt/checks/parse.py"]' \
      "Fix the parser and leave the tests unchanged."

Both options work independently, with or without a schema. A failed check
allows one repair by default. Keep the verifier and its dependencies outside
the model's write access. A file check detects a final change and leaves
recovery to the model or caller. See [work verification](docs/contract.md#work-verification).

To let a stronger model handle a second repair, name it explicitly and
allow at least two corrections. Both models must be available on the same
provider. Choose a destination you trust with the conversation, tool
results and verifier feedback.

    nare run --provider openai --model "$PRIMARY" --adaptive-effort \
      --max-corrections 2 --escalate-model "$STRONGER" \
      --verify-command '["python3", "-I", "/opt/checks/parse.py"]' \
      "Fix the parser and leave the tests unchanged."

The switch only happens after two failed checks, if a repair still fits
the run's limits. The JSON result shows each [routing decision](docs/contract.md#adaptive-effort-and-escalation).

## Editor integration

Editors that support the [Agent Client Protocol](https://agentclientprotocol.com/)
can launch Nare as a local provider. Install the `acp` extra alongside
`tui` from a release that includes editor support.

    V=$(gh release view --repo ViviDynamics/nare --json tagName --jq .tagName)
    uv tool install --python 3.12 "nare[tui,acp] @ https://github.com/ViviDynamics/nare/releases/download/$V/nare-$V-py3-none-any.whl"

To install from a local checkout, use this command in the repository root.

    uv tool install --python 3.12 "nare[tui,acp] @ file://$PWD"

Sign in once and find the executable.

    nare auth login --provider vanik-staging
    command -v nare

In the editor's provider settings choose **Run a local command**. Name it
**Nare**, use the absolute path printed above as the executable, and set
the arguments to `acp --provider vanik-staging`. For production, use
`vanik` in both commands. Keep credentials in Nare. Pick Nare and
**glm-5.3-flash** in a new thread. Start in supervised mode to review
commands and edits. Other permission modes may answer requests for you.

`nare acp` speaks ACP v1 on stdio. Each editor session uses the workspace
sent by the client and saves to `$NARE_HOME/sessions/acp-<id>.json`.
Nare supports streaming text, file links and embedded text, tool activity,
one-time approvals, cancellation, and reload in the same workspace. Pass
`--model-option NAME` for each additional model to offer on the same
provider. The editor can supply stdio and HTTP MCP servers. Image and audio
attachments, extra workspace folders and custom ACP system prompts are
unsupported. Installing only the base package keeps the SDK optional.

## Terminal UI

`nare tui` is the same loop for a person, and so are `nare` and
`nare "<task>"`, which open it in the current directory. Type a task, watch it stream, and
approve each tool call: **y** allows, **n** or **Esc** denies, **a** allows
that tool for as long as this `nare tui` runs (it is not saved to the
session). `edit` and `write` show a diff first. `read`, `list`, `search` and `ask` never prompt.

    nare tui "add a docstring to foo() in bar.py" --root .

The header shows the workspace, provider and model. **F1** opens full
paths, usage and shortcuts. With an empty prompt, **F2** drafts a review
request and **F3** drafts a project overview. Edit either before sending.
**↑** and **↓** recall single-line prompts
from this session and restore the draft when you return to the bottom.
**Ctrl-G** opens a multiline editor. Pasting multiple lines opens it too.
Use **Ctrl-S** to send or **Esc** to keep the original draft. **Ctrl-End**
returns to the live response while you are reading earlier messages.

**Esc** or **Ctrl-C** stops the current turn without losing the session; type
a follow-up to keep going. When nare asks a question, the answer is the next
thing you type. **Ctrl-Q** quits and leaves the last answer and a
`nare tui --resume` command on the terminal. An interrupt or a quit kills a
`bash` command that is still running. If a `bash` command leaves a process
running in the background, nare lists it when it finishes the turn and again
when you quit: **k** kills it, **l** leaves it running. A daemon that detaches
into a session of its own, as `pg_ctl` does, is not caught. **PageUp** and
**PageDown** scroll the transcript while you type; it stops following new
output until you scroll back to the bottom or send a prompt.

**Copy**: drag over text in the transcript with the mouse, then press Ctrl-C.
The selection copies during a turn too. A copy clears the selection, so the
next Ctrl-C interrupts. nare copies with the terminal's OSC 52 clipboard escape,
so the copy reaches your clipboard only if the terminal accepts that escape
(tmux may need `set-clipboard on`). The notice counts the characters nare
sent. It cannot tell whether the terminal kept them. To select with the
terminal instead, hold Shift while you drag (in most terminals). A folded
thinking box does not take a selection.
**Paste**: use the terminal's paste key (often Ctrl-Shift-V, Cmd-V on macOS, or
right-click). Ctrl-V inside nare does not read the system clipboard, and it
says so.

`nare tui --resume` with no path lists the saved sessions that started in the
current directory, newest first, with the first prompt, when each last changed,
its status and its turns. Type to filter by prompt, status or session ID.
Arrow keys move through the matches. It lists sessions from `~/.nare/sessions`, from this
directory's folder in the store, and from the folder used before them (see below). Enter resumes one and saves back to its file;
Esc starts nothing. `nare run --resume` needs the path and lists the candidates
when it is missing.

Every TUI run is saved. Without `--session`, the file goes to
`$NARE_HOME/sessions/<id>.json`, outside the project. A `--session` path inside
`--root` or the current directory gets a warning, since `git add -A` would
commit it, unless the path is inside `NARE_HOME`.

### What lives in ~/.nare

`NARE_HOME` is the folder nare keeps its local files in. It defaults to
`~/.nare`, and it must be an absolute path. nare creates it with mode 0700 when
a TUI run first needs it, and session files are 0600. An existing folder keeps
its permissions. A relative value, or a sessions folder that cannot be written,
makes a TUI run that saves to the default location exit 2, with a message that
names `NARE_HOME` and `--session`. An explicit `--session PATH` does not read
`NARE_HOME` at all, so it still runs.

`NARE_HOME` is exempt from the inside-the-project warning. If you point it at a
folder you work in, sessions there are not warned about, so keep it outside
your projects.

- `sessions/` holds the TUI's saved sessions, and `sessions/<project>/` those
  of `nare`, `nare "<task>"`, `nare -p` and `nare exec`, where `<project>` is the
  working directory's real path with each `/` (and anything else outside
  letters, digits, `.`, `-` and `_`) made a `-`. Folders are 0700 and files 0600,
  redacted as every session file is. Nothing removes them: delete the ones you
  no longer need.
- `credentials.json` holds the keys `nare auth login` stored, mode 0600. An
  environment variable always wins over it. Model and provider settings stay in
  environment variables or a project `.env`.
- `nare run` saves a session only with `--session`, so a headless run writes
  nothing to `~/.nare`.
- Sessions saved before this change, under `$XDG_STATE_HOME/nare/sessions`
  (`~/.local/state/nare/sessions` when `XDG_STATE_HOME` is unset), are not
  moved. `nare tui --resume` lists them beside the new ones, and a resume by
  path works on either. A resumed session saves back to the file it came from.

`nare tui` takes the same provider, model, budget, tool, root, MCP, session
and resume flags as `nare run`, and not `--yes`, `--jsonl`, `--contract`,
`--schema`, `--prompt-file` or `--stream`. An MCP server that writes to stderr
can leave text on the screen until it is redrawn.

To watch a run something else started, point it at the run's session file:

    nare tui --attach path/to/session.json

The view is read-only and updates once per turn. It shows how long ago the
file was written, since `working` in a file can also mean the process died.
A run that was interrupted shows as `interrupted`, with how long ago.

## Session budgets, cost and context

    nare run --yes --jsonl --contract 4 --provider openai --model YOUR_MODEL \
      --max-tokens 8192 --budget-tokens 50000 --tools read --root "$PWD" \
      --schema findings.schema.json --session persona.session.json \
      "Review this checkout" > persona.events.jsonl

`--max-tokens` caps output for each response. `--budget-tokens` counts the whole
session: `input + output + cache_read + cache_write`, including turns before a
resume. Categories are disjoint: Anthropic input excludes cache reads and writes;
OpenAI cached prompt tokens are subtracted from input and counted in cache_read.
Repeated context sent on later turns consumes tokens again. Counts come from
provider usage, not a local estimate; absent usage cannot be reconstructed.

Budgets are checked after a complete step, including its tool results. The
crossing turn can overshoot the limit; there is no strict no-overspending
guarantee. `done` and `blocked` win on that turn, with actual usage still visible.
Otherwise exhaustion exits 1 with `status=error`, `stop_reason=budget`, and the
actual counters and effective limits in `result.usage` and `result.budget`.
No subsequent model call is made. A provider failure has a different stop reason
(or null), not `budget`.

Before that, a run near its budget gets one final answer turn: once the run
crosses 85% of the budget (`--budget-wrapup`), or the next turn is not expected
to fit in what is left, tools are disabled and the model is told to answer now. An
accepted answer ends `done` with `stop_reason=budget_wrapup`, so a caller can
tell it stopped early. `--budget-wrapup off` stops at the budget with no final
turn. `--budget-cache-read-weight 0.1` counts each cache read token as a tenth
of a token against `--budget-tokens`, since a long run's budget is mostly
re-read cached prefix; usage is still reported unweighted. See
[Final answer turn before the budget](docs/contract.md#final-answer-turn-before-the-budget).

The session saves cumulative usage and effective limits. On resume, explicit
flags override environment settings, which override saved limits. Omitted
limits retain the saved ceiling; they do not reset spending. An exhausted
session refuses another model call. Raise the total ceiling to continue:

    nare run --yes --jsonl --resume persona.session.json \
      --budget-tokens 100000 --schema findings.schema.json > persona.resume.jsonl

For partial findings, read `result.output` or the saved session's `output`: with
`--schema`, nare retains the latest schema-valid JSON document even from a tool
turn. It can be partial and is not a claim of completion. Invalid or incomplete
JSON is never promoted. Keep the JSONL files for completed events and the session
for the redacted transcript and matched tool results. Resumes preserve existing
valid output; pass the schema again for continued validation. See the
[termination and recovery contract](docs/contract.md#budgets-and-partial-results)
and [offline CLI evidence](docs/evidence/41/README.md).

| Setting | Environment | Meaning |
| --- | --- | --- |
| `--budget-tokens N` | `NARE_BUDGET_TOKENS` | Positive integer cumulative token limit |
| `--budget-usd X` | `NARE_BUDGET_USD` | Finite positive cumulative dollar limit |
| `--budget-wrapup SHARE` | `NARE_BUDGET_WRAPUP` | Share of a budget at which the next turn is the final answer turn, tools disabled: `0 < SHARE <= 1`, default `0.85`, or `off` |
| `--budget-cache-read-weight W` | `NARE_BUDGET_CACHE_READ_WEIGHT` | Weight a cache read token counts at against `--budget-tokens`, `0` to `1`, default `1`; saved with the budget |
| `--context-window N` | `NARE_CONTEXT_WINDOW` | Positive integer context window; otherwise backend, otherwise 32000 |
| `--compaction MODE` | `NARE_COMPACTION` | `nare run` only: `elide` (default) or `summary`, what happens first at the compaction point (below). `nare tui` has no such flag and ignores the variable: it always elides |
| `--compaction-trigger SHARE` | `NARE_COMPACTION_TRIGGER` | `nare run` only: the share of the window where compaction starts, default `0.8`. Must satisfy `0 < target < trigger <= 1` |
| `--compaction-target SHARE` | `NARE_COMPACTION_TARGET` | `nare run` only: the share that elision stops at, default `0.6`. Must be below the trigger |
| Input/output prices | `NARE_PRICE_IN`, `NARE_PRICE_OUT` | Both needed, dollars per million tokens |
| Cache prices | `NARE_PRICE_CACHE_READ`, `NARE_PRICE_CACHE_WRITE` | Optional dollars per million tokens |

Invalid settings exit 2 before transport construction, with no result on stdout.
Prices must be finite and non-negative. Nonstreaming replies prefer the backend's
reported dollar cost (`x-litellm-response-cost`, then
`x-litellm-response-cost-original`). Streamed replies ignore these headers because
they arrive before final usage; a streamed openai-rail reply from a LiteLLM proxy
takes `usage.cost` from the final usage chunk instead. Without reported cost, explicit prices take
precedence over prices discovered from `/v1/model/info`, then cost is unknown
(`usage.cost=null`). Calculated costs are labelled as estimates and carry
`usage.estimated=true`. Cache prices default to the
input price, which can overstate cache cost. An unknown turn makes cumulative
cost unknown. A USD budget stops after the first unknown-cost nonterminal turn
and names `NARE_PRICE_IN` and `NARE_PRICE_OUT`; done/blocked still win. Legacy
nonempty sessions without dollar accounting load with unknown cost.

With five or fewer turns left, nare tells the model and the person to wrap up.
A run with no tools (`--tools none` and no MCP tools) tells only the person,
as a `progress` event: every turn of it is an answer, with nothing to wrap up.
At `--max-turns` (50 by default), one extra, accounted turn with tools disabled
requests a summary. The run still exits with `error` and `stop_reason=max_turns`,
and explains that `continue` starts another run with the same turn allowance.
Token and USD ceilings still apply before a summary request.

`--max-tool-calls N` caps the tool calls one `nare run` runs, built-in and MCP.
Past the cap a call is refused with an error telling the model to answer; a
model that calls again ends the run with `stop_reason=tool_calls`.
`result.budget.used_tool_calls` reports the calls the invocation ran.

`--max-cutoffs N` (default 2) corrects a reply the model cut off, at the output cap
or by repeating one span. The correction says to reason briefly and answer completely,
and the reply's tool calls do not run. Past N the run ends `error` with
`stop_reason=max_tokens` or `repetition`. `result.cutoffs` counts the cut-off replies
over the session's life, and `result.budget.used_cutoffs` the ones this invocation saw.

In a Chat Completions stream, Nare also checks for repetition once a
`read` call's arguments exceed 4,096 characters. This check skips `write`
and `edit` because files can contain repetitive text.

Each `bash` call defaults to 120 seconds. `--bash-max-timeout SECONDS`
or `NARE_BASH_MAX_TIMEOUT` sets the per-call cap, which defaults to 600.
If the model requests more time, the tool reports the shorter limit it used.

`--timeout SECONDS` bounds one `nare run` by wall clock. At the deadline, or on
SIGTERM or SIGINT, nare stops the call in flight, kills the bash commands the
run started, saves the session and writes the result line with
`stop_reason=timeout` or `stop_reason=interrupted`, then exits 1. The session
resumes from its last completed turn.

Before each model call, old tool output is elided if estimated context reaches
80% of the window, stopping at 60% where possible. `--compaction-trigger` and
`--compaction-target` (or their environment variables) move those two shares,
so a model that degrades before its window is full can be compacted earlier.
The defaults are the ones above. If that is not enough, long
contents of old `write` calls and long `edit` texts are elided next. The task,
assistant text, the last two turns, error results, ask results and the inputs
of failed calls are protected. Every tool call keeps its result. Signed and
redacted thinking from the first elided message on is removed from the
session, because newer Claude models reject thinking whose earlier context
changed; the compaction event counts the blocks removed. If estimated context
still reaches the window, nare stops with `stop_reason=context` without
calling the model. This character-based estimate can undercount; a provider
can still reject context as `max_tokens`.

Some tools hand out a page only once. When Nare shortens an MCP or caller
tool result, it can keep the beginning, the end and uncommon lines from a
repetitive log. Short receipts usually stay intact. These
[excerpts](docs/contract.md#compaction-modes) can miss details or give way
under pressure. Save important values as you go.

With a configured base URL, window discovery uses `/v1/model/info` with a
5 second timeout; failures use 32000. The lookup runs once per process for each
gateway and model, failures included. Direct endpoints make no discovery request.

`--compaction summary` (or `NARE_COMPACTION=summary`) has the model summarize
first. At the same trigger (80% by default), one extra request, accounted like a turn but not
counted as one, asks the model for a summary of its turns before the last two,
but only when those turns hold more than the summary's length bound plus a
quarter of the gap between the trigger and the target (6,400 tokens at a
48,000-token window by default), with the run's tools offered and `tool_choice` none. The summary replaces those
turns in the first message, labelled as the model's own, after the task and
what a caller or a person said in them (feedback on a resume, answers to
`ask`), which is kept word for word. nare's own notices in those turns, such as
the turns-left countdown and corrections, are left to the summary. When the
summary request fails or its reply is discarded, nare elides as above and does
not ask again in that run. When no summary is worth asking for, nare elides and
may ask at a later step. The session file keeps the replaced turns in
`summaries`. The mode is not saved: a resume without the flag elides. See
[the contract](docs/contract.md#compaction-modes).

nare validates the subset of JSON Schema that generators emit (types,
properties and maps, enums and `const`, bounds, composition and local `$ref`),
listed in [the contract](docs/contract.md#answer-schemas). A schema using
anything else is refused at startup rather than validated in part, because an
answer that was only partly checked is worse than one that was not checked at
all.

`nare contract` prints the machine contract this build speaks: the version,
the exit codes, the statuses, the stop reasons and the kind of ending each one
is, the event types, every `nare run` flag, and the redaction rule set. A
caller checks that a flag exists there instead of comparing release numbers,
and pins what it understands with `nare run --contract N`, and nare refuses
to start when the numbers differ rather than emitting a stream the caller
would mis-read.

`nare redact` filters logs and saved sessions with the same rules as live
events. Version 3 covers private keys, credentials in URLs, bearer tokens
and several common API key formats. It also masks exact values of at least
12 characters from credential-like environment variables present at startup.
Invalid UTF-8 input exits nonzero with nothing on stdout. See the
[redaction rules](docs/contract.md#the-redaction-rule-set) for coverage.

See [docs/contract.md](docs/contract.md) for what a caller may rely on and what
changes the version, [docs/architecture.md](docs/architecture.md) for the
shape, and [docs/adr/](docs/adr/) for the decisions behind it.

## Working on nare

`bin/build` runs everything CI runs: formatting, lint, strict types, tests.

Agent workflow skills for this repo live in [`.agents/skills/`](.agents/skills/)
(`.claude/skills` and `.opencode/skill` point at the same copies): `conventions`,
`ci-safety`, `watch-ci`, `merge-pr`, `ship-issue`, `rebase-main`, `copilot-review`,
and `watch-ci-main`. They were adapted from the org's internal skill set at tag
`2027.01.2` and are maintained here, tuned to nare. Their settings are in the
committed `repo.env.example`, so a fresh clone needs no setup; an optional, gitignored
`repo.env` holds only your own `VIVI_ASSIGNEE` and `VIVI_GH_TOKEN_FILE`. To check the
wiring:

    .agents/skills/ci-safety/scripts/check-wiring

The scripts need `gh`, `jq`, and `git`.

## Licensing

nare is source-available under the
[Elastic License 2.0](LICENSE). You may run, modify, and self-host it,
including commercially. You may not offer it to third parties as a hosted or
managed service.

## Contributing

Issues yes, pull requests no. See [CONTRIBUTING.md](CONTRIBUTING.md) for the
policy and the reasoning behind it, and [SECURITY.md](SECURITY.md) for how to
report a vulnerability.

MCP tool sources are configured explicitly with `--mcp-config servers.json`.
Both stdio child servers and remote Streamable HTTP servers use the normal tool
allowlist and approval seam. For configuration, names (`server__tool`), errors,
credential isolation and resume semantics, see [the MCP contract](docs/contract.md#mcp-tool-sources).
`--mcp-config` also reads Claude Code's `{"mcpServers": {...}}` format, with its
`type` and `${VAR}` / `${VAR:-default}` expansion.

For a person, servers can be configured once, as with `claude mcp add`:

    nare mcp add github -- npx -y @modelcontextprotocol/server-github
    nare mcp add --env LOG_LEVEL=debug local -- python -m my_server
    nare mcp add --scope project docs --url https://mcp.example.com/mcp
    nare mcp list            # --json for data
    nare mcp get github      # env and header values are hidden
    nare mcp remove github

The user scope (the default) writes `~/.nare/mcp.json`, mode 0600; `--scope
project` writes `.mcp.json` in this directory, in the `mcpServers` format, so a
project that already carries a Claude Code `.mcp.json` works unchanged. `-s`,
`-e`, `-H` and `-t` are Claude Code's short forms, `--transport http` with a
URL in place of the command works as there, and `sse` is refused. `nare`,
`nare "<task>"`, `nare -p` and `nare exec` load the user's servers and the
project's, the project's winning on a shared name and `--mcp-config` winning
over both. A project's servers start only once you trust its `.mcp.json` as it
is: `nare` at a terminal asks once, and `nare mcp trust` (`--revoke` to undo)
trusts it for runs with no terminal. A changed `.mcp.json` is asked about
again. `--strict-mcp-config` loads only `--mcp-config`. `nare run` loads only
what `--mcp-config` names, as before. `nare mcp login <name>` finds a configured
server without `--mcp-config`.

With many MCP tools, `--mcp-defer` keeps their definitions out of the request: the model
finds a tool with `mcp_search`, loads it with `mcp_load` and calls it with `mcp_call`.
It is off by default, and [the contract](docs/contract.md#mcp-tool-deferral) says how it
behaves on resume.

A caller can also register its own tools. The Python API takes `nare.Tool` values as
`tools=` to `nare.run` or `nare.step`, and `nare run --command-tools tools.json` runs a
command for each call. Both follow the tool allowlist and the approval seam. See
[caller tools](docs/contract.md#caller-tools).

For a task like "Look up each price and write the sum to prices.txt",
Nare adds the numbers returned by each MCP or caller tool. The model sees
the original results, the [running total](docs/contract.md#sums-of-tool-results)
and the number of successful calls. Repeated lookups count again.

A caller check works the same way: `check=` in Python, or `nare run --schema
answer.json --check-command '["python3", "/path/to/check.py"]'` for a caller that cannot
import nare. The command reads the answer and the run's reads as JSON and prints a list
of errors, which are corrected in the session like schema errors. Keep the check outside
any path the model can write. See
[a check from the command line](docs/contract.md#a-check-from-the-command-line).

Use `--stream` for live text and reasoning events while a model turn runs.
It works on both providers and permits Anthropic outputs above the SDK's
nonstreaming ceiling. Streaming can keep an idle proxy alive when the provider
sends traffic; it cannot prevent a timeout before the first byte. See
[streaming semantics](docs/contract.md#streaming-model-turns).
