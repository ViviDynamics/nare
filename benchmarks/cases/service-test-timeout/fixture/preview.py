"""Local preview for a directory of static files."""

from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


@contextmanager
def preview(root):
    """Yield a loopback URL for the lifetime of the context."""
    handler = partial(SimpleHTTPRequestHandler, directory=str(root))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.server_close()
