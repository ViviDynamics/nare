"""The vanik provider (#398): the openai rail on the Vanik AI inference API,
with Vanik's error envelope, its capacity refusals and its limits.

Offline throughout, against httpx's mock transport, except the one live test,
which reaches the staging deployment only when VANIK_STAGING_API_KEY is set
and `-m live` asks for it.
"""

from __future__ import annotations

import json
import os
import random
import secrets
from typing import Any

import httpx2
import pytest

from nare.loop import CapacityQueue, RetryPolicy, run
from nare.session import Message, new_session
from nare.tools import Policy
from nare.transport import (
    CREDENTIAL_ENV,
    Capacity,
    ProviderStatusError,
    Transient,
    Transport,
    capacity_refusal,
    make_transport,
)
from nare.transport.vanik import (
    PRODUCTION_BASE_URL,
    STAGING_BASE_URL,
    VanikError,
    VanikStreamError,
    VanikTransport,
)
from test_retry import Sleeps

KEY = "vanik-test-" + "a" * 32
STAGING_KEY = "vanik-staging-test-" + "b" * 32
HELLO = [Message("user", [{"type": "text", "text": "hi"}])]
# Read before the fixture below clears the variable for the offline tests.
LIVE_STAGING_KEY = os.environ.get("VANIK_STAGING_API_KEY")

_check: Transport = VanikTransport(model="m", api_key=KEY)


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("VANIK_API_KEY", "VANIK_STAGING_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def sse(*frames: str) -> bytes:
    return "".join(f"{frame}\n\n" for frame in frames).encode()


def chunk(**delta: Any) -> str:
    return "data: " + json.dumps(
        {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
    )


def finished(reason: str = "stop") -> str:
    return "data: " + json.dumps(
        {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}
    )


USAGE = "data: " + json.dumps(
    {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
)
DONE = "data: [DONE]"


def answer_stream(text: str = "hello") -> httpx2.Response:
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=sse(chunk(content=text), finished(), USAGE, DONE),
    )


def refused(
    status: int,
    code: str,
    *,
    retriable: bool,
    retry_after: str | None = None,
    details: dict[str, Any] | None = None,
) -> httpx2.Response:
    body: dict[str, Any] = {
        "code": code,
        "message": f"{code} message",
        "retriable": retriable,
    }
    if details is not None:
        body["details"] = details
    headers = {"x-trace-id": "trace-1"}
    if retry_after is not None:
        headers["retry-after"] = retry_after
    return httpx2.Response(status, headers=headers, json=body)


class Server:
    """Plays `chats` in order, recording every request it is sent."""

    def __init__(self, *chats: httpx2.Response) -> None:
        self.chats = list(chats)
        self.seen: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append(request)
        return self.chats.pop(0)

    def posts(self) -> list[dict[str, Any]]:
        assert all(r.method == "POST" for r in self.seen)
        return [json.loads(r.content) for r in self.seen]


def vanik(server: Server, **kwargs: Any) -> VanikTransport:
    params: dict[str, Any] = {
        "model": "m",
        "api_key": KEY,
        "http_client": httpx2.AsyncClient(transport=httpx2.MockTransport(server)),
    }
    params.update(kwargs)
    return VanikTransport(**params)


# Building -------------------------------------------------------------------


def test_vanik_is_production_and_vanik_staging_is_staging() -> None:
    prod = make_transport("vanik", model="m", api_key=KEY)
    staging = make_transport("vanik-staging", model="m", api_key=STAGING_KEY)
    assert isinstance(prod, VanikTransport) and isinstance(staging, VanikTransport)
    assert prod._base_url == PRODUCTION_BASE_URL == "https://api.vanikai.com/v1"
    assert staging._base_url == STAGING_BASE_URL == "https://api.vanikai.dev/v1"
    assert (prod.provider, staging.provider) == ("vanik", "vanik-staging")


def test_base_url_overrides_the_endpoint() -> None:
    transport = make_transport(
        "vanik", model="m", api_key=KEY, base_url="https://vanik.example/v1/"
    )
    assert isinstance(transport, VanikTransport)
    assert transport._base_url == "https://vanik.example/v1"


def test_each_deployment_reads_its_own_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VANIK_API_KEY", KEY)
    monkeypatch.setenv("VANIK_STAGING_API_KEY", STAGING_KEY)
    assert VanikTransport(model="m")._key == KEY
    assert VanikTransport(model="m", staging=True)._key == STAGING_KEY


def test_a_production_key_is_not_used_for_staging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VANIK_API_KEY", KEY)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-not-this-one")
    with pytest.raises(ValueError) as raised:
        VanikTransport(model="m", staging=True)
    assert str(raised.value) == (
        "no API key: set VANIK_STAGING_API_KEY in the environment, or run nare "
        "auth login --provider vanik-staging (there is no --api-key flag; argv "
        "is world-readable)"
    )


def test_image_input_is_refused() -> None:
    with pytest.raises(ValueError, match="vanik accepts text only"):
        make_transport("vanik", model="m", api_key=KEY, image_input=True)
    assert VanikTransport.supports_image_input is False


@pytest.mark.parametrize(
    ("option", "message"),
    [
        ({"thinking_budget": 1024}, "thinking_budget requires"),
        ({"proxy_num_retries": 0}, "proxy_num_retries requires the openai"),
        ({"region": "us-east-1"}, "--region applies only to --provider bedrock"),
    ],
)
def test_options_of_other_rails_are_refused(
    option: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        make_transport("vanik-staging", model="m", api_key=STAGING_KEY, **option)


def test_the_keys_are_withheld_from_bash() -> None:
    assert {"VANIK_API_KEY", "VANIK_STAGING_API_KEY"} <= CREDENTIAL_ENV


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"context_window": True, "max_output_tokens": -1},
        {"id": "another", "context_window": 99},
        None,
    ],
)
async def test_missing_or_invalid_limits_are_unknown(body: Any) -> None:
    server = Server(httpx2.Response(200, json=body))
    transport = vanik(server)
    assert await transport.context_window() is None
    assert await transport.prices() is None
    assert len(server.seen) == 1


