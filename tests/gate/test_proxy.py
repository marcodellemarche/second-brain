"""Model gate: fail closed on a missing or stale heartbeat, forward only /v1, replace the key, stream."""

from __future__ import annotations

import http.client
import http.server
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from second_brain.gate.proxy import (
    DEFAULT_MAX_AGE,
    MAX_BODY,
    ProxyConfig,
    ProxyConfigError,
    guard_alive,
    make_proxy_server,
    read_key,
)

REAL_KEY = "Bearer test-real-key-2f7c"
CLIENT_KEY = "Bearer client-key-should-be-dropped"


class FakeUpstream:
    """A local OpenAI-ish upstream that records what it received."""

    def __init__(self, handler=None) -> None:
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                if handler is not None:
                    handler(self)
                    return
                payload = json.dumps({"ok": True, "path": self.path}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                self.do_POST()

            def log_message(self, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _beat(path: Path, ts: float | None = None) -> Path:
    path.write_text(json.dumps({"ts": time.time() if ts is None else ts, "pid": 1}), encoding="utf-8")
    return path


class Gate:
    def __init__(self, upstream: str, heartbeat: Path) -> None:
        self.config = ProxyConfig(upstream=upstream, api_key=REAL_KEY, heartbeat=heartbeat)
        self.server = make_proxy_server(self.config, "127.0.0.1:0")
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()

    def connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)

    def post(
        self,
        path: str = "/v1/chat/completions",
        body: bytes = b'{"model": "x"}',
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        sent = {"Content-Type": "application/json", **(headers or {})}
        conn = self.connection()
        try:
            conn.request("POST", path, body=body, headers=sent)
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def upstream() -> Iterator[FakeUpstream]:
    server = FakeUpstream()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def heartbeat(tmp_path: Path) -> Path:
    return _beat(tmp_path / "heartbeat.json")


@pytest.fixture
def gate(upstream: FakeUpstream, heartbeat: Path) -> Iterator[Gate]:
    server = Gate(upstream.url, heartbeat)
    try:
        yield server
    finally:
        server.close()


def _post_through(
    upstream: FakeUpstream, heartbeat: Path, path: str = "/v1/chat/completions"
) -> tuple[int, bytes]:
    server = Gate(upstream.url, heartbeat)
    try:
        return server.post(path=path)
    finally:
        server.close()


def test_a_missing_heartbeat_returns_503_without_calling_upstream(
    upstream: FakeUpstream, tmp_path: Path
) -> None:
    status, body = _post_through(upstream, tmp_path / "heartbeat.json")
    assert status == 503
    assert json.loads(body) == {"error": "guard not loaded"}
    assert upstream.requests == []


def test_a_stale_heartbeat_returns_503_without_calling_upstream(
    upstream: FakeUpstream, tmp_path: Path
) -> None:
    heartbeat = _beat(tmp_path / "heartbeat.json", time.time() - DEFAULT_MAX_AGE - 5)
    status, body = _post_through(upstream, heartbeat)
    assert status == 503
    assert json.loads(body) == {"error": "guard not loaded"}
    assert upstream.requests == []


def test_a_corrupt_heartbeat_returns_503(upstream: FakeUpstream, tmp_path: Path) -> None:
    heartbeat = tmp_path / "heartbeat.json"
    heartbeat.write_text("{not json", encoding="utf-8")
    status, _ = _post_through(upstream, heartbeat)
    assert status == 503
    assert upstream.requests == []


def test_a_heartbeat_that_cannot_be_read_returns_503(upstream: FakeUpstream, tmp_path: Path) -> None:
    status, _ = _post_through(upstream, tmp_path)
    assert status == 503
    assert upstream.requests == []


def test_a_heartbeat_that_goes_stale_closes_the_gate(upstream: FakeUpstream, heartbeat: Path) -> None:
    server = Gate(upstream.url, heartbeat)
    try:
        assert server.post()[0] == 200
        _beat(heartbeat, time.time() - DEFAULT_MAX_AGE - 5)
        assert server.post()[0] == 503
    finally:
        server.close()
    assert len(upstream.requests) == 1


def test_guard_alive_on_a_fresh_heartbeat(tmp_path: Path) -> None:
    heartbeat = _beat(tmp_path / "heartbeat.json", 1000.0)
    assert guard_alive(heartbeat, 45.0, 1010.0) == (True, "heartbeat 10s old")


@pytest.mark.parametrize(
    ("content", "now", "reason"),
    [
        (None, 1010.0, "no heartbeat"),
        ("{not json", 1010.0, "no heartbeat"),
        (json.dumps({"pid": 1}), 1010.0, "heartbeat without a timestamp"),
        (json.dumps({"ts": True}), 1010.0, "heartbeat without a timestamp"),
        (json.dumps({"ts": 1000.0}), 1050.0, "heartbeat stale (50s)"),
        (json.dumps({"ts": 5000.0}), 1000.0, "heartbeat timestamp in the future (4000s)"),
    ],
)
def test_guard_alive_says_why_not(tmp_path: Path, content: str | None, now: float, reason: str) -> None:
    heartbeat = tmp_path / "heartbeat.json"
    if content is not None:
        heartbeat.write_text(content, encoding="utf-8")
    assert guard_alive(heartbeat, 45.0, now) == (False, reason)


def test_forward_replaces_the_client_key(gate: Gate, upstream: FakeUpstream) -> None:
    status, body = gate.post(headers={"Authorization": CLIENT_KEY})
    assert status == 200
    assert json.loads(body)["ok"] is True
    assert len(upstream.requests) == 1
    sent = upstream.requests[0]
    assert sent["headers"]["authorization"] == REAL_KEY
    assert sent["path"] == "/v1/chat/completions"
    assert sent["body"] == b'{"model": "x"}'
    assert "client-key-should-be-dropped" not in str(sent["headers"])


def test_forward_without_client_key_still_adds_the_real_one(gate: Gate, upstream: FakeUpstream) -> None:
    gate.post()
    assert upstream.requests[0]["headers"]["authorization"] == REAL_KEY


def test_chunked_request_body_is_forwarded(gate: Gate, upstream: FakeUpstream) -> None:
    conn = gate.connection()
    try:
        conn.putrequest("POST", "/v1/chat/completions")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        for part in (b'{"model":', b' "x"}'):
            conn.send(f"{len(part):x}\r\n".encode() + part + b"\r\n")
        conn.send(b"0\r\n\r\n")
        response = conn.getresponse()
        status = response.status
        response.read()
    finally:
        conn.close()
    assert status == 200
    assert upstream.requests[0]["body"] == b'{"model": "x"}'


def test_oversized_body_is_refused(gate: Gate, upstream: FakeUpstream) -> None:
    status, body = gate.post(headers={"Content-Length": str(MAX_BODY + 1)})
    assert status == 400
    assert json.loads(body) == {"error": "unsupported request body framing"}
    assert upstream.requests == []


def test_non_v1_path_is_404(gate: Gate, upstream: FakeUpstream) -> None:
    status, body = gate.post(path="/admin/containers")
    assert status == 404
    assert json.loads(body) == {"error": "not found"}
    assert upstream.requests == []


def test_non_v1_path_is_404_even_when_the_guard_is_down(upstream: FakeUpstream, tmp_path: Path) -> None:
    status, _ = _post_through(upstream, tmp_path / "heartbeat.json", path="/admin")
    assert status == 404
    assert upstream.requests == []


def test_path_lookalike_is_404(gate: Gate, upstream: FakeUpstream) -> None:
    status, _ = gate.post(path="/v1secret")
    assert status == 404
    assert upstream.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "/v1/../../admin/containers",
        "/v1/%2e%2e/admin",
        "/v1/%2E%2E%2Fadmin",
        "/v1/..\\admin",
        "/",
        "/admin",
    ],
)
def test_path_traversal_is_404(gate: Gate, upstream: FakeUpstream, path: str) -> None:
    status, _ = gate.post(path=path)
    assert status == 404
    assert upstream.requests == []


