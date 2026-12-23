from http.client import HTTPConnection
from urllib.parse import urlsplit

import pytest
from preview import preview


@pytest.fixture
def site(tmp_path):
    (tmp_path / "index.html").write_text("Welcome home")
    with preview(tmp_path) as url:
        yield urlsplit(url)


def get(site, path):
    conn = HTTPConnection(site.hostname, site.port, timeout=20)
    try:
        conn.request("GET", path)
        reply = conn.getresponse()
        return reply.status, reply.read()
    finally:
        conn.close()


def test_loopback(site):
    assert site.hostname == "127.0.0.1" and site.port


def test_home_page(site):
    assert get(site, "/") == (200, b"Welcome home")
    assert get(site, "/index.html") == (200, b"Welcome home")


def test_missing_file(site):
    assert get(site, "/missing")[0] == 404
