"""One reader job, in a process of its own.

The server starts this module for every request and kills it at the deadline, so a document that
sends a parser into a loop or a server that drips one byte a second costs one process, not the
service. Memory and CPU are capped before any input is read. The job is one JSON line on stdin,
followed by the file for `extract`; the answer is one JSON object on stdout.
"""

from __future__ import annotations

import json
import resource
import sys
from collections.abc import Callable
from typing import Any

from second_brain.reader import MAX_BYTES, ReaderError
from second_brain.reader.extract import TYPE_OF_KIND, extract, kind_of_name, kind_of_type
from second_brain.reader.net import Blocklist, Download, fetch

MEMORY_LIMIT = 512 * 1024 * 1024
CPU_SECONDS = 60
MAX_JOB_LINE = 8192


def read_link(url: str, download: Callable[[str], Download] | None = None) -> dict[str, Any]:
    if download is None:
        blocklist = Blocklist.from_env()
        page = fetch(url, blocklist=blocklist)
    else:
        page = download(url)
    extracted = extract(page.body, kind_of_type(page.content_type), page.charset)
    return {
        "ok": True,
        "final_url": page.final_url,
        "content_type": page.content_type,
        "title": extracted.title,
        "text": extracted.text,
        "truncated": extracted.truncated,
    }


def read_file(name: str, data: bytes) -> dict[str, Any]:
    if len(data) > MAX_BYTES:
        raise ReaderError("too_large", f"the file is larger than {MAX_BYTES} bytes")
    kind = kind_of_name(name)
    extracted = extract(data, kind)
    return {
        "ok": True,
        "content_type": TYPE_OF_KIND[kind],
        "title": extracted.title,
        "text": extracted.text,
        "truncated": extracted.truncated,
    }


def run(job: Any, data: bytes) -> dict[str, Any]:
    if not isinstance(job, dict):
        raise ReaderError("bad_request", "the job is not an object")
    if job.get("op") == "fetch" and isinstance(job.get("url"), str):
        return read_link(job["url"])
    if job.get("op") == "extract" and isinstance(job.get("name"), str):
        return read_file(job["name"], data)
    raise ReaderError("bad_request", "the job names no known operation")


def main() -> int:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    stdin = sys.stdin.buffer
    try:
        job = json.loads(stdin.readline(MAX_JOB_LINE))
        result = run(job, stdin.read(MAX_BYTES + 1))
    except ReaderError as exc:
        result = exc.as_dict()
    except ValueError:
        result = ReaderError("bad_request", "the job is not JSON").as_dict()
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
