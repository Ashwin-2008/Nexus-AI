"""Tiny HTTP site with ETag support for incremental-crawl tests."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    pages = {}
    version = "v1"

    def do_GET(self):  # noqa: N802
        body = self.pages.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        etag = f'"{_Handler.version}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", "Mon, 01 Jan 2024 00:00:00 GMT")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        return


class WebsiteServer:
    def __init__(self):
        self.pages = {
            "/": "<html><head><title>Docs</title></head><body><p>Version one content for the crawler.</p></body></html>"
        }
        self.port = 0
        _Handler.pages = self.pages
        _Handler.version = "v1"

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    @contextmanager
    def running(self):
        _Handler.pages = self.pages
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def bump(self):
        _Handler.version = "v2"
        self.pages["/"] = (
            "<html><head><title>Docs</title></head><body><p>Version two content after the edit.</p></body></html>"
        )
