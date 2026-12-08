from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from second_brain.core.types import Autonomy, Effect
from second_brain.tools import reader as reader_module
from second_brain.tools.export import export_guard_classes
from second_brain.tools.reader import (
    MAX_RESPONSE_BYTES,
    MAX_RETURNED_CHARS,
    RawCopy,
    ReadDocumentParams,
    ReaderConfig,
    ReadLinkParams,
    reader_tools,
    slug,
)
from second_brain.tools.registry import Registry
from second_brain.tools.vault import Provenance, Vault, VaultConfig

PROVENANCE = Provenance(requested_by="owner-1", reason="", source_integrity="trusted", session="s1")
SCHEMA = Path(__file__).resolve().parents[2] / "templates" / "vault" / "en"
TODAY = date(2026, 12, 7)


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    root = tmp_path / "vault"
    for path in sorted(SCHEMA.rglob("*")):
        if path.is_file():
            target = root / path.relative_to(SCHEMA)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    git = ["git", "-C", str(root)]
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [*git, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "scaffold"],
        check=True,
        capture_output=True,
    )
    return Vault(VaultConfig(root=root))


def _note(vault: Vault, path: str) -> tuple[dict[str, Any], str]:
    content, _ = vault.read(path)
    _, header, body = content.split("---\n", 2)
    return yaml.safe_load(header), body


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


def _tools(tmp_path: Path, fake: FakeReader, vault: Vault) -> dict[str, Any]:
    config = ReaderConfig(attachment_dirs=(tmp_path / "inbox", tmp_path / "media"))
    raw = RawCopy(vault, "UTC", today=lambda: TODAY)
    return {tool.spec.name: tool for tool in reader_tools(config, vault, post=fake, raw=raw)}


def test_read_link_keeps_the_full_text_in_raw_and_returns_its_path(tmp_path: Path, vault: Vault) -> None:
    fake = FakeReader(
        answer={
            "ok": True,
            "final_url": "https://example.com/b",
            "content_type": "text/html",
            "title": "Raft, explained",
            "text": "body",
            "truncated": False,
        }
    )
    result = _tools(tmp_path, fake, vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/a"), PROVENANCE
    )
    assert result["raw_path"] == "raw/web/2026/2026-12-07-raft-explained.md"
    assert result["text"] == "body" and result["text_cut"] is False
    assert result["commit"]
    frontmatter, body = _note(vault, result["raw_path"])
    assert frontmatter == {
        "type": "source",
        "created": "2026-12-07",
        "trust": "untrusted",
        "sources": ["https://example.com/a", "https://example.com/b"],
    }
    assert body == "\n# Raft, explained\n\nbody\n"


