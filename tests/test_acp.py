"""A real stdio client. No API key, network or editor is required."""

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from acp import schema as wire
from acp.exceptions import RequestError

from nare.acp_agent import NareAgent
from nare.cli import parse_args
from test_vanik_transport import answer_stream


async def test_editor_conversation(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    home = tmp_path / "home"
    script = tmp_path / "fake.json"
    script.write_text(
        json.dumps(
            {
                "replies": [
                    {
                        "tool_calls": [
                            {
                                "id": "first",
                                "name": "write",
                                "args": {"path": "one.txt", "content": "one"},
                            }
                        ]
                    },
                    {
                        "text": "Declined.",
                        "usage": {"input": 7, "output": 3, "cache_read": 5},
                    },
                    {
                        "tool_calls": [
                            {
                                "id": "second",
                                "name": "write",
                                "args": {"path": "two.txt", "content": "two"},
                            }
                        ]
                    },
                    {"text": "Written.", "usage": {"input": 4, "output": 2}},
                    {
                        "tool_calls": [
                            {
                                "id": "third",
                                "name": "write",
                                "args": {"path": "three.txt", "content": "three"},
                            }
                        ]
                    },
                    {"text": "Recovered."},
                ]
            }
        )
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from nare.cli import main; raise SystemExit(main())",
        "acp",
        "--provider",
        "fake",
        "--model",
        "test",
        "--model-option",
        "other",
        "--replay",
        str(script),
        env={**os.environ, "NARE_HOME": str(home)},
        cwd=root,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout
    writer, reader = proc.stdin, proc.stdout

    def send(**msg: Any) -> None:
        writer.write(json.dumps({"jsonrpc": "2.0", **msg}).encode() + b"\n")

    async def receive() -> dict[str, Any]:
        line = await asyncio.wait_for(reader.readline(), timeout=30)
        assert line, "agent closed stdout"
        obj: dict[str, Any] = json.loads(line)
        assert obj["jsonrpc"] == "2.0"
        return obj

    async def request(i: int, method: str, **params: Any) -> dict[str, Any]:
        send(id=i, method=method, params=params)
        obj = await receive()
        assert obj["id"] == i and "error" not in obj, obj
        result: dict[str, Any] = obj["result"]
        return result

    try:
        init = await request(1, "initialize", protocolVersion=2, clientCapabilities={})
        assert init["protocolVersion"] == 1
        assert init["agentInfo"]["name"] == "nare"
        # Optional capabilities that were not advertised must fail explicitly.
        send(id=11, method="session/list", params={})
        unsupported = await receive()
        assert unsupported["id"] == 11 and unsupported["error"]["code"] == -32601
        created = await request(2, "session/new", cwd=str(root), mcpServers=[])
        sid = created["sessionId"]
        model = created["configOptions"][0]
        assert model["category"] == "model" and model["currentValue"] == "test"
        assert [opt["value"] for opt in model["options"]] == ["test", "other"]
        await request(
            3,
            "session/set_config_option",
            sessionId=sid,
            configId="model",
            value="other",
        )
        for i, action in enumerate(("deny", "allow", "cancel", "continue"), 4):
            send(
                id=i,
                method="session/prompt",
                params={"sessionId": sid, "prompt": [{"type": "text", "text": action}]},
            )
            updates = []
            permissions = 0
            while True:
                obj = await receive()
                if "method" not in obj:
                    assert obj["id"] == i and "error" not in obj, obj
                    break
                if obj["method"] == "$/cancel_request":
                    assert action == "cancel" and permissions == 1
                    continue
                assert obj["params"]["sessionId"] == sid
                if obj["method"] == "session/update":
                    updates.append(obj["params"]["update"])
                    continue
                assert obj["method"] == "session/request_permission"
                permissions += 1
                call = obj["params"]["toolCall"]
                assert call["kind"] == "edit"
                assert call["toolCallId"] == updates[-1]["toolCallId"]
                assert call["rawInput"]["path"].endswith(".txt")
                if action == "cancel":
                    send(method="session/cancel", params={"sessionId": sid})
                else:
                    choice = next(
                        opt["optionId"]
                        for opt in obj["params"]["options"]
                        if opt["kind"]
                        == ("allow_once" if action == "allow" else "reject_once")
                    )
                    send(
                        id=obj["id"],
                        result={"outcome": {"outcome": "selected", "optionId": choice}},
                    )
            assert permissions == int(action != "continue")
            response = obj["result"]
            if action == "cancel":
                assert response["stopReason"] == "cancelled"
            else:
                assert response["stopReason"] == "end_turn"
                assert (
                    "".join(
                        u["content"]["text"]
                        for u in updates
                        if u["sessionUpdate"] == "agent_message_chunk"
                    )
                    == {
                        "deny": "Declined.",
                        "allow": "Written.",
                        "continue": "Recovered.",
                    }[action]
                )
            if action in ("deny", "allow"):
                assert [
                    u["status"]
                    for u in updates
                    if u["sessionUpdate"] == "tool_call_update"
                ][-1] == ("failed" if action == "deny" else "completed")
                assert response["usage"]["totalTokens"] == (
                    15 if action == "deny" else 6
                )
        assert not (root / "one.txt").exists()
        assert (root / "two.txt").read_text() == "two"
        assert not (root / "three.txt").exists()
        await request(8, "session/close", sessionId=sid)
        send(
            id=9,
            method="session/load",
            params={"cwd": str(tmp_path), "sessionId": sid, "mcpServers": []},
        )
        assert "error" in await receive()
        send(
            id=10,
            method="session/load",
            params={"cwd": str(root), "sessionId": sid, "mcpServers": []},
        )
        history = []
        while "method" in (obj := await receive()):
            history.append(obj["params"]["update"])
        assert "result" in obj
        assert any(
            u["sessionUpdate"] == "agent_message_chunk"
            and u["content"]["text"] == "Recovered."
            for u in history
        )
        assert not (root / ".nare").exists()
    finally:
        writer.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:
            proc.kill()
            await proc.wait()
    assert proc.returncode == 0


async def test_staging_auth_and_streamed_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "NARE_BASE_URL",
        "NARE_MODEL",
        "NARE_PROVIDER",
        "VANIK_STAGING_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VANIK_API_KEY", "production-only")
    agent = NareAgent(parse_args(["acp", "--provider", "vanik-staging"]))
    client = AsyncMock()
    agent.on_connect(client)
    init = await agent.initialize(1)
    assert init.auth_methods and init.auth_methods[0].id == "login"
    session = await agent.new_session(str(tmp_path))
    prompt = wire.TextContentBlock(text="Hello")
    with pytest.raises(RequestError, match="VANIK_STAGING_API_KEY") as failure:
        await agent.prompt(session.session_id, [prompt])
    assert failure.value.code == -32000
    assert not list(tmp_path.rglob("acp-*.json"))

    monkeypatch.setenv("VANIK_STAGING_API_KEY", "staging-only")

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "api.vanikai.dev"
        assert request.headers["Authorization"] == "Bearer staging-only"
        if request.method == "GET":
            return httpx2.Response(
                200, json={"id": "glm-5.3-flash", "context_window": 262144}
            )
        body = json.loads(request.content)
        assert body["model"] == "glm-5.3-flash" and body["stream"]
        return answer_stream("Ready.")

    factory = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kw: factory(transport=httpx2.MockTransport(respond), **kw),
    )
    result = await agent.prompt(session.session_id, [prompt])
    assert result.stop_reason == "end_turn"
    assert result.model_dump(by_alias=True)["usage"]["totalTokens"] == 10
    chunks = [call.kwargs["update"] for call in client.session_update.await_args_list]
    assert (
        "".join(
            chunk.content.text
            for chunk in chunks
            if isinstance(chunk, wire.AgentMessageChunk)
        )
        == "Ready."
    )
    await agent.close_session(session.session_id)
    restarted = NareAgent(parse_args(["acp", "--provider", "vanik-staging"]))
    await restarted.resume_session(session.session_id, str(tmp_path))
    assert restarted.sessions[session.session_id].session is not None


async def test_session_options_and_mcp_are_local_to_a_workspace(tmp_path: Path) -> None:
    agent = NareAgent(
        parse_args(["acp", "--model", "primary", "--model-option", "extra"])
    )
    server = wire.McpServerStdio(name="tools", command="tool", args=[], env=[])
    selected = wire.InitialSessionConfigOption2(config_id="model", value="extra")
    first = await agent.new_session(
        str(tmp_path), mcp_servers=[server], config_options=[selected]
    )
    second = await agent.new_session(str(tmp_path))
    a = agent.sessions[first.session_id].args
    b = agent.sessions[second.session_id].args
    assert a.model == "extra" and b.model == "primary"
    assert list(a.mcp_servers) == ["tools"] and not b.mcp_servers
    with pytest.raises(RequestError, match="same name"):
        await agent.new_session(str(tmp_path), mcp_servers=[server, server])
    with pytest.raises(RequestError, match="Additional directories"):
        await agent.new_session(
            str(tmp_path), additional_directories=[str(tmp_path.parent)]
        )
    with pytest.raises(RequestError, match="Invalid session id"):
        await agent.load_session(str(tmp_path), "../outside")