@pytest.mark.parametrize("asked, sent", [(9000, 8192), (4096, 4096), (None, None)])
async def test_vanik_published_limits(asked: int | None, sent: int | None) -> None:
    server = Server(
        httpx2.Response(
            200,
            json={
                "id": "owner/flash",
                "context_window": 128000,
                "max_output_tokens": 8192,
            },
        ),
        answer_stream(),
    )
    transport = vanik(
        server, staging=True, model="owner/flash", max_tokens=asked, effort="max"
    )
    session = new_session("hi")
    events = [e async for e in run(session, transport=transport, context_window=200000)]
    assert session.status == "done", session.error
    get, post = server.seen
    assert str(get.url) == STAGING_BASE_URL + "/models/owner%2Fflash"
    assert get.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(post.content).get("max_tokens") == sent
    [detail] = [e.detail for e in events if "context_window" in e.detail]
    assert detail["context_window"] == {"source": "backend", "tokens": 128000}
    cap = detail["capabilities"]
    assert cap["source"] == "models" and cap["max_output_tokens"] == 8192
    assert cap["requested"] == {
        "max_tokens": asked,
        "effort": "max",
        "context_window": 200000,
    }
    assert cap["sent"] == {"max_tokens": sent, "effort": "xhigh"}
    assert "effective" not in cap


# The request ----------------------------------------------------------------


@pytest.mark.parametrize("streaming", [False, True])
async def test_every_request_is_streamed_on_the_wire(streaming: bool) -> None:
    server = Server(answer_stream("hello"))
    reply = await vanik(server, streaming=streaming).turn(HELLO, [])
    assert reply.content == [{"type": "text", "text": "hello"}]
    assert reply.stop_reason == "end_turn"
    assert (reply.usage.input, reply.usage.output) == (7, 3)
    [post] = server.posts()
    assert post["stream"] is True
    assert post["stream_options"] == {"include_usage": True}
    assert server.seen[-1].headers["authorization"] == f"Bearer {KEY}"
    assert str(server.seen[-1].url) == f"{PRODUCTION_BASE_URL}/chat/completions"


@pytest.mark.parametrize(
    ("effort", "sent"), [("max", "xhigh"), ("xhigh", "xhigh"), ("low", "low")]
)
async def test_effort_stops_at_xhigh(effort: str, sent: str) -> None:
    server = Server(answer_stream())
    await vanik(server, effort=effort).turn(HELLO, [])
    assert server.posts()[0]["reasoning_effort"] == sent


async def test_reasoning_arrives_as_thinking() -> None:
    server = Server(
        httpx2.Response(
            200,
            content=sse(
                chunk(reasoning_content="think"),
                chunk(content="answer"),
                finished(),
                USAGE,
                DONE,
            ),
        )
    )
    reply = await vanik(server).turn(HELLO, [])
    assert reply.content == [
        {"type": "thinking", "thinking": "think"},
        {"type": "text", "text": "answer"},
    ]