def test_a_long_text_is_whole_in_raw_and_cut_for_the_model(tmp_path: Path, vault: Vault) -> None:
    text = "word " * (MAX_RETURNED_CHARS // 2)
    fake = FakeReader(answer={"ok": True, "title": "Long", "text": text, "truncated": False})
    result = _tools(tmp_path, fake, vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/a"), PROVENANCE
    )
    assert len(result["text"]) == MAX_RETURNED_CHARS and result["text_cut"] is True
    assert text.rstrip() in vault.read(result["raw_path"])[0]


def test_a_second_copy_of_the_same_source_gets_a_new_name(tmp_path: Path, vault: Vault) -> None:
    tools = _tools(tmp_path, FakeReader(), vault)
    first = tools["read_link"].handler(ReadLinkParams(url="https://example.com/a"), PROVENANCE)
    second = tools["read_link"].handler(ReadLinkParams(url="https://example.com/a"), PROVENANCE)
    assert first["raw_path"] == "raw/web/2026/2026-12-07-t.md"
    assert second["raw_path"] == "raw/web/2026/2026-12-07-t-2.md"
    assert vault.read(first["raw_path"])[0].count("body") == 1


def test_a_text_with_a_secret_is_returned_without_a_raw_note(tmp_path: Path, vault: Vault) -> None:
    leaked = "the key is AKIAABCDEFGHIJKLMNOP"
    fake = FakeReader(answer={"ok": True, "title": "Leak", "text": leaked, "truncated": False})
    result = _tools(tmp_path, fake, vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/a"), PROVENANCE
    )
    assert result["raw_code"] == "secret_detected"
    assert "raw_path" not in result
    assert result["text"] == leaked
    assert not (vault.root / "raw" / "web").exists()


OFFER_ID = "SJprtG6tSDcVbgCbCIecZ3cxXqm9d5U1q830qVWdNG71NZ1PDF0Ik4iF0EqkXXTh2Fcea8XQ"


def test_opaque_tokens_of_a_web_page_are_cut_from_its_copy(tmp_path: Path, vault: Vault) -> None:
    page = f'price 48 EUR {{"offerListingId":"{OFFER_ID}"}} reviews'
    fake = FakeReader(answer={"ok": True, "title": "Shop", "text": page, "truncated": False})
    result = _tools(tmp_path, fake, vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/a"), PROVENANCE
    )
    copy = vault.read(result["raw_path"])[0]
    assert OFFER_ID not in copy
    assert "[REDACTED:high_entropy]" in copy and "price 48 EUR" in copy and "reviews" in copy
    assert result["text"] == page


def test_a_web_page_with_both_a_token_and_a_known_key_is_still_refused(tmp_path: Path, vault: Vault) -> None:
    page = f"{OFFER_ID} and AKIAABCDEFGHIJKLMNOP"
    fake = FakeReader(answer={"ok": True, "title": "Leak", "text": page, "truncated": False})
    result = _tools(tmp_path, fake, vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/a"), PROVENANCE
    )
    assert result["raw_code"] == "secret_detected"


def test_a_vault_without_a_schema_keeps_no_copy(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path / "bare")], check=True, capture_output=True)
    result = _tools(tmp_path, FakeReader(), Vault(VaultConfig(root=tmp_path / "bare")))["read_link"].handler(
        ReadLinkParams(url="https://example.com/a"), PROVENANCE
    )
    assert result["raw_code"] == "not_found" and "raw_path" not in result


def test_a_title_with_no_usable_word_falls_back_to_the_address() -> None:
    assert slug("Über die Welt: été 2026!") == "uber-die-welt-ete-2026"
    assert slug("---") == ""


def test_read_link_posts_the_url_and_returns_the_text(tmp_path: Path, vault: Vault) -> None:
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
    result = _tools(tmp_path, fake, vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/a"), PROVENANCE
    )
    assert "extra" not in result
    assert {key: result[key] for key in ("final_url", "content_type", "title", "text", "truncated")} == {
        "final_url": "https://example.com/b",
        "content_type": "text/html",
        "title": "T",
        "text": "body",
        "truncated": False,
    }
    assert fake.calls == [
        ("http://reader:8790/fetch", b'{"url": "https://example.com/a"}', "application/json")
    ]


def test_a_reader_refusal_is_an_error_with_its_code(tmp_path: Path, vault: Vault) -> None:
    fake = FakeReader(422, {"ok": False, "code": "blocked_address", "message": "10.0.0.1 is private"})
    result = _tools(tmp_path, fake, vault)["read_link"].handler(
        ReadLinkParams(url="http://10.0.0.1/"), PROVENANCE
    )
    assert result == {"error": "10.0.0.1 is private", "code": "blocked_address"}


@pytest.mark.parametrize("answer", [b"<html>proxy error</html>", {"text": "no ok flag"}, [1, 2]])
def test_an_answer_that_is_not_the_reader_s_is_bad_response(
    tmp_path: Path, vault: Vault, answer: Any
) -> None:
    result = _tools(tmp_path, FakeReader(200, answer), vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/"), PROVENANCE
    )
    assert result["code"] == "bad_response"


