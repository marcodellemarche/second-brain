from __future__ import annotations

import ast
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from second_brain.reader import ReaderError, worker
from second_brain.reader.net import Download
from second_brain.reader.server import ReaderServer, run_in_process

READER_SOURCE = Path(__file__).resolve().parents[2] / "src" / "second_brain" / "reader"


class Recorder:
    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.jobs: list[tuple[dict[str, Any], bytes]] = []
        self.result = result or {"ok": True, "text": "hello", "truncated": False}
        self.release = threading.Event()
        self.release.set()

    def __call__(self, job: dict[str, Any], data: bytes) -> dict[str, Any]:
        self.jobs.append((job, data))
        self.release.wait(5)
        return self.result


@pytest.fixture
def reader() -> Iterator[tuple[str, Recorder]]:
    recorder = Recorder()
    server = ReaderServer(("127.0.0.1", 0), runner=recorder, jobs=1)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", recorder
    finally:
        server.shutdown()
        server.server_close()


def _post(url: str, body: bytes, content_type: str = "application/json") -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_fetch_hands_the_url_to_the_job(reader) -> None:
    base, recorder = reader
    status, answer = _post(f"{base}/fetch", json.dumps({"url": "https://example.com/a"}).encode())
    assert status == 200 and answer["text"] == "hello"
    assert recorder.jobs == [({"op": "fetch", "url": "https://example.com/a"}, b"")]


def test_extract_hands_the_name_and_the_bytes_to_the_job(reader) -> None:
    base, recorder = reader
    status, _ = _post(f"{base}/extract?name=notes.txt", b"some text", "application/octet-stream")
    assert status == 200
    assert recorder.jobs == [({"op": "extract", "name": "notes.txt"}, b"some text")]


def test_a_refusal_is_a_422_with_its_code(reader) -> None:
    base, recorder = reader
    recorder.result = ReaderError("blocked_address", "private").as_dict()
    status, answer = _post(f"{base}/fetch", json.dumps({"url": "http://10.0.0.1/"}).encode())
    assert status == 422
    assert answer == {"ok": False, "code": "blocked_address", "message": "private"}


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/fetch", b"not json"),
        ("/fetch", b'{"url": 3}'),
        ("/extract?name=../etc/passwd", b"x"),
        ("/extract", b"x"),
    ],
)
def test_a_malformed_request_never_reaches_a_job(reader, path: str, body: bytes) -> None:
    base, recorder = reader
    status, answer = _post(f"{base}{path}", body)
    assert status == 400 and answer["code"] == "bad_request"
    assert recorder.jobs == []


def test_an_unknown_path_is_404(reader) -> None:
    base, _ = reader
    assert _post(f"{base}/admin", b"{}")[0] == 404


def test_a_body_over_the_limit_is_refused(reader, monkeypatch: pytest.MonkeyPatch) -> None:
    base, recorder = reader
    monkeypatch.setattr("second_brain.reader.server.MAX_BYTES", 4)
    status, answer = _post(f"{base}/extract?name=a.txt", b"too long", "application/octet-stream")
    assert status == 413 and answer["code"] == "too_large"
    assert recorder.jobs == []


def test_a_second_job_while_the_slots_are_full_is_busy(reader) -> None:
    base, recorder = reader
    recorder.release.clear()
    first = threading.Thread(target=_post, args=(f"{base}/extract?name=a.txt", b"x", "text/plain"))
    first.start()
    while not recorder.jobs:
        threading.Event().wait(0.01)
    status, answer = _post(f"{base}/extract?name=b.txt", b"y", "text/plain")
    recorder.release.set()
    first.join()
    assert status == 503 and answer["code"] == "busy"


def test_a_job_runs_in_a_child_process_end_to_end() -> None:
    result = run_in_process({"op": "extract", "name": "notes.md"}, b"# Notes\n\nplain words")
    assert result == {
        "ok": True,
        "content_type": "text/plain",
        "title": "",
        "text": "# Notes\n\nplain words",
        "truncated": False,
    }


def test_a_child_that_runs_past_its_deadline_is_a_timeout() -> None:
    result = run_in_process({"op": "extract", "name": "a.txt"}, b"x", timeout=0.001)
    assert result["ok"] is False and result["code"] == "timeout"