async def test_keepalive_comments_are_ignored() -> None:
    server = Server(
        httpx2.Response(
            200,
            content=b": keepalive\n\n"
            + sse(chunk(content="ok"), finished(), USAGE, DONE),
        )
    )
    reply = await vanik(server).turn(HELLO, [])
    assert reply.content == [{"type": "text", "text": "ok"}]


# Errors ---------------------------------------------------------------------


async def test_the_envelope_is_read() -> None:
    server = Server(
        refused(
            402,
            "credits_insufficient",
            retriable=False,
            details={"balance": 0},
        )
    )
    transport = vanik(server)
    with pytest.raises(VanikError) as raised:
        await transport.turn(HELLO, [])
    error = raised.value
    assert (error.status_code, error.code, error.retriable) == (
        402,
        "credits_insufficient",
        False,
    )
    assert str(error) == (
        "vanik chat completion failed with HTTP 402 credits_insufficient: "
        'credits_insufficient message (details: {"balance": 0}) [trace trace-1]'
    )
    assert transport.transient(error) is None


async def test_a_model_the_key_may_not_use_names_the_ones_it_may() -> None:
    allowed = {"allowed_models": ["glm-5.3-flash"], "requested_model": "nope"}
    server = Server(refused(403, "model_not_allowed", retriable=False, details=allowed))
    transport = vanik(server, model="nope")
    with pytest.raises(VanikError) as raised:
        await transport.turn(HELLO, [])
    assert "model_not_allowed" in str(raised.value)
    assert '"allowed_models": ["glm-5.3-flash"]' in str(raised.value)
    assert transport.transient(raised.value) is None


async def test_a_retriable_envelope_is_resent_after_its_retry_after() -> None:
    server = Server(
        refused(503, "backend_unavailable", retriable=True, retry_after="2")
    )
    transport = vanik(server)
    with pytest.raises(VanikError) as raised:
        await transport.turn(HELLO, [])
    assert transport.transient(raised.value) == Transient(
        "status", status=503, retry_after=2.0
    )


async def test_retriable_false_wins_over_a_retry_status() -> None:
    server = Server(refused(503, "sandbox_unavailable", retriable=False))
    transport = vanik(server)
    with pytest.raises(VanikError) as raised:
        await transport.turn(HELLO, [])
    assert transport.transient(raised.value) is None


@pytest.mark.parametrize(
    "status, code, retriable, hint",
    [
        (401, "invalid_api_key", True, "true"),
        (403, "forbidden", True, "true"),
        (429, "insufficient_quota", True, "true"),
        (503, "backend_unavailable", True, "false"),
        (503, "backend_unavailable", False, "true"),
    ],
)
async def test_vanik_terminal_http_failures_keep_the_retry_delay(
    status: int, code: str, retriable: bool, hint: str
) -> None:
    from nare.transport import provider_failure

    response = refused(status, code, retriable=retriable)
    response.headers.update({"x-should-retry": hint, "retry-after-ms": "2300"})
    transport = vanik(Server(response))
    with pytest.raises(VanikError) as raised:
        await transport.turn(HELLO, [])
    assert transport.transient(raised.value) is None
    failure = provider_failure(raised.value, None, attempts=1, constrained=False)
    assert failure["reason"] == ("quota" if status == 429 else "status")
    assert failure["retry_after_ms"] == 2300


async def test_an_edge_error_page_is_not_an_envelope() -> None:
    page = "<html><head><title>524: A timeout occurred</title></head></html>"
    server = Server(
        httpx2.Response(524, headers={"content-type": "text/html"}, text=page)
    )
    transport = vanik(server)
    with pytest.raises(ProviderStatusError) as raised:
        await transport.turn(HELLO, [])
    assert not isinstance(raised.value, VanikError)
    assert transport.transient(raised.value) == Transient("status", status=524)


def error_frame(code: str, *, retriable: bool) -> bytes:
    envelope = {"code": code, "message": f"{code} message", "retriable": retriable}
    return f"event: error\ndata: {json.dumps(envelope)}\n\n".encode()


@pytest.mark.parametrize("streaming", [False, True])
async def test_an_error_frame_ends_the_stream_with_its_reason(streaming: bool) -> None:
    server = Server(
        httpx2.Response(
            200,
            content=sse(chunk(content="partial"))
            + error_frame("stream_duration_limit", retriable=False),
        )
    )
    transport = vanik(server, streaming=streaming)
    with pytest.raises(VanikStreamError) as raised:
        await transport.turn(HELLO, [])
    assert str(raised.value) == (
        "vanik stream error: stream_duration_limit: stream_duration_limit message"
    )
    assert transport.transient(raised.value) is None