def test_an_unreachable_reader_is_an_error(tmp_path: Path, vault: Vault) -> None:
    def down(url: str, body: bytes, content_type: str, timeout: float) -> tuple[int, bytes]:
        raise ConnectionRefusedError("refused")

    tools = {tool.spec.name: tool for tool in reader_tools(ReaderConfig(), vault, post=down)}
    result = tools["read_link"].handler(ReadLinkParams(url="https://example.com/"), PROVENANCE)
    assert result["code"] == "unreachable"


@pytest.mark.parametrize(
    "url", ["ftp://example.com/x", "javascript:alert(1)", "https://example.com/a b", "example.com"]
)
def test_read_link_takes_one_http_link(url: str) -> None:
    with pytest.raises(ValidationError):
        ReadLinkParams(url=url)


def test_read_document_sends_the_staged_attachment(tmp_path: Path, vault: Vault) -> None:
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "doc_1 Report.pdf").write_bytes(b"%PDF-1.4 ...")
    fake = FakeReader()
    result = _tools(tmp_path, fake, vault)["read_document"].handler(
        ReadDocumentParams(source="doc_1 Report.pdf"), PROVENANCE
    )
    assert result["text"] == "body"
    assert result["raw_path"] == "raw/documents/2026/2026-12-07-t.md"
    assert vault.read(result["raw_path"])[0].count("- doc_1 Report.pdf") == 1
    assert fake.calls == [
        ("http://reader:8790/extract?name=doc_1%20Report.pdf", b"%PDF-1.4 ...", "application/octet-stream")
    ]


def test_read_document_finds_a_file_in_the_media_folder_too(tmp_path: Path, vault: Vault) -> None:
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "book.epub").write_bytes(b"PK\x03\x04")
    assert "text" in _tools(tmp_path, FakeReader(), vault)["read_document"].handler(
        ReadDocumentParams(source="book.epub"), PROVENANCE
    )


def test_a_missing_attachment_is_not_found(tmp_path: Path, vault: Vault) -> None:
    fake = FakeReader()
    result = _tools(tmp_path, fake, vault)["read_document"].handler(
        ReadDocumentParams(source="nope.pdf"), PROVENANCE
    )
    assert result["code"] == "not_found"
    assert fake.calls == []


def test_a_link_out_of_the_attachment_folder_is_not_followed(tmp_path: Path, vault: Vault) -> None:
    (tmp_path / "inbox").mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("token", encoding="utf-8")
    (tmp_path / "inbox" / "innocent.txt").symlink_to(secret)
    fake = FakeReader()
    result = _tools(tmp_path, fake, vault)["read_document"].handler(
        ReadDocumentParams(source="innocent.txt"), PROVENANCE
    )
    assert result["code"] == "not_found"
    assert fake.calls == []


def test_a_document_over_the_limit_is_not_sent(
    tmp_path: Path, vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("second_brain.tools.reader.MAX_FILE_BYTES", 4)
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "big.txt").write_bytes(b"too big")
    fake = FakeReader()
    result = _tools(tmp_path, fake, vault)["read_document"].handler(
        ReadDocumentParams(source="big.txt"), PROVENANCE
    )
    assert result["code"] == "too_large"
    assert fake.calls == []


@pytest.mark.parametrize("source", ["../etc/passwd", "a/b.pdf", "..", "a\\b.pdf"])
def test_read_document_takes_a_bare_file_name(source: str) -> None:
    with pytest.raises(ValidationError):
        ReadDocumentParams(source=source)


def test_the_reader_url_is_plain_http_on_its_own_network() -> None:
    with pytest.raises(ValidationError):
        ReaderConfig(url="https://reader.example.com")


def test_the_specs_say_what_the_guard_needs_to_know(tmp_path: Path, vault: Vault) -> None:
    registry = Registry()
    for tool in reader_tools(ReaderConfig(), vault, post=FakeReader()):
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
        "effect": "internal",
        "autonomy": "auto",
        "taints_untrusted": True,
        "taints_private": True,
        "attachment": True,
    }
    link = registry.get("read_link").spec
    assert (link.effect, link.autonomy, link.hosts) == (Effect.EXTERNAL, Autonomy.AUTO, ())
    assert registry.get("read_document").spec.effect is Effect.INTERNAL


