"""
The readiness probe asks Traefik for a new subdomain before spawn() returns.
Its answers come from challenge containers, so these tests use real local
HTTP servers, including hostile ones (redirects to internal addresses,
connections that never answer). No Docker needed.
"""
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import swarm_manager.manager as manager


class Server:
    """Local HTTP server whose answer is set per test, recording each request."""

    def __init__(self, respond):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append({"path": self.path, "host": self.headers.get("Host")})
                status, body, headers = respond(len(outer.requests))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def serve(monkeypatch):
    servers = []

    def start(respond, point_probe_here=True):
        server = Server(respond)
        servers.append(server)
        if point_probe_here:
            monkeypatch.setattr(manager, "TRAEFIK_INTERNAL_URL", server.url)
        return server

    yield start
    for server in servers:
        server.close()


TRAEFIK_404 = (404, b"404 page not found\n", {"Content-Type": "text/plain; charset=utf-8"})


def test_traefik_no_route_404_is_not_ready(serve):
    serve(lambda n: TRAEFIK_404)
    assert manager._probe_route("abc.espark.tn") == "no route yet (Traefik 404)"


@pytest.mark.parametrize("status", [502, 503, 504])
def test_backend_not_answering_is_not_ready(serve, status):
    serve(lambda n: (status, b"Bad Gateway", {}))
    assert manager._probe_route("abc.espark.tn") == f"HTTP {status}"


@pytest.mark.parametrize("status,body", [
    (200, b"hello"),
    (404, b"<h1>Not Found</h1>"),  # the app's own 404, not Traefik's
    (500, b"app crashed"),
    (401, b""),
])
def test_any_app_answer_is_ready(serve, status, body):
    serve(lambda n: (status, body, {}))
    assert manager._probe_route("abc.espark.tn") is None


def test_probe_sends_the_subdomain_as_host(serve):
    server = serve(lambda n: (200, b"ok", {}))
    manager._probe_route("a1b2c3d4e5f6a7b8.espark.tn")
    assert server.requests == [{"path": "/", "host": "a1b2c3d4e5f6a7b8.espark.tn"}]


def test_redirect_to_internal_address_is_not_followed(serve):
    internal = serve(lambda n: (200, b"secret", {}), point_probe_here=False)
    serve(lambda n: (302, b"", {"Location": internal.url + "/latest/meta-data/"}))

    assert manager._probe_route("abc.espark.tn") is None
    assert internal.requests == []


def test_huge_404_body_is_not_read(serve):
    serve(lambda n: (404, b"x" * (5 * 1024 * 1024), {}))
    started = time.monotonic()
    assert manager._probe_route("abc.espark.tn") is None
    assert time.monotonic() - started < 1


def test_connection_that_never_answers_times_out(monkeypatch):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)  # accepts at the TCP level, never sends a byte
    monkeypatch.setattr(manager, "TRAEFIK_INTERNAL_URL", f"http://127.0.0.1:{listener.getsockname()[1]}")
    monkeypatch.setattr(manager, "ROUTE_PROBE_REQUEST_TIMEOUT", 0.3)
    try:
        started = time.monotonic()
        reason = manager._probe_route("abc.espark.tn")
        assert time.monotonic() - started < 2
        assert "timed out" in reason.lower()
    finally:
        listener.close()


def test_unreachable_traefik_is_not_ready(monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    monkeypatch.setattr(manager, "TRAEFIK_INTERNAL_URL", f"http://127.0.0.1:{free_port}")
    assert "Error" in manager._probe_route("abc.espark.tn")


def test_wait_returns_once_route_is_live(serve, monkeypatch):
    # Traefik's 404 twice, then the app answers.
    server = serve(lambda n: TRAEFIK_404 if n <= 2 else (200, b"ok", {}))
    monkeypatch.setattr(manager.time, "sleep", lambda _: None)

    manager._wait_until_routed("chal-1-team-1", "abc.espark.tn", timeout=5)

    assert len(server.requests) == 3


def test_wait_timeout_logs_and_returns_without_raising(serve, monkeypatch, caplog):
    serve(lambda n: TRAEFIK_404)
    clock = iter([0, 0, 0.5, 2])
    monkeypatch.setattr(manager.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(manager.time, "sleep", lambda _: None)

    manager._wait_until_routed("chal-1-team-1", "abc.espark.tn", timeout=1)

    assert "Returning the link anyway" in caplog.text
    assert "no route yet (Traefik 404)" in caplog.text