async def test_a_retriable_error_frame_is_resent_as_a_dropped_stream() -> None:
    server = Server(
        httpx2.Response(
            200, content=error_frame("host.abrupt_disconnect", retriable=True)
        )
    )
    transport = vanik(server)
    with pytest.raises(VanikStreamError) as raised:
        await transport.turn(HELLO, [])
    assert transport.transient(raised.value) == Transient("stream")


async def test_an_unreadable_error_frame_is_still_an_error() -> None:
    server = Server(
        httpx2.Response(200, content=b'event: error\ndata: {"oops": 1}\n\n')
    )
    with pytest.raises(VanikStreamError, match=r'vanik stream error: \{"oops": 1\}'):
        await vanik(server).turn(HELLO, [])


async def test_the_openai_rail_still_reads_its_own_error_frames() -> None:
    from nare.transport.openai import OpenAITransport

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b'data: {"error": {"message": "x"}}\n\n')

    transport = OpenAITransport(
        model="m",
        api_key="k",
        streaming=True,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    with pytest.raises(RuntimeError, match="stream provider error"):
        await transport.turn(HELLO, [])


# Capacity refusals ----------------------------------------------------------


def capacity_of(error: BaseException) -> Capacity | None:
    return capacity_refusal(
        error,
        VanikTransport.capacity_markers,
        emitted=False,
        statuses=VanikTransport.capacity_statuses,
    )


async def failure(response: httpx2.Response) -> BaseException:
    with pytest.raises(VanikError) as raised:
        await vanik(Server(response)).turn(HELLO, [])
    return raised.value


async def test_no_eligible_offer_is_a_503_capacity_refusal() -> None:
    error = await failure(
        refused(503, "no_eligible_offer", retriable=True, retry_after="2")
    )
    assert capacity_of(error) == Capacity("no_eligible_offer", 2.0, 503)


async def test_parallel_limit_exceeded_is_a_429_capacity_refusal() -> None:
    error = await failure(
        refused(429, "parallel_limit_exceeded", retriable=True, retry_after="1")
    )
    assert capacity_of(error) == Capacity("parallel_limit_exceeded", 1.0, 429)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (429, "rate_limited"),
        (429, "tpm_limit_exceeded"),
        (503, "router_unavailable"),
        (502, "backend_unavailable"),
    ],
)
async def test_other_refusals_are_not_queued(status: int, code: str) -> None:
    assert capacity_of(await failure(refused(status, code, retriable=True))) is None


def test_a_503_is_a_capacity_status_only_where_the_transport_says_so() -> None:
    error = ProviderStatusError("HTTP 503 no_eligible_offer", status_code=503)
    assert capacity_refusal(error, ("no_eligible_offer",), emitted=False) is None


async def test_a_queued_503_is_waited_out_and_reported_with_its_status() -> None:
    server = Server(
        httpx2.Response(404),
        refused(503, "no_eligible_offer", retriable=True, retry_after="2"),
        answer_stream("done"),
    )
    session = new_session("go")
    sleeps = Sleeps()
    events = [
        e
        async for e in run(
            session,
            transport=vanik(server),
            retry=RetryPolicy(retries=0, sleep=sleeps),
            capacity=CapacityQueue(sleep=sleeps, rng=random.Random(398)),
            policy=Policy(),
            context_window=100000,
        )
    ]
    assert session.status == "done", session.error
    assert session.capacity_refusals == 1
    assert session.retries == 0
    assert sleeps.waits == [2.0]
    assert server.seen.pop(0).method == "GET"
    [first, second] = server.posts()
    assert first == second
    [event] = [e for e in events if "capacity" in e.detail]
    assert event.text.startswith("capacity refusal (HTTP 503, no_eligible_offer)")
    assert event.detail["capacity"]["status"] == 503


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx2.Response(409, json={"code": "host_yielded"}), "host_yielded"),
        (
            httpx2.Response(502, json={"error": {"code": "host_yielded"}}),
            "host_yielded",
        ),
        (
            httpx2.Response(503, headers={"X-Original-Status": "504"}, text="busy"),
            "original_status",
        ),
        (
            httpx2.Response(
                503, headers={"x-original-status": "502"}, json={"code": "upstream"}
            ),
            "original_status",
        ),
        (
            httpx2.Response(
                503,
                headers={"X-Original-Status": "502"},
                json={"code": "host_yielded", "retriable": True},
            ),
            "host_yielded",
        ),
    ],
)
async def test_vanik_queues_a_host_refusal_before_dispatch(
    response: httpx2.Response, reason: str
) -> None:
    response.headers["Retry-After"] = "3"
    server = Server(httpx2.Response(404), response, answer_stream())
    session = new_session("go")
    sleeps = Sleeps()
    events = [
        event
        async for event in run(
            session,
            transport=vanik(server, streaming=True),
            retry=RetryPolicy(retries=0),
            capacity=CapacityQueue(sleep=sleeps),
        )
    ]
    assert session.status == "done", session.error
    assert sleeps.waits == [3.0]
    assert session.capacity_refusals == 1 and session.retries == 0
    [detail] = [e.detail["capacity"] for e in events if "capacity" in e.detail]
    assert (detail["reason"], detail["status"]) == (reason, response.status_code)
    first, second = [r for r in server.seen if r.method == "POST"]
    assert first.content == second.content