def test_a_child_that_dies_is_a_failure_not_a_partial_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "second_brain.reader.server.subprocess.run",
        lambda *args, **kwargs: type(
            "Done", (), {"stdout": b'{"ok": true, "text": "half', "returncode": -9, "stderr": b""}
        )(),
    )
    result = run_in_process({"op": "extract", "name": "a.txt"}, b"x")
    assert result["ok"] is False and result["code"] == "failed"


def test_the_worker_turns_a_link_into_its_text() -> None:
    page = Download("https://example.com/x", "text/html", None, b"<title>T</title><p>Body</p>")
    result = worker.read_link("https://example.com/x", download=lambda url: page)
    assert result == {
        "ok": True,
        "final_url": "https://example.com/x",
        "content_type": "text/html",
        "title": "T",
        "text": "Body",
        "truncated": False,
    }


def test_the_worker_refuses_a_page_of_another_type() -> None:
    page = Download("https://example.com/x.png", "image/png", None, b"\x89PNG")
    with pytest.raises(ReaderError) as refused:
        worker.read_link("https://example.com/x.png", download=lambda url: page)
    assert refused.value.code == "unsupported_type"


@pytest.mark.parametrize("job", [None, {"op": "shell", "cmd": "id"}, {"op": "fetch"}])
def test_the_worker_refuses_a_job_it_does_not_know(job: Any) -> None:
    with pytest.raises(ReaderError) as refused:
        worker.run(job, b"")
    assert refused.value.code == "bad_request"


def test_the_reader_imports_only_the_standard_library_and_the_pdf_parser() -> None:
    """The reader image has its own package and pypdf, nothing else of the brain."""
    allowed = set(sys.stdlib_module_names) | {"pypdf", "second_brain"}
    for path in READER_SOURCE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                assert name.split(".")[0] in allowed, f"{path.name} imports {name}"
                if name.startswith("second_brain"):
                    assert name == "second_brain.reader" or name.startswith("second_brain.reader."), name


def _raw(port: int, payload: bytes, wait: float = 5.0) -> bytes:
    with socket.create_connection(("127.0.0.1", port), 5) as sock:
        sock.sendall(payload)
        sock.settimeout(wait)
        chunks = []
        try:
            while chunk := sock.recv(65536):
                chunks.append(chunk)
        except (TimeoutError, ConnectionResetError):
            pass
        return b"".join(chunks)


def _serve(**kwargs: Any) -> tuple[ReaderServer, Recorder]:
    recorder = Recorder()
    server = ReaderServer(("127.0.0.1", 0), runner=recorder, **kwargs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, recorder


def test_a_busy_reader_answers_before_reading_the_body() -> None:
    server, recorder = _serve(jobs=1)
    port = server.server_address[1]
    recorder.release.clear()
    first = threading.Thread(
        target=_post, args=(f"http://127.0.0.1:{port}/extract?name=a.txt", b"x", "text/plain")
    )
    first.start()
    while not recorder.jobs:
        threading.Event().wait(0.01)
    # A promised 15 MB that never comes: the answer must not wait for it.
    answer = _raw(
        port, b"POST /extract?name=b.txt HTTP/1.1\r\nHost: r\r\nContent-Length: 15000000\r\n\r\n", 3
    )
    recorder.release.set()
    first.join()
    server.shutdown()
    server.server_close()
    assert b" 503 " in answer.split(b"\r\n", 1)[0]


def test_connections_past_the_cap_are_closed_at_once() -> None:
    server, recorder = _serve(connections=1)
    port = server.server_address[1]
    idle = socket.create_connection(("127.0.0.1", port), 5)
    try:
        threading.Event().wait(0.2)
        assert _raw(port, b"POST /fetch HTTP/1.1\r\nHost: r\r\nContent-Length: 2\r\n\r\n{}", 3) == b""
    finally:
        idle.close()
        server.shutdown()
        server.server_close()
    assert recorder.jobs == []


def test_a_client_that_stops_sending_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    from second_brain.reader import server as server_module

    monkeypatch.setattr(server_module._Handler, "timeout", 0.3)
    server, recorder = _serve()
    port = server.server_address[1]
    started = time.monotonic()
    _raw(port, b"POST /extract?name=a.txt HTTP/1.1\r\nHost: r\r\nContent-Length: 100\r\n\r\nonly a bit", 5)
    elapsed = time.monotonic() - started
    server.shutdown()
    server.server_close()
    assert elapsed < 3
    assert recorder.jobs == []
