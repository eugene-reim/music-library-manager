import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from backend.healthcheck import check_health, main


def _handler_for(status: int):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/api/v1/health":
                self.send_response(404)
            else:
                self.send_response(status)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    return Handler


@contextmanager
def _server(status: int):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(status))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}/api/v1/health"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _unused_local_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/api/v1/health"


def test_check_health_accepts_successful_response():
    with _server(200) as url:
        assert check_health(url) is True


def test_check_health_rejects_error_status():
    with _server(503) as url:
        assert check_health(url) is False


def test_check_health_rejects_unreachable_url():
    assert check_health(_unused_local_url(), timeout=0.5) is False


def test_main_uses_configured_url(monkeypatch):
    with _server(200) as url:
        monkeypatch.setenv("MLM_HEALTHCHECK_URL", url)
        assert main() == 0


def test_main_returns_failure_for_unhealthy_endpoint(monkeypatch):
    with _server(503) as url:
        monkeypatch.setenv("MLM_HEALTHCHECK_URL", url)
        assert main() == 1