@pytest.mark.parametrize(
    "response",
    [
        refused(503, "host_yielded", retriable=False),
        httpx2.Response(
            503, json={"error": {"code": "host_yielded", "retriable": False}}
        ),
        httpx2.Response(
            503,
            json={"retriable": False, "error": {"code": "host_yielded"}},
            headers={"X-Original-Status": "502", "x-should-retry": "true"},
        ),
        httpx2.Response(
            503, headers={"X-Original-Status": "502"}, json={"retriable": False}
        ),
        httpx2.Response(
            503,
            headers={"X-Original-Status": "504", "x-should-retry": "false"},
        ),
        refused(401, "host_yielded", retriable=True),
        refused(402, "host_yielded", retriable=True),
        refused(403, "host_yielded", retriable=True),
        httpx2.Response(
            429, json={"code": "host_yielded", "message": "insufficient credits"}
        ),
    ],
)
async def test_a_host_signal_cannot_override_a_retry_veto(
    response: httpx2.Response,
) -> None:
    sleeps = Sleeps()
    server = Server(httpx2.Response(404), response, answer_stream())
    session = new_session("go")
    async for _ in run(
        session,
        transport=vanik(server),
        retry=RetryPolicy(retries=1, sleep=sleeps),
        capacity=CapacityQueue(sleep=sleeps),
    ):
        pass
    assert session.status == "error"
    assert not sleeps.waits and session.retries == session.capacity_refusals == 0
    assert [r.method for r in server.seen] == ["GET", "POST"]


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(503, json={"message": "host_yielded"}),
        httpx2.Response(503, json={"error": {"message": "host_yielded"}}),
        httpx2.Response(502, headers={"X-Original-Status": "504"}),
        httpx2.Response(503, text="X-Original-Status: 502"),
    ],
)
async def test_only_structured_host_refusals_queue(response: httpx2.Response) -> None:
    with pytest.raises(ProviderStatusError) as raised:
        await vanik(Server(response)).turn(HELLO, [])
    assert capacity_of(raised.value) is None


async def test_an_unrelated_nested_error_keeps_the_normal_status_policy() -> None:
    response = httpx2.Response(503, json={"error": {"code": "gateway_error"}})
    transport = vanik(Server(response))
    with pytest.raises(ProviderStatusError) as raised:
        await transport.turn(HELLO, [])
    assert capacity_of(raised.value) is None
    assert transport.transient(raised.value) == Transient("status", status=503)


@pytest.mark.parametrize("enabled", [False, True])
async def test_with_no_queue_or_no_queue_budget_only_normal_retries_apply(
    enabled: bool,
) -> None:
    response = httpx2.Response(
        503, headers={"X-Original-Status": "502", "Retry-After": "4"}
    )
    server = Server(httpx2.Response(404), response, answer_stream())
    session = new_session("go")
    sleeps = Sleeps()
    async for _ in run(
        session,
        transport=vanik(server),
        retry=RetryPolicy(retries=1, sleep=sleeps),
        capacity=CapacityQueue(max_wait=1, sleep=sleeps) if enabled else None,
    ):
        pass
    assert session.status == "done" and sleeps.waits == [4.0]
    assert session.retries == 1 and session.capacity_refusals == 0