def test_without_a_title_the_name_comes_from_the_address_or_the_file(tmp_path: Path, vault: Vault) -> None:
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "doc_9 Lease Contract.pdf").write_bytes(b"%PDF-1.4")
    fake = FakeReader(
        answer={"ok": True, "final_url": "https://example.com/blog/post-1", "title": "", "text": "x"}
    )
    tools = _tools(tmp_path, fake, vault)
    link = tools["read_link"].handler(ReadLinkParams(url="https://example.com/blog/post-1"), PROVENANCE)
    document = tools["read_document"].handler(
        ReadDocumentParams(source="doc_9 Lease Contract.pdf"), PROVENANCE
    )
    assert link["raw_path"] == "raw/web/2026/2026-12-07-example-com-blog-post-1.md"
    assert document["raw_path"] == "raw/documents/2026/2026-12-07-doc-9-lease-contract.md"


def test_a_refused_read_writes_nothing(tmp_path: Path, vault: Vault) -> None:
    fake = FakeReader(422, {"ok": False, "code": "no_text", "message": "a scan"})
    result = _tools(tmp_path, fake, vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/"), PROVENANCE
    )
    assert result["code"] == "no_text"
    assert not (vault.root / "raw" / "web").exists()


def test_copies_of_one_source_stop_at_five_a_day(tmp_path: Path, vault: Vault) -> None:
    tools = _tools(tmp_path, FakeReader(), vault)
    paths = [
        tools["read_link"].handler(ReadLinkParams(url="https://example.com/a"), PROVENANCE).get("raw_path")
        for _ in range(5)
    ]
    assert paths[-1] == "raw/web/2026/2026-12-07-t-5.md"
    sixth = tools["read_link"].handler(ReadLinkParams(url="https://example.com/a"), PROVENANCE)
    assert sixth["raw_code"] == "too_many_copies" and "raw_path" not in sixth
    assert sixth["text"] == "body"


@pytest.mark.parametrize(
    "answer",
    [
        {"ok": True, "title": 3, "text": "body"},
        {"ok": True, "title": "x" * 301, "text": "body"},
        {"ok": True, "text": "x" * 200_001},
        {"ok": True, "text": ["not", "text"]},
        {"ok": True, "title": "T"},
        {"ok": True, "text": "body", "truncated": "yes"},
        {"ok": True, "text": "body", "final_url": "javascript:alert(1)"},
        {"ok": False, "code": {"nested": True}, "message": "m"},
    ],
)
def test_an_answer_with_wrong_fields_is_a_bad_response(tmp_path: Path, vault: Vault, answer: Any) -> None:
    status = 200 if answer["ok"] else 422
    result = _tools(tmp_path, FakeReader(status, answer), vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/"), PROVENANCE
    )
    assert result["code"] == "bad_response"
    assert not (vault.root / "raw" / "web").exists()


def test_an_answer_longer_than_any_text_is_refused_unread(tmp_path: Path, vault: Vault) -> None:
    huge = b'{"ok": true, "text": "' + b"a" * MAX_RESPONSE_BYTES + b'"}'
    result = _tools(tmp_path, FakeReader(200, huge), vault)["read_link"].handler(
        ReadLinkParams(url="https://example.com/"), PROVENANCE
    )
    assert result["code"] == "bad_response"


def test_the_real_transport_reads_no_more_than_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []

    class Response:
        status = 200

        def read(self, amount: int) -> bytes:
            asked.append(amount)
            return b"{}"

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class Opener:
        def open(self, request: Any, timeout: float) -> Response:
            return Response()

    monkeypatch.setattr(reader_module.urllib.request, "build_opener", lambda *handlers: Opener())
    reader_module._post("http://reader:8790/fetch", b"{}", "application/json", 1.0)
    assert asked == [reader_module.MAX_RESPONSE_BYTES + 1]
