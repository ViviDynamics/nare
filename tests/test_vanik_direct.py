"""Vanik's single-use chat redirect, including the outer retry loop (#432)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx2
import pytest

from nare.loop import CapacityQueue, RetryPolicy, run
from nare.session import new_session, save
from nare.transport import vanik_direct
from nare.transport.vanik import STAGING_BASE_URL, VanikTransport
from test_retry import Sleeps
from test_vanik_transport import HELLO, KEY, answer_stream, chunk, error_frame, sse

API = f"{STAGING_BASE_URL}/chat/completions"
PASS = "synthetic-single-use-pass"
HOST = f"https://worker.example:6063/chat?ticket={PASS}&version=1"


@pytest.fixture(autouse=True)
def no_private_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NARE_VANIK_DIRECT_CA_FILE", raising=False)


def redirect(target: str = HOST) -> httpx2.Response:
    return httpx2.Response(307, headers={"location": target})


class Route:
    """Play responses in order, recording model requests separately from discovery."""

    def __init__(self, *replies: httpx2.Response | Exception) -> None:
        self.replies = list(replies)
        self.posts: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            assert vanik_direct.DIRECT_HEADER not in request.headers
            return httpx2.Response(200, json={"id": "m", "context_window": 32000})
        self.posts.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def transport(self, *, streaming: bool = False) -> VanikTransport:
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(self),
            headers={"X-Api-Key": KEY, "Cookie": "only=api"},
            follow_redirects=True,
        )
        return VanikTransport(
            model="m",
            staging=True,
            api_key=KEY,
            http_client=client,
            streaming=streaming,
        )


@pytest.mark.parametrize("streaming", [False, True])
async def test_one_https_post_keeps_bytes_and_leaves_the_key_at_the_api(
    streaming: bool, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    route = Route(redirect(), answer_stream())
    session = new_session("café 🌿")
    with caplog.at_level(logging.DEBUG):
        events = [
            e
            async for e in run(session, transport=route.transport(streaming=streaming))
        ]
    assert session.status == "done", session.error
    api, host = route.posts
    assert str(api.url) == API and str(host.url) == HOST
    assert api.headers[vanik_direct.DIRECT_HEADER] == "allow"
    assert api.headers["authorization"] == f"Bearer {KEY}"
    assert api.method == host.method == "POST"
    assert api.content == host.content
    assert json.loads(host.content)["stream"] is True
    assert host.headers["content-type"] == "application/json"
    assert vanik_direct.DIRECT_HEADER not in host.headers
    assert not {"authorization", "x-api-key", "cookie"} & host.headers.keys()
    assert KEY not in str(host.headers)
    assert [e.text for e in events if e.type == "output"] == ["hello"]
    assert session.retries == 0
    saved = tmp_path / "session.json"
    save(session, saved)
    assert PASS not in saved.read_text() + repr(events) + caplog.text


async def test_api_signing_hooks_do_not_run_on_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = Route(redirect(), answer_stream())

    async def sign(request: httpx2.Request) -> None:
        request.headers["authorization"] = f"Bearer {KEY}"

    monkeypatch.setattr(
        vanik_direct,
        "_host_client",
        lambda ca: httpx2.AsyncClient(transport=httpx2.MockTransport(route)),
    )
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(route), event_hooks={"request": [sign]}
    ) as client:
        rail = VanikTransport(model="m", api_key=KEY, http_client=client)
        await rail.turn(HELLO, [])
    api, host = route.posts
    assert api.headers["authorization"] == f"Bearer {KEY}"
    assert "authorization" not in host.headers


@pytest.mark.parametrize(
    "target",
    [
        None,
        f"http://worker.example/{PASS}",
        f"/{PASS}",
        f"//worker.example/{PASS}",
        f"https:///{PASS}",
        f"https://user@worker.example/{PASS}",
        f"https://worker.example:{PASS}/",
        f"https://worker.example/#{PASS}",
        f"https://[broken/{PASS}",
        f"https://worker.example:0/{PASS}",
    ],
)
async def test_invalid_redirect_is_terminal_before_a_second_post(
    target: str | None,
) -> None:
    route = Route(redirect(target) if target else httpx2.Response(307), answer_stream())
    with pytest.raises(RuntimeError, match="redirect") as caught:
        await route.transport().turn(HELLO, [])
    assert len(route.posts) == 1
    assert PASS not in str(caught.value)


async def test_an_ambiguous_location_is_never_followed() -> None:
    response = httpx2.Response(307, headers=[("Location", HOST), ("Location", HOST)])
    route = Route(response, answer_stream())
    with pytest.raises(RuntimeError, match="redirect"):
        await route.transport().turn(HELLO, [])
    assert len(route.posts) == 1


@pytest.mark.parametrize("status", [301, 302, 303, 308])
async def test_only_a_307_can_route_chat(status: int) -> None:
    route = Route(httpx2.Response(status, headers={"location": HOST}), answer_stream())
    with pytest.raises(RuntimeError, match="redirect"):
        await route.transport().turn(HELLO, [])
    assert len(route.posts) == 1


@pytest.mark.parametrize("failure", [httpx2.ConnectError, httpx2.ConnectTimeout])
async def test_only_connect_failure_falls_back_through_api_once(
    failure: type[httpx2.TransportError], caplog: pytest.LogCaptureFixture
) -> None:
    route = Route(redirect(), failure(HOST), answer_stream())
    with caplog.at_level(logging.DEBUG):
        reply = await route.transport().turn(HELLO, [])
    assert reply.content == [{"type": "text", "text": "hello"}]
    first, direct, fallback = route.posts
    assert str(first.url) == str(fallback.url) == API
    assert str(direct.url) == HOST
    assert first.content == direct.content == fallback.content
    assert fallback.headers["authorization"] == first.headers["authorization"]
    assert fallback.headers[vanik_direct.DIRECT_HEADER] == "deny"
    assert PASS not in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        redirect(),
        httpx2.Response(403, text=HOST),
        httpx2.Response(409, text=HOST),
        httpx2.Response(409, json={"code": "host_yielded"}),
        httpx2.Response(503, headers={"X-Original-Status": "502"}),
        httpx2.Response(
            503,
            headers={"x-should-retry": "true"},
            json={"code": "no_eligible_offer", "message": HOST, "retriable": True},
        ),
        httpx2.ReadTimeout(HOST),
        httpx2.WriteError(HOST),
        httpx2.Response(200, content=error_frame(HOST, retriable=True)),
        httpx2.Response(200, content=b"event: host.draining\ndata: {}\n\n"),
        httpx2.Response(200, content=error_frame("host.draining", retriable=True)),
        httpx2.Response(
            200,
            content=sse(chunk(content="partial")) + error_frame(HOST, retriable=True),
        ),
        httpx2.Response(200, content=b": incomplete\n\n"),
    ],
)
async def test_direct_failures_never_replay_or_expose_the_location(
    failure: httpx2.Response | Exception,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    route = Route(redirect(), failure, answer_stream())
    session = new_session("hello")
    sleep = Sleeps()
    with caplog.at_level(logging.DEBUG):
        events = [
            e
            async for e in run(
                session,
                transport=route.transport(streaming=True),
                retry=RetryPolicy(retries=2, sleep=sleep),
                capacity=CapacityQueue(sleep=sleep),
            )
        ]
    assert session.status == "error"
    assert [str(p.url) for p in route.posts] == [API, HOST]
    assert not sleep.waits and session.retries == session.capacity_refusals == 0
    assert not any(e.type == "output" for e in events)
    saved = tmp_path / "session.json"
    save(session, saved)
    assert PASS not in saved.read_text() + repr(events) + caplog.text


async def test_a_second_redirect_during_fallback_is_refused() -> None:
    route = Route(redirect(), httpx2.ConnectError(HOST), redirect(), answer_stream())
    with pytest.raises(RuntimeError, match="redirect"):
        await route.transport().turn(HELLO, [])
    assert [str(p.url) for p in route.posts] == [API, HOST, API]


async def test_no_fallback_after_the_request_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[str] = []
    now = 0.0
    monkeypatch.setattr(vanik_direct, "monotonic", lambda: now)

    async def slow_host(request: httpx2.Request) -> httpx2.Response:
        nonlocal now
        posted.append(str(request.url))
        if len(posted) == 1:
            now += 1
            return redirect()
        assert request.extensions["timeout"]["connect"] == 2
        now += 2
        raise httpx2.ConnectTimeout(HOST)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(slow_host)) as client:
        rail = VanikTransport(
            model="m",
            staging=True,
            api_key=KEY,
            http_client=client,
            request_timeout=3,
        )
        with pytest.raises(RuntimeError, match="deadline"):
            await rail.turn(HELLO, [])
    assert posted == [API, HOST]


async def test_fallback_failure_does_not_start_another_direct_attempt() -> None:
    route = Route(
        redirect(), httpx2.ConnectError(HOST), httpx2.Response(503), answer_stream()
    )
    session = new_session("hello")
    sleep = Sleeps()
    async for _ in run(
        session, transport=route.transport(), retry=RetryPolicy(retries=2, sleep=sleep)
    ):
        pass
    assert [str(p.url) for p in route.posts] == [API, HOST, API]
    assert session.status == "error" and not sleep.waits
    assert session.failure and session.failure["status"] == 503