# Live -----------------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(
    not LIVE_STAGING_KEY,
    reason="needs a Vanik staging key in VANIK_STAGING_API_KEY",
)
async def test_live_staging_smoke() -> None:
    """The model must use fresh content returned by the tool."""
    model = os.environ.get("VANIK_STAGING_MODEL", "glm-5.3-flash")
    transport = make_transport(
        "vanik-staging",
        model=model,
        api_key=LIVE_STAGING_KEY,
        max_tokens=2048,
        effort="low",
    )
    reply = await transport.turn(
        [Message("user", [{"type": "text", "text": "Reply with the word OK."}])], []
    )
    assert reply.stop_reason in ("end_turn", "max_tokens")
    assert reply.usage.output > 0
    tool = {
        "name": "read",
        "description": "Read a file and return its text.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    }
    messages = [
        Message(
            "user",
            [
                {
                    "type": "text",
                    "text": "Read README.md and return only its exact contents.",
                }
            ],
        )
    ]
    called = await transport.turn(messages, [tool])
    assert called.stop_reason == "tool_use"
    assert called.tool_calls and called.tool_calls[0].name == "read"
    assert isinstance(called.tool_calls[0].args.get("path"), str)

    nonce = secrets.token_hex(12)
    messages.extend(
        [
            Message("assistant", called.content),
            Message(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": called.tool_calls[0].id,
                        "content": nonce,
                    }
                ],
            ),
        ]
    )
    answer = await transport.turn(messages, [tool])
    assert answer.stop_reason == "end_turn"
    assert nonce in "".join(b.get("text", "") for b in answer.content)


async def test_custom_url_preserves_the_model_endpoint() -> None:
    server = Server(httpx2.Response(200, json={"context_window": 64000}))
    transport = vanik(server, base_url="https://custom.test/proxy/v1/")
    assert await transport.context_window() == 64000
    assert str(server.seen[0].url) == "https://custom.test/proxy/v1/models/m"


@pytest.mark.parametrize(
    "status,code,retriable",
    [
        (503, "parallel_limit_exceeded", True),
        (429, "no_eligible_offer", True),
        (503, "no_eligible_offer", False),
    ],
)
async def test_capacity_queue_requires_exact_retriable_pair(
    status: int, code: str, retriable: bool
) -> None:
    assert (
        capacity_of(await failure(refused(status, code, retriable=retriable))) is None
    )


async def test_vanik_combined_window_reserves_output() -> None:
    server = Server(
        httpx2.Response(200, json={"context_window": 2000, "max_output_tokens": 1500})
    )
    s = new_session("x" * 3000)
    events = [e async for e in run(s, transport=vanik(server, max_tokens=3000))]
    assert s.stop_reason == "context" and len(server.seen) == 1
    assert events[-1].detail["context"]["output_reserve"] == 1500


async def test_transient_discovery_failure_does_not_poison_another_key() -> None:
    server = Server(
        httpx2.Response(403), httpx2.Response(200, json={"context_window": 50000})
    )
    assert await vanik(server).context_window() is None
    assert await vanik(server, api_key=STAGING_KEY).context_window() == 50000


async def test_capacity_ignores_an_edge_page_mentioning_a_marker() -> None:
    response = httpx2.Response(503, text="edge error: no_eligible_offer")
    with pytest.raises(ProviderStatusError) as raised:
        await vanik(Server(response)).turn(HELLO, [])
    assert capacity_of(raised.value) is None


async def test_discovery_preserves_advertised_max_effort() -> None:
    server = Server(
        httpx2.Response(200, json={"supported_reasoning_efforts": ["max", "low"]}),
        answer_stream(),
    )
    t = vanik(server, effort="max")
    settings = await t.generation_settings(None)
    assert settings["sent"]["effort"] == "max"
    await t.turn(HELLO, [])
    assert json.loads(server.seen[-1].content)["reasoning_effort"] == "max"


@pytest.mark.parametrize("retry", [False, True])
async def test_vanik_discovery_obeys_retry_hint_and_recovers_on_reuse(
    retry: bool,
) -> None:
    server = Server(
        httpx2.Response(503, json={"code": "busy", "retriable": retry}),
        httpx2.Response(200, json={"context_window": 78000, "max_output_tokens": 128}),
    )
    t = vanik(server, max_tokens=2000)
    settings = await t.generation_settings(None)
    if not retry:
        assert settings["context_window"] is None and len(server.seen) == 1
        settings = await t.generation_settings(None)
    assert settings["context_window"] == 78000
    assert settings["sent"]["max_tokens"] == 128
    assert len(server.seen) == 2
    assert await t.context_window() == 78000 and len(server.seen) == 2
