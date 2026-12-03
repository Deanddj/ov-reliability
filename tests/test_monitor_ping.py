import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ov_reliability.monitor.ping import HttpError, Pinger, fetch


class Server(ThreadingHTTPServer):
    status = 200

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests: list[tuple[str, str, bytes]] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    server: Server

    def answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append((self.command, self.path, body))
        self.send_response(self.server.status)
        self.end_headers()

    def do_GET(self) -> None:
        self.answer()

    def do_POST(self) -> None:
        self.answer()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[Server]:
    with Server() as running:
        threading.Thread(target=running.serve_forever).start()
        yield running
        running.shutdown()


def test_reports(server: Server) -> None:
    pinger = Pinger(server.url, "key", 5)
    pinger.report("disk", None)
    pinger.report("days", "not computed: htm 2026-12-02")
    assert server.requests == [
        ("POST", "/key/disk", b"ok"),
        ("POST", "/key/days/fail", b"not computed: htm 2026-12-02"),
    ]


def test_fetch(server: Server) -> None:
    fetch(server.url + "/page", 5)
    assert server.requests == [("GET", "/page", b"")]


@pytest.mark.parametrize("status", [404, 500])
def test_failure_does_not_name_the_key(server: Server, status: int) -> None:
    server.status = status
    with pytest.raises(HttpError) as caught:
        Pinger(server.url, "secret", 5).report("disk", None)
    assert str(status) in str(caught.value)
    assert "secret" not in str(caught.value)


def test_unreachable() -> None:
    with pytest.raises(HttpError):
        fetch("http://127.0.0.1:1/", 1)
