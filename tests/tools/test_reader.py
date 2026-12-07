from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from second_brain.core.types import Autonomy, Effect
from second_brain.tools.export import export_guard_classes
from second_brain.tools.reader import (
    ReadDocumentParams,
    ReaderConfig,
    ReadLinkParams,
    reader_tools,
)
from second_brain.tools.registry import Registry
from second_brain.tools.vault import Provenance

PROVENANCE = Provenance(requested_by="owner-1", reason="", source_integrity="trusted", session="s1")


class FakeReader:
    def __init__(self, status: int = 200, answer: Any = None) -> None:
        self.calls: list[tuple[str, bytes, str]] = []
        self.status = status
        self.answer = (
            answer if answer is not None else {"ok": True, "title": "T", "text": "body", "truncated": False}
        )

    def __call__(self, url: str, body: bytes, content_type: str, timeout: float) -> tuple[int, bytes]:
        self.calls.append((url, body, content_type))
        raw = self.answer if isinstance(self.answer, bytes) else json.dumps(self.answer).encode()
        return self.status, raw


def _tools(tmp_path: Path, fake: FakeReader) -> dict[str, Any]:
    config = ReaderConfig(attachment_dirs=(tmp_path / "inbox", tmp_path / "media"))
    return {tool.spec.name: tool for tool in reader_tools(config, post=fake)}


def test_read_link_posts_the_url_and_returns_the_text(tmp_path: Path) -> None:
    fake = FakeReader(
        answer={
            "ok": True,
            "final_url": "https://example.com/b",
            "content_type": "text/html",
            "title": "T",
            "text": "body",
            "truncated": False,
            "extra": "dropped",
        }
    )
    result = _tools(tmp_path, fake)["read_link"].handler(
        ReadLinkParams(url="https://example.com/a"), PROVENANCE
    )
    assert result == {
        "final_url": "https://example.com/b",
        "content_type": "text/html",
        "title": "T",
        "text": "body",
        "truncated": False,
    }
    assert fake.calls == [
        ("http://reader:8790/fetch", b'{"url": "https://example.com/a"}', "application/json")
    ]


def test_a_reader_refusal_is_an_error_with_its_code(tmp_path: Path) -> None:
    fake = FakeReader(422, {"ok": False, "code": "blocked_address", "message": "10.0.0.1 is private"})
    result = _tools(tmp_path, fake)["read_link"].handler(ReadLinkParams(url="http://10.0.0.1/"), PROVENANCE)
    assert result == {"error": "10.0.0.1 is private", "code": "blocked_address"}


@pytest.mark.parametrize("answer", [b"<html>proxy error</html>", {"text": "no ok flag"}, [1, 2]])
def test_an_answer_that_is_not_the_reader_s_is_bad_response(tmp_path: Path, answer: Any) -> None:
    result = _tools(tmp_path, FakeReader(200, answer))["read_link"].handler(
        ReadLinkParams(url="https://example.com/"), PROVENANCE
    )
    assert result["code"] == "bad_response"


def test_an_unreachable_reader_is_an_error(tmp_path: Path) -> None:
    def down(url: str, body: bytes, content_type: str, timeout: float) -> tuple[int, bytes]:
        raise ConnectionRefusedError("refused")

    tools = {tool.spec.name: tool for tool in reader_tools(ReaderConfig(), post=down)}
    result = tools["read_link"].handler(ReadLinkParams(url="https://example.com/"), PROVENANCE)
    assert result["code"] == "unreachable"


@pytest.mark.parametrize(
    "url", ["ftp://example.com/x", "javascript:alert(1)", "https://example.com/a b", "example.com"]
)
def test_read_link_takes_one_http_link(url: str) -> None:
    with pytest.raises(ValidationError):
        ReadLinkParams(url=url)


def test_read_document_sends_the_staged_attachment(tmp_path: Path) -> None:
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "doc_1 Report.pdf").write_bytes(b"%PDF-1.4 ...")
    fake = FakeReader()
    result = _tools(tmp_path, fake)["read_document"].handler(
        ReadDocumentParams(source="doc_1 Report.pdf"), PROVENANCE
    )
    assert result["text"] == "body"
    assert fake.calls == [
        ("http://reader:8790/extract?name=doc_1%20Report.pdf", b"%PDF-1.4 ...", "application/octet-stream")
    ]


def test_read_document_finds_a_file_in_the_media_folder_too(tmp_path: Path) -> None:
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "book.epub").write_bytes(b"PK\x03\x04")
    assert "text" in _tools(tmp_path, FakeReader())["read_document"].handler(
        ReadDocumentParams(source="book.epub"), PROVENANCE
    )


def test_a_missing_attachment_is_not_found(tmp_path: Path) -> None:
    fake = FakeReader()
    result = _tools(tmp_path, fake)["read_document"].handler(
        ReadDocumentParams(source="nope.pdf"), PROVENANCE
    )
    assert result["code"] == "not_found"
    assert fake.calls == []


def test_a_link_out_of_the_attachment_folder_is_not_followed(tmp_path: Path) -> None:
    (tmp_path / "inbox").mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("token", encoding="utf-8")
    (tmp_path / "inbox" / "innocent.txt").symlink_to(secret)
    fake = FakeReader()
    result = _tools(tmp_path, fake)["read_document"].handler(
        ReadDocumentParams(source="innocent.txt"), PROVENANCE
    )
    assert result["code"] == "not_found"
    assert fake.calls == []


def test_a_document_over_the_limit_is_not_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("second_brain.tools.reader.MAX_FILE_BYTES", 4)
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "big.txt").write_bytes(b"too big")
    fake = FakeReader()
    result = _tools(tmp_path, fake)["read_document"].handler(ReadDocumentParams(source="big.txt"), PROVENANCE)
    assert result["code"] == "too_large"
    assert fake.calls == []


@pytest.mark.parametrize("source", ["../etc/passwd", "a/b.pdf", "..", "a\\b.pdf"])
def test_read_document_takes_a_bare_file_name(source: str) -> None:
    with pytest.raises(ValidationError):
        ReadDocumentParams(source=source)


def test_the_reader_url_is_plain_http_on_its_own_network() -> None:
    with pytest.raises(ValidationError):
        ReaderConfig(url="https://reader.example.com")


def test_the_specs_say_what_the_guard_needs_to_know(tmp_path: Path) -> None:
    registry = Registry()
    for tool in reader_tools(ReaderConfig(), post=FakeReader()):
        registry.add(tool)
    exported = export_guard_classes(registry)
    assert exported["read_link"] == {
        "effect": "external",
        "autonomy": "auto",
        "taints_untrusted": True,
        "taints_private": False,
        "user_urls_only": True,
    }
    assert exported["read_document"] == {
        "effect": "read",
        "autonomy": "auto",
        "taints_untrusted": True,
        "taints_private": False,
        "attachment": True,
    }
    link = registry.get("read_link").spec
    assert (link.effect, link.autonomy, link.hosts) == (Effect.EXTERNAL, Autonomy.AUTO, ())
