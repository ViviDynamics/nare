"""Local ACP v1 adapter. The editor owns the UI, nare owns the turn.

Only this optional module imports the ACP SDK. A single process can host
multiple workspaces, so paths, grants and cancellation are session-local.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import uuid
from contextlib import aclosing
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Never

import acp
from acp import schema as wire
from acp.exceptions import RequestError
from acp.interfaces import Client

from nare import __version__, cli, instructions
from nare.accounting import Prices
from nare.contract import NEVER_STARTED
from nare.credentials import KEY_ENV, missing_key_line
from nare.events import Event, redact, redact_value
from nare.loop import run
from nare.mcp import parse_servers
from nare.session import (
    Session,
    Usage,
    loads,
    new_session,
    private_folder,
    reopen,
    save,
    sessions_dir,
    started_now,
)
from nare.tools import CallApproval, Policy
from nare.transport import ToolCall, Transport
from nare.tui.approve import EXEMPT

type ServerSpec = (
    wire.HttpMcpServer | wire.SseMcpServer | wire.AcpMcpServer | wire.McpServerStdio
)
type InitialOption = wire.InitialSessionConfigOption1 | wire.InitialSessionConfigOption2
type PromptBlock = (
    wire.TextContentBlock
    | wire.ImageContentBlock
    | wire.AudioContentBlock
    | wire.ResourceContentBlock
    | wire.EmbeddedResourceContentBlock
)


def _invalid(message: str) -> RequestError:
    return RequestError(-32602, redact(message))


def _servers(servers: list[ServerSpec]) -> dict[str, Any]:
    """Translate editor-provided servers literally, without shell expansion."""
    specs: dict[str, Any] = {}
    for server in servers:
        if server.name in specs:
            raise _invalid("Two MCP servers have the same name")
        if isinstance(server, wire.McpServerStdio):
            specs[server.name] = dict(
                command=server.command,
                args=server.args,
                env={v.name: v.value for v in server.env},
            )
        elif isinstance(server, wire.HttpMcpServer):
            specs[server.name] = dict(
                url=server.url, headers={v.name: v.value for v in server.headers}
            )
        else:
            raise _invalid("Nare supports stdio and HTTP MCP servers")
    return specs


def _prompt(blocks: list[PromptBlock]) -> str:
    pieces: list[str] = []
    for block in blocks:
        if isinstance(block, wire.TextContentBlock):
            pieces.append(block.text)
        elif isinstance(block, wire.ResourceContentBlock):
            # A link is context, never an instruction to fetch its contents.
            pieces.append(f"{block.name} ({block.uri})")
        elif isinstance(block, wire.EmbeddedResourceContentBlock) and isinstance(
            block.resource, wire.TextResourceContents
        ):
            pieces.append(f"{block.resource.uri}\n{block.resource.text}")
        else:
            raise _invalid("Nare ACP accepts text and resource links only")
    text = "\n".join(pieces)
    if not text.strip():
        raise _invalid("Send a non-empty prompt")
    return text


@dataclass
class Conversation:
    id: str
    path: Path
    args: argparse.Namespace
    prices: Prices | None
    policy: Policy
    session: Session | None = None
    transport: Transport | None = None
    task: asyncio.Task[Any] | None = None


class TurnResponse(wire.PromptResponse):
    """Report per-prompt usage alongside the SDK 1.2 stop reason."""

    usage: wire.Usage | None = None


class Turn:
    """Translate each model delta once. Output repeats the completed answer."""

    def __init__(self, client: Client, conv: Conversation) -> None:
        self.client = client
        self.conv = conv
        self.pending: dict[str, str] = {}
        self.usage = Usage()

    async def message(self, text: str) -> None:
        if text:
            await self.client.session_update(
                session_id=self.conv.id,
                update=wire.AgentMessageChunk(content=wire.TextContentBlock(text=text)),
            )

    async def start(self, call: ToolCall) -> wire.ToolCallStart:
        # IDs from some providers are only unique within one model response.
        uid = uuid.uuid4().hex
        self.pending[redact(call.id)] = uid
        name = call.name
        arg = redact_value(call.args)
        detail = arg.get("path") or arg.get("command") or arg.get("pattern") or ""
        kind = {
            "read": "read",
            "list": "search",
            "search": "search",
            "write": "edit",
            "edit": "edit",
            "bash": "execute",
        }.get(name, "other")
        title = " ".join(f"{name} {detail}".split())[:160]
        start = wire.ToolCallStart.model_validate(
            dict(
                toolCallId=uid,
                title=redact(title),
                kind=kind,
                rawInput=arg,
                status="in_progress",
            )
        )
        await self.client.session_update(session_id=self.conv.id, update=start)
        return start

    async def approve(self, call: ToolCall) -> bool:
        start = await self.start(call)
        if call.name in EXEMPT:
            return True
        response = await self.client.request_permission(
            session_id=self.conv.id,
            tool_call=wire.ToolCallUpdate(
                tool_call_id=start.tool_call_id,
                title=start.title,
                kind=start.kind,
                raw_input=start.raw_input,
                status="pending",
            ),
            options=[
                wire.PermissionOption(
                    option_id="allow", kind="allow_once", name="Allow once"
                ),
                wire.PermissionOption(
                    option_id="deny", kind="reject_once", name="Deny"
                ),
            ],
        )
        return (
            isinstance(response.outcome, wire.AllowedOutcome)
            and response.outcome.option_id == "allow"
        )

    async def finish(self, cid: str, failed: bool) -> None:
        uid = self.pending.pop(cid, None)
        if uid is not None:
            await self.client.session_update(
                session_id=self.conv.id,
                update=wire.ToolCallProgress(
                    tool_call_id=uid, status="failed" if failed else "completed"
                ),
            )

    async def show(self, event: Event) -> None:
        if event.type == "progress" and not event.detail:
            await self.message(event.text)
        elif event.type == "tool_use" and event.tool_use_id is not None:
            # Rejected and policy-handled calls can bypass the approver.
            if event.tool_use_id not in self.pending:
                await self.start(ToolCall(event.tool_use_id, event.text, event.detail))
        elif event.type == "progress" and "tool_result" in event.detail:
            result = event.detail["tool_result"]
            await self.finish(result["tool_use_id"], result["is_error"])
        elif event.type == "cost":
            d = event.detail
            self.usage += Usage(
                input=d["input"],
                output=d["output"],
                cache_read=d["cache_read"],
                cache_write=d["cache_write"],
                incomplete=d.get("incomplete", False),
            )

    def counters(self) -> wire.Usage | None:
        u = self.usage
        if u.incomplete or not u.total_tokens:
            return None
        return wire.Usage(
            total_tokens=u.total_tokens,
            input_tokens=u.total_tokens - u.output,
            output_tokens=u.output,
            cached_read_tokens=u.cache_read,
            cached_write_tokens=u.cache_write,
        )

    async def drive(self, text: str) -> wire.PromptResponse:
        conv = self.conv
        a = conv.args
        if conv.transport is None:
            if problem := missing_key_line(a.provider):
                raise RequestError(-32000, problem)
            conv.transport = cli.transport_from_args(a)
        if conv.session is None:
            conv.session = new_session(text, conv.id)
            conv.session.cwd = conv.session.root = a.root
            conv.session.started_at = started_now()
            cli.adopt_system(a, conv.session)
            cli.add_instructions_event(a, conv.session)
        else:
            reopen(conv.session, text)
        s = conv.session
        stream = run(
            s,
            transport=conv.transport,
            policy=conv.policy,
            approve=CallApproval(self.approve),
            max_turns=a.max_turns,
            budget_tokens=a.budget_tokens,
            context_window=a.context_window,
            budget_usd=a.budget_usd,
            budget_wrapup=a.budget_wrapup,
            cache_read_weight=a.budget_cache_read_weight,
            prices=conv.prices,
            mcp_servers=a.mcp_servers,
            mcp_allow_all=a.mcp_allow_all,
            mcp_defer=a.mcp_defer,
            tools=a.command_tools,
            retry=a.retry,
            capacity=cli.capacity_for_run(a, conv.transport),
        )
        try:
            async with aclosing(stream):
                async for event in stream:
                    await self.show(event)
        except asyncio.CancelledError:
            s.interrupted_at = started_now()
            for cid in list(self.pending):
                await self.finish(cid, True)
            return TurnResponse(stop_reason="cancelled")
        finally:
            save(s, conv.path)
        if s.status == "blocked":
            await self.message("\n".join(redact(q) for q in s.questions))
        if s.status == "error":
            if s.stop_reason in (
                "budget",
                "max_turns",
                "max_tokens",
                "repetition",
                "refusal",
            ):
                await self.message("\n" + redact(s.error or s.stop_reason))
                if s.stop_reason == "refusal":
                    return TurnResponse(stop_reason="refusal", usage=self.counters())
                return TurnResponse(
                    stop_reason="max_turn_requests"
                    if s.stop_reason == "max_turns"
                    else "max_tokens",
                    usage=self.counters(),
                )
            raise RequestError(-32603, redact(s.error or "Nare stopped"))
        return TurnResponse(stop_reason="end_turn", usage=self.counters())


class NareAgent(acp.Agent):
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.models = list(dict.fromkeys([args.model, *args.model_option]))
        self.sessions: dict[str, Conversation] = {}

    def on_connect(self, conn: Client) -> None:
        self.client = conn

    # The SDK Agent protocol includes optional and experimental methods.
    # Reject requests outside the advertised capabilities with JSON-RPC
    # Method not found, and ignore unknown notifications as the SDK does.
    async def _unsupported(self, *args: object, **kwargs: object) -> Never:
        raise RequestError(-32601, "Method not supported by this agent")

    archive_session = _unsupported
    authenticate = _unsupported
    auth_status = _unsupported
    delete_session = _unsupported
    disable_provider = _unsupported
    ext_method = _unsupported
    fork_session = _unsupported
    list_providers = _unsupported
    list_sessions = _unsupported
    logout = _unsupported
    quota_status = _unsupported
    session_options = _unsupported
    session_status = _unsupported
    set_provider = _unsupported
    set_session_mode = _unsupported
    set_session_title = _unsupported
    unarchive_session = _unsupported

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        pass

    async def notify_mcp(self, *args: object, **kwargs: object) -> None:
        pass

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: wire.ClientCapabilities | None = None,
        client_info: wire.Implementation | None = None,
        **kwargs: Any,
    ) -> wire.InitializeResponse:
        result = wire.InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_info=wire.Implementation(
                name="nare", title="Nare", version=__version__
            ),
            agent_capabilities=wire.AgentCapabilities(
                load_session=True,
                prompt_capabilities=wire.PromptCapabilities(embedded_context=True),
                mcp_capabilities=wire.McpCapabilities(http=True),
                session_capabilities=wire.SessionCapabilities(
                    close=wire.SessionCloseCapabilities(),
                    resume=wire.SessionResumeCapabilities(),
                ),
            ),
        )
        if self.args.provider in KEY_ENV:
            result.auth_methods = [
                wire.TerminalAuthMethod(
                    id="login",
                    name=f"Sign in to {self.args.provider}",
                    args=["--login"],
                )
            ]
        return result

    def _models(
        self, conv: Conversation
    ) -> list[wire.SessionConfigOptionSelect | wire.SessionConfigOptionBoolean]:
        return [
            wire.SessionConfigOptionSelect(
                id="model",
                category="model",
                name="Model",
                current_value=conv.args.model,
                options=[
                    wire.SessionConfigSelectOption(name=m, value=m) for m in self.models
                ],
            )
        ]

    def _get(self, sid: str) -> Conversation:
        if sid not in self.sessions:
            raise RequestError(-32002, "Session not found")
        return self.sessions[sid]

    def _open(
        self,
        cwd: str,
        servers: list[ServerSpec] | None,
        additional: list[str] | None,
        system: wire.SystemPrompt | None,
        options: list[InitialOption] | None,
        sid: str | None = None,
    ) -> Conversation:
        if not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise _invalid("An absolute workspace directory is required")
        if additional or system is not None:
            raise _invalid("Additional directories and system prompts are unsupported")
        args = copy(self.args)
        for option in options or []:
            if option.config_id != "model" or option.value not in self.models:
                raise _invalid("Unknown model option")
            args.model = option.value
        root = Path(cwd).resolve()
        if args.root and Path(args.root).resolve() != root:
            raise _invalid("Workspace differs from --root")
        args.root = str(root)
        directory = sessions_dir()
        if directory is None:
            raise _invalid("Set NARE_HOME to save editor sessions")
        if sid is not None and not re.fullmatch(r"[a-f0-9]{32}", sid):
            raise _invalid("Invalid session id")
        key = sid or uuid.uuid4().hex
        path = directory / f"acp-{key}.json"
        s = None
        try:
            private_folder(directory)
            if sid is not None:
                if path.is_symlink() or not path.is_file():
                    raise RequestError(-32002, "Session not found")
                s = loads(path.read_text(encoding="utf-8"))
                if s.id != sid or s.cwd != args.root or s.root != args.root:
                    raise _invalid("Session belongs to another workspace")
                if sid in self.sessions and self.sessions[sid].task:
                    raise _invalid("A turn is still running")
            prices = cli.validate_run_args(args)
            args.mcp_servers.update(parse_servers(_servers(servers or [])))
            policy = cli.policy_from_args(args)
            loaded = instructions.load(args.root)
            if loaded:
                args.instructions_text = loaded.text
                args.instructions_event = loaded.event()
            if s is not None:
                cli.adopt_system(args, s)
        except (ValueError, OSError) as exc:
            raise _invalid(str(exc)) from exc
        conv = Conversation(key, path, args, prices, policy, s)
        self.sessions[key] = conv
        return conv

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[ServerSpec] | None = None,
        system_prompt: wire.SystemPrompt | None = None,
        config_options: list[InitialOption] | None = None,
        **kwargs: Any,
    ) -> wire.NewSessionResponse:
        conv = self._open(
            cwd, mcp_servers, additional_directories, system_prompt, config_options
        )
        return wire.NewSessionResponse(
            session_id=conv.id, config_options=self._models(conv)
        )

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[ServerSpec] | None = None,
        system_prompt: wire.SystemPrompt | None = None,
        config_options: list[InitialOption] | None = None,
        **kwargs: Any,
    ) -> wire.ResumeSessionResponse:
        conv = self._open(
            cwd,
            mcp_servers,
            additional_directories,
            system_prompt,
            config_options,
            session_id,
        )
        return wire.ResumeSessionResponse(config_options=self._models(conv))

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[ServerSpec] | None = None,
        additional_directories: list[str] | None = None,
        system_prompt: wire.SystemPrompt | None = None,
        config_options: list[InitialOption] | None = None,
        **kwargs: Any,
    ) -> wire.LoadSessionResponse:
        conv = self._open(
            cwd,
            mcp_servers,
            additional_directories,
            system_prompt,
            config_options,
            session_id,
        )
        assert conv.session is not None
        for msg in conv.session.messages:
            for block in msg.content:
                if block.get("type") == "text":
                    content = wire.TextContentBlock(text=redact(block["text"]))
                    await self.client.session_update(
                        session_id=conv.id,
                        update=wire.UserMessageChunk(content=content)
                        if msg.role == "user"
                        else wire.AgentMessageChunk(content=content),
                    )
        return wire.LoadSessionResponse(config_options=self._models(conv))

    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **kwargs: Any
    ) -> wire.SetSessionConfigOptionResponse:
        conv = self._get(session_id)
        if conv.task:
            raise _invalid("Wait for the current turn to end before switching models")
        if config_id != "model" or value not in self.models:
            raise _invalid("Unknown model option")
        if conv.args.model != value:
            conv.args.model = value
            conv.transport = None
        return wire.SetSessionConfigOptionResponse(config_options=self._models(conv))

    async def prompt(
        self, session_id: str, prompt: list[PromptBlock], **kwargs: Any
    ) -> wire.PromptResponse:
        conv = self._get(session_id)
        if conv.task is not None:
            raise _invalid("A turn is already running")
        conv.task = asyncio.current_task()
        try:
            return await Turn(self.client, conv).drive(_prompt(prompt))
        except (OSError, ValueError) as exc:
            raise _invalid(str(exc)) from exc
        finally:
            conv.task = None

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        conv = self.sessions.get(session_id)
        if conv and conv.task and not conv.task.cancelling():
            conv.task.cancel()

    async def close_session(
        self, session_id: str, **kwargs: Any
    ) -> wire.CloseSessionResponse:
        conv = self._get(session_id)
        if task := conv.task:
            await self.cancel(session_id)
            await asyncio.gather(task, return_exceptions=True)
        del self.sessions[session_id]
        return wire.CloseSessionResponse()


def serve(args: argparse.Namespace) -> int:
    if args.session or args.resume is not None or args.image_input:
        print(
            "nare acp manages its own text sessions. "
            "Omit --session, --resume and --image-input.",
            file=sys.stderr,
        )
        return NEVER_STARTED
    if args.approved_tools or args.bash_allow:
        print(
            "nare acp takes approvals from the editor. Omit tool pre-approvals.",
            file=sys.stderr,
        )
        return NEVER_STARTED
    asyncio.run(acp.run_agent(NareAgent(args)))
    return 0
