"""A server that stands in front of a git host: it passes requests on, sends
them to another address, or asks for a login on the later request only."""

from __future__ import annotations

import base64
import http.client
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def basic_password(header: str) -> str:
    """The password of a `Basic` authorization header."""
    return base64.b64decode(header.partition(" ")[2]).decode().partition(":")[2]


class FrontServer:
    """A server in front of the git host. *redirect* (request handler) returns
    an address to send the request on to, or None; anything else is passed to
    *backend*. With *open_reads*, a read needs no login and a POST is asked for
    one; the read is passed on under *read_password*."""

    def __init__(
        self, backend: str, redirect=None, *, open_reads: bool = False, read_password: str = ""
    ) -> None:
        self.passwords: list[str] = []
        self.open_reads = open_reads
        front = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                front.note(self.headers.get("Authorization"))
                if front.open_reads and self.command == "POST":
                    return self._reply(401, [("WWW-Authenticate", 'Basic realm="x"')])
                target = redirect(self) if redirect else None
                if target:
                    return self._reply(302, [("Location", target)])
                headers = {k: v for k, v in self.headers.items() if k.lower() != "host"}
                if front.open_reads:
                    login = base64.b64encode(f"user:{read_password}".encode()).decode()
                    headers["Authorization"] = f"Basic {login}"
                upstream = http.client.HTTPConnection(backend, timeout=10)
                upstream.request(self.command, self.path, body=body or None, headers=headers)
                answer = upstream.getresponse()
                passed = [
                    (k, v) for k, v in answer.getheaders()
                    if k.lower() not in ("content-length", "transfer-encoding", "connection")
                ]
                self._reply(answer.status, passed, answer.read())

            def _reply(self, status: int, headers, payload: bytes = b"") -> None:
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _answer

            def log_message(self, *args) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.authority = f"127.0.0.1:{self.port}"

    def note(self, header: str | None) -> None:
        if header:
            self.passwords.append(basic_password(header))

    def __enter__(self) -> "FrontServer":
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