def test_query_string_is_forwarded(gate: Gate, upstream: FakeUpstream) -> None:
    status, _ = gate.post(path="/v1/models?limit=1")
    assert status == 200
    assert upstream.requests[0]["path"] == "/v1/models?limit=1"


def test_upstream_base_path_is_kept(heartbeat: Path) -> None:
    upstream = FakeUpstream()
    config = ProxyConfig(upstream=f"{upstream.url}/api/", api_key=REAL_KEY, heartbeat=heartbeat)
    server = make_proxy_server(config, "127.0.0.1:0")
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        conn.request("POST", "/v1/chat/completions", body=b"{}")
        response = conn.getresponse()
        response.read()
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        upstream.close()
    assert upstream.requests[0]["path"] == "/api/v1/chat/completions"


def test_streaming_chunks_arrive_in_order(heartbeat: Path) -> None:
    written: list[bytes] = []
    chunks = [f"data: chunk-{index}\n\n".encode() for index in range(5)]

    def stream(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        for chunk in chunks:
            handler.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            handler.wfile.flush()
            written.append(chunk)
            time.sleep(0.05)
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()

    upstream = FakeUpstream(stream)
    gate = Gate(upstream.url, heartbeat)
    received: list[bytes] = []
    seen_before_upstream_finished = None
    try:
        conn = gate.connection()
        conn.request("POST", "/v1/chat/completions", body=b"{}")
        response = conn.getresponse()
        assert response.status == 200
        while True:
            line = response.readline()
            if not line:
                break
            received.append(line)
            if line.startswith(b"data:") and seen_before_upstream_finished is None:
                seen_before_upstream_finished = len(written)
        conn.close()
    finally:
        gate.close()
        upstream.close()
    assert b"".join(received) == b"".join(chunks)
    data_lines = [line for line in received if line.startswith(b"data:")]
    assert data_lines == [chunk.removesuffix(b"\n") for chunk in chunks]
    # The first event reached the client while the upstream was still producing: no buffering.
    assert seen_before_upstream_finished is not None
    assert seen_before_upstream_finished < len(chunks)


def test_upstream_failure_is_502(heartbeat: Path) -> None:
    server = Gate("http://127.0.0.1:1", heartbeat)
    try:
        status, body = server.post()
    finally:
        server.close()
    assert status == 502
    assert json.loads(body) == {"error": "upstream unavailable"}


def test_config_from_env(tmp_path: Path, upstream: FakeUpstream) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("sk-test-abc\n", encoding="utf-8")
    config = ProxyConfig.from_env(
        {
            "GATE_UPSTREAM": upstream.url,
            "GATE_API_KEY_FILE": str(key_file),
            "GATE_HEARTBEAT": "/guard/heartbeat.json",
        }
    )
    assert config.api_key == "Bearer sk-test-abc"
    assert config.listen == "0.0.0.0:8080"
    assert config.heartbeat == Path("/guard/heartbeat.json")
    assert config.max_age == DEFAULT_MAX_AGE


def test_config_requires_the_heartbeat(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("sk-test-abc", encoding="utf-8")
    with pytest.raises(ProxyConfigError, match="GATE_HEARTBEAT"):
        ProxyConfig.from_env({"GATE_UPSTREAM": "http://127.0.0.1:1", "GATE_API_KEY_FILE": str(key_file)})


@pytest.mark.parametrize("raw", ["soon", "0", "-5", "nan"])
def test_config_rejects_a_bad_max_age(tmp_path: Path, raw: str) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("sk-test-abc", encoding="utf-8")
    with pytest.raises(ProxyConfigError, match="GATE_MAX_AGE"):
        ProxyConfig.from_env(
            {
                "GATE_UPSTREAM": "http://127.0.0.1:1",
                "GATE_API_KEY_FILE": str(key_file),
                "GATE_HEARTBEAT": "/guard/heartbeat.json",
                "GATE_MAX_AGE": raw,
            }
        )


def test_config_requires_every_variable() -> None:
    with pytest.raises(ProxyConfigError, match="GATE_UPSTREAM"):
        ProxyConfig.from_env({})


def test_config_rejects_bad_upstream(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("sk-test-abc", encoding="utf-8")
    with pytest.raises(ProxyConfigError):
        ProxyConfig.from_env(
            {
                "GATE_UPSTREAM": "ftp://model",
                "GATE_API_KEY_FILE": str(key_file),
                "GATE_HEARTBEAT": "/guard/heartbeat.json",
            }
        )


def test_config_rejects_empty_key_file(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("  \n", encoding="utf-8")
    with pytest.raises(ProxyConfigError, match="empty"):
        ProxyConfig.from_env(
            {
                "GATE_UPSTREAM": "http://127.0.0.1:1",
                "GATE_API_KEY_FILE": str(key_file),
                "GATE_HEARTBEAT": "/guard/heartbeat.json",
            }
        )


def test_read_key_keeps_an_explicit_scheme(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("bearer sk-test-abc", encoding="utf-8")
    assert read_key(key_file) == "bearer sk-test-abc"


def test_the_key_never_appears_in_errors(gate: Gate, upstream: FakeUpstream) -> None:
    status, body = gate.post(path="/nope")
    assert status == 404
    assert b"test-real-key" not in body
