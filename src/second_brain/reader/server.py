"""The reader's HTTP API, for brain_tools only.

    POST /fetch            {"url": "..."}            -> {ok, final_url, content_type, title, text, truncated}
    POST /extract?name=x   the file's bytes          -> {ok, content_type, title, text, truncated}

A refusal is `{"ok": false, "code", "message"}` with status 422, or 400, 413 and 503 for a request
the server will not take. Every job runs in a child process with a deadline (see `worker`), and at
most a few run at once. There is no authentication: the reader holds nothing, and its only network
neighbour is brain_tools.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from second_brain.reader import MAX_BYTES, ReaderError
from second_brain.reader.net import Blocklist

log = logging.getLogger("reader")

LISTEN_ENV = "READER_LISTEN"
DEFAULT_LISTEN = "0.0.0.0:8790"
JOB_TIMEOUT = 45.0
MAX_JOBS = 2
# Connections beyond these are closed at once, so a client that opens many cannot pile up threads.
MAX_CONNECTIONS = 8
# A client that stops sending in the middle of a request is dropped after this many seconds.
SOCKET_TIMEOUT = 20.0
MAX_FETCH_BODY = 8192
MAX_NAME_CHARS = 255

Runner = Callable[[dict[str, Any], bytes], dict[str, Any]]


def run_in_process(job: dict[str, Any], data: bytes, timeout: float = JOB_TIMEOUT) -> dict[str, Any]:
    """Run one job in a fresh interpreter; a timeout, a crash or garbage output is an error."""
    payload = json.dumps(job).encode() + b"\n" + data
    try:
        done = subprocess.run(
            [sys.executable, "-m", "second_brain.reader.worker"],
            input=payload,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ReaderError("timeout", f"reading took longer than {int(timeout)} seconds").as_dict()
    try:
        result = json.loads(done.stdout)
    except ValueError:
        log.warning(
            "reader worker exited %s: %s", done.returncode, done.stderr[-500:].decode(errors="replace")
        )
        return ReaderError("failed", "the reader stopped before it finished (out of memory or CPU)").as_dict()
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        return ReaderError("failed", "the reader gave an answer it should not give").as_dict()
    return result


class ReaderServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        runner: Runner = run_in_process,
        jobs: int = MAX_JOBS,
        connections: int = MAX_CONNECTIONS,
    ) -> None:
        super().__init__(address, _Handler)
        self.runner = runner
        self.slots = threading.BoundedSemaphore(jobs)
        self.connections = threading.BoundedSemaphore(connections)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


class _Handler(BaseHTTPRequestHandler):
    server: ReaderServer
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT

    def do_POST(self) -> None:  # noqa: N802 - the name http.server dispatches on
        parts = urllib.parse.urlsplit(self.path)
        if parts.path not in ("/fetch", "/extract"):
            self._send(404, ReaderError("not_found", "only /fetch and /extract exist").as_dict())
            return
        # The slot is taken before the body is read: a busy reader never buffers another 15 MB.
        if not self.server.slots.acquire(blocking=False):
            self._send(503, ReaderError("busy", "the reader is busy, try again in a minute").as_dict())
            return
        try:
            try:
                if parts.path == "/fetch":
                    job, data = self._fetch_job(), b""
                else:
                    job = self._extract_job(parts.query)
                    data = self._body(MAX_BYTES)
            except _Refused as refused:
                self._send(refused.status, refused.error.as_dict())
                return
            except TimeoutError:
                self.close_connection = True
                return
            result = self.server.runner(job, data)
        finally:
            self.server.slots.release()
        log.info("%s %s", parts.path, "ok" if result.get("ok") else result.get("code"))
        self._send(200 if result.get("ok") else 422, result)

    def do_GET(self) -> None:  # noqa: N802
        self._send(405, ReaderError("bad_request", "use POST").as_dict())

    def _fetch_job(self) -> dict[str, Any]:
        try:
            request = json.loads(self._body(MAX_FETCH_BODY))
        except ValueError:
            raise _Refused(400, "bad_request", "the body is not JSON") from None
        url = request.get("url") if isinstance(request, dict) else None
        if not isinstance(url, str) or not url:
            raise _Refused(400, "bad_request", "the body needs a url")
        return {"op": "fetch", "url": url}

    def _extract_job(self, query: str) -> dict[str, Any]:
        names = urllib.parse.parse_qs(query).get("name", [])
        name = names[0] if len(names) == 1 else ""
        if not name or len(name) > MAX_NAME_CHARS or "/" in name or "\\" in name:
            raise _Refused(400, "bad_request", "name must be one file name")
        return {"op": "extract", "name": name}

    def _body(self, limit: int) -> bytes:
        length = self.headers.get("Content-Length", "")
        if not length.isdigit():
            raise _Refused(411, "bad_request", "the request needs a Content-Length")
        if int(length) > limit:
            raise _Refused(413, "too_large", f"the body is larger than {limit} bytes")
        return self.rfile.read(int(length))

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class signature
        return


class _Refused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = ReaderError(code, message)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    # A typo in the list must stop the reader, not leave an address open.
    Blocklist.from_env()
    host, _, port = os.environ.get(LISTEN_ENV, DEFAULT_LISTEN).rpartition(":")
    server = ReaderServer((host, int(port)))
    log.info("reader listening on %s:%s", host, port)
    server.serve_forever()


if __name__ == "__main__":
    main()
