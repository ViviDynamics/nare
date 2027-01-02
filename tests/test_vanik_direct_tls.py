"""Exercise the real HTTP clients, including TLS verification and wire logs."""

from __future__ import annotations

import logging
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from nare.transport import make_transport
from test_vanik_transport import HELLO, KEY, answer_stream

TICKET = "loopback-test-ticket"


def test_direct_ca_is_a_vanik_setting() -> None:
    with pytest.raises(ValueError, match="direct_ca_file"):
        make_transport("openai", model="m", api_key=KEY, direct_ca_file="ca.pem")


@pytest.fixture
def certificate(tmp_path: Path) -> Path:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("the HTTPS fixture needs openssl")
    config = tmp_path / "cert.cnf"
    config.write_text(
        "[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ext\n"
        "[dn]\nCN=localhost\n[ext]\nsubjectAltName=IP:127.0.0.1\n"
        "basicConstraints=critical,CA:TRUE\n"
    )
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-config",
            str(config),
            "-days",
            "1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    return cert


@pytest.mark.parametrize("setting", ["env", "argument", "untrusted", "missing"])
async def test_private_host_ca_and_wire_logs(
    certificate: Path,
    setting: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    posts: list[tuple[str, str | None, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["content-length"]))
            posts.append((self.path, self.headers.get("authorization"), body))
            if self.server is api:
                self.send_response(307)
                self.send_header("Location", location)
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(answer_stream().content)

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.delenv("NARE_VANIK_DIRECT_CA_FILE", raising=False)
    if setting == "env":
        monkeypatch.setenv("NARE_VANIK_DIRECT_CA_FILE", str(certificate))
    elif setting == "missing":
        monkeypatch.setenv(
            "NARE_VANIK_DIRECT_CA_FILE", str(certificate.with_suffix(".missing"))
        )
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Handler) as api,
        ThreadingHTTPServer(("127.0.0.1", 0), Handler) as host,
    ):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certificate, certificate.with_name("key.pem"))
        host.socket = ctx.wrap_socket(host.socket, server_side=True)
        location = f"https://127.0.0.1:{host.server_port}/serve?ticket={TICKET}"
        threads = [
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            for server in (api, host)
        ]
        for t in threads:
            t.start()
        try:
            base = f"http://127.0.0.1:{api.server_port}/v1"
            if setting == "argument":
                rail = make_transport(
                    "vanik",
                    model="m",
                    base_url=base,
                    api_key=KEY,
                    direct_ca_file=certificate,
                )
            else:
                rail = make_transport(
                    "vanik-staging", model="m", base_url=base, api_key=KEY
                )
            with caplog.at_level(logging.DEBUG):
                if setting == "missing":
                    with pytest.raises(RuntimeError, match="CA file"):
                        await rail.turn(HELLO, [])
                elif setting == "untrusted":
                    with pytest.raises(RuntimeError, match="certificate"):
                        await rail.turn(HELLO, [])
                else:
                    reply = await rail.turn(HELLO, [])
                    assert reply.content == [{"type": "text", "text": "hello"}]
        finally:
            api.shutdown()
            host.shutdown()
            for t in threads:
                t.join(3)
    assert TICKET not in caplog.text
    assert posts[0][:2] == ("/v1/chat/completions", f"Bearer {KEY}")
    if setting in ("untrusted", "missing"):
        assert len(posts) == 1
    else:
        assert posts[1:] == [(f"/serve?ticket={TICKET}", None, posts[0][2])]
