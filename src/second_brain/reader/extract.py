"""Turn the bytes of a page or a document into plain text.

HTML, plain text, PDF, DOCX and EPUB, nothing else. HTML is read with the standard library parser:
scripts, styles, navigation, forms and hidden elements are dropped, and the `<article>` or `<main>`
part wins when it holds most of the words. The two zip formats are read with hard limits on the
number of entries and on what may be unpacked, and their XML is refused as soon as the parser meets
a DTD or an entity declaration, whatever the encoding, so an entity bomb never expands.
"""

from __future__ import annotations

import io
import posixpath
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePosixPath
from xml.parsers import expat

from second_brain.reader import MAX_CHARS, ReaderError

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
KIND_BY_TYPE: dict[str, str] = {
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/plain": "text",
    "text/markdown": "text",
    "application/pdf": "pdf",
    DOCX_TYPE: "docx",
    "application/epub+zip": "epub",
}
KIND_BY_EXTENSION: dict[str, str] = {
    ".html": "html",
    ".htm": "html",
    ".xhtml": "html",
    ".txt": "text",
    ".md": "text",
    ".pdf": "pdf",
    ".docx": "docx",
    ".epub": "epub",
}
TYPE_OF_KIND: dict[str, str] = {
    "html": "text/html",
    "text": "text/plain",
    "pdf": "application/pdf",
    "docx": DOCX_TYPE,
    "epub": "application/epub+zip",
}
MAX_TITLE_CHARS = 300
MAX_ZIP_ENTRIES = 5000
MAX_UNZIPPED = 100 * 1024 * 1024
# The article part replaces the whole page only when it is most of it: a short teaser in an
# `<article>` must not hide the real text around it.
MAIN_SHARE = 0.4

_SKIP = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "math",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "iframe",
        "object",
        "button",
        "select",
        "textarea",
        "canvas",
    }
)
_VOID = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_BLOCK = frozenset(
    {
        "p",
        "div",
        "li",
        "ul",
        "ol",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "table",
        "section",
        "article",
        "main",
        "blockquote",
        "pre",
        "dd",
        "dt",
        "figcaption",
        "body",
    }
)
_MAIN = frozenset({"article", "main"})
_HIDDEN_STYLE = re.compile(r"display:\s*none|visibility:\s*hidden", re.IGNORECASE)
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_.:-]+)""", re.IGNORECASE)
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DC_TITLE = "{http://purl.org/dc/elements/1.1/}title"


@dataclass(frozen=True, slots=True)
class Extracted:
    title: str
    text: str
    truncated: bool


def kind_of_type(content_type: str) -> str:
    try:
        return KIND_BY_TYPE[content_type]
    except KeyError:
        allowed = ", ".join(sorted(KIND_BY_TYPE))
        raise ReaderError("unsupported_type", f"{content_type} is not readable, only {allowed}") from None


def kind_of_name(name: str) -> str:
    suffix = PurePosixPath(name).suffix.lower()
    try:
        return KIND_BY_EXTENSION[suffix]
    except KeyError:
        allowed = ", ".join(sorted(KIND_BY_EXTENSION))
        raise ReaderError(
            "unsupported_type", f"{suffix or 'no extension'} is not readable, only {allowed}"
        ) from None


def extract(data: bytes, kind: str, charset: str | None = None, max_chars: int = MAX_CHARS) -> Extracted:
    """The title and the text, cut at `max_chars`. Any parser failure is a `bad_document`."""
    _check_magic(data, kind, charset)
    try:
        title, text = _EXTRACTORS[kind](data, charset)
    except ReaderError:
        raise
    except Exception as exc:  # noqa: BLE001 - a hostile file can make any parser raise anything
        raise ReaderError("bad_document", f"the {kind} file cannot be read ({type(exc).__name__})") from None
    text = _tidy(text)
    if not text:
        raise ReaderError("no_text", f"the {kind} file has no text to read (a scan, or an empty page)")
    return Extracted(" ".join(title.split())[:MAX_TITLE_CHARS], text[:max_chars], len(text) > max_chars)


def _check_magic(data: bytes, kind: str, charset: str | None) -> None:
    if kind == "pdf" and b"%PDF-" not in data[:1024]:
        raise ReaderError("bad_document", "the file says it is a PDF but it is not one")
    if kind in ("docx", "epub") and not data.startswith(b"PK\x03\x04"):
        raise ReaderError("bad_document", f"the file says it is {kind.upper()} but it is not one")
    wide = (charset or "").lower().startswith(("utf-16", "utf-32"))
    if kind in ("html", "text") and not wide and b"\x00" in data[:8192]:
        raise ReaderError("bad_document", "the file says it is text but it is binary")


def _decode(data: bytes, charset: str | None) -> str:
    try:
        return data.decode(charset or "utf-8-sig", errors="replace")
    except LookupError:
        return data.decode("utf-8-sig", errors="replace")


def _text(data: bytes, charset: str | None) -> tuple[str, str]:
    return "", _decode(data, charset)


def _html(data: bytes, charset: str | None) -> tuple[str, str]:
    if charset is None:
        declared = _META_CHARSET.search(data[:4096])
        charset = declared.group(1).decode("ascii") if declared else None
    return html_text(_decode(data, charset))


def html_text(markup: str) -> tuple[str, str]:
    parser = _HtmlText()
    parser.feed(markup)
    parser.close()
    whole, main = "".join(parser.whole), "".join(parser.main)
    use_main = len(main.split()) >= MAIN_SHARE * len(whole.split()) and main.strip()
    return "".join(parser.title), main if use_main else whole


class _HtmlText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: list[str] = []
        self.whole: list[str] = []
        self.main: list[str] = []
        self._in_title = False
        self._skip_tag: str | None = None
        self._skip_depth = 0
        self._main_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
            return
        if tag in _VOID:
            if tag in ("br", "hr"):
                self._add("\n")
            return
        if tag in _SKIP or _hidden(attrs):
            self._skip_tag, self._skip_depth = tag, 1
            return
        if tag in _MAIN:
            self._main_depth += 1
        if tag in _BLOCK:
            self._add("\n")
        elif tag == "td" or tag == "th":
            self._add(" ")

    def handle_endtag(self, tag: str) -> None:
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth -= 1
                if self._skip_depth == 0:
                    self._skip_tag = None
            return
        if tag == "title":
            self._in_title = False
            return
        if tag in _BLOCK:
            self._add("\n")
        if tag in _MAIN and self._main_depth:
            self._main_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_tag is not None:
            return
        if self._in_title:
            self.title.append(data)
            return
        self._add(data)

    def _add(self, text: str) -> None:
        self.whole.append(text)
        if self._main_depth:
            self.main.append(text)


def _hidden(attrs: list[tuple[str, str | None]]) -> bool:
    for name, value in attrs:
        if name == "hidden":
            return True
        if name == "aria-hidden" and (value or "").strip().lower() == "true":
            return True
        if name == "style" and value and _HIDDEN_STYLE.search(value):
            return True
    return False


def _pdf(data: bytes, _charset: str | None) -> tuple[str, str]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            opened = reader.decrypt("")
        except Exception:  # noqa: BLE001 - a missing cipher is the same answer as a password
            opened = 0
        if not opened:
            raise ReaderError("encrypted", "the PDF is protected by a password")
    pages: list[str] = []
    size = 0
    for page in reader.pages:
        text = page.extract_text() or ""
        pages.append(text)
        size += len(text)
        if size > MAX_CHARS:
            break
    metadata = reader.metadata
    title = str(metadata.title) if metadata is not None and metadata.title else ""
    return title, "\n\n".join(pages)


class _Unzipped:
    """A zip read under a budget: a member that unpacks past what is left is refused."""

    def __init__(self, data: bytes, kind: str) -> None:
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ReaderError("bad_document", f"the {kind.upper()} file is not a valid zip") from None
        if len(self._zip.infolist()) > MAX_ZIP_ENTRIES:
            raise ReaderError("bad_document", f"the {kind.upper()} file has too many parts")
        self._kind = kind
        self._left = MAX_UNZIPPED

    def read(self, name: str) -> bytes:
        try:
            with self._zip.open(name) as member:
                content = member.read(self._left + 1)
        except KeyError:
            raise ReaderError("bad_document", f"the {self._kind.upper()} file has no {name}") from None
        if len(content) > self._left:
            raise ReaderError("too_large", f"the {self._kind.upper()} file unpacks to more than allowed")
        self._left -= len(content)
        return content

    def has(self, name: str) -> bool:
        return name in self._zip.namelist()


def _xml(data: bytes) -> ET.Element:
    """Parse with expat directly, so a DTD is refused by the parser and not by a byte pattern."""
    builder = ET.TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")

    def refuse(*_args: object) -> None:
        raise ReaderError("bad_document", "the document declares a DTD or an entity, which is refused")

    def name(raw: str) -> str:
        return "{" + raw if "}" in raw else raw

    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.UnparsedEntityDeclHandler = refuse
    parser.StartElementHandler = lambda tag, attrs: builder.start(
        name(tag), {name(key): value for key, value in attrs.items()}
    )
    parser.EndElementHandler = lambda tag: builder.end(name(tag))
    parser.CharacterDataHandler = builder.data
    parser.Parse(data, True)
    return builder.close()


def _docx(data: bytes, _charset: str | None) -> tuple[str, str]:
    archive = _Unzipped(data, "docx")
    root = _xml(archive.read("word/document.xml"))
    paragraphs: list[str] = []
    for paragraph in root.iter(f"{_W}p"):
        parts: list[str] = []
        for node in paragraph.iter():
            if node.tag == f"{_W}t":
                parts.append(node.text or "")
            elif node.tag == f"{_W}tab":
                parts.append("\t")
            elif node.tag in (f"{_W}br", f"{_W}cr"):
                parts.append("\n")
        paragraphs.append("".join(parts))
    title = ""
    if archive.has("docProps/core.xml"):
        found = _xml(archive.read("docProps/core.xml")).find(_DC_TITLE)
        title = found.text or "" if found is not None else ""
    return title, "\n".join(paragraphs)


def _epub(data: bytes, _charset: str | None) -> tuple[str, str]:
    archive = _Unzipped(data, "epub")
    container = _xml(archive.read("META-INF/container.xml"))
    rootfile = next(
        (node.get("full-path") for node in container.iter() if _local(node.tag) == "rootfile"), None
    )
    if not rootfile:
        raise ReaderError("bad_document", "the EPUB file does not say where its contents are")
    package = _xml(archive.read(rootfile))
    base = posixpath.dirname(rootfile)
    manifest = {
        node.get("id"): node.get("href")
        for node in package.iter()
        if _local(node.tag) == "item" and node.get("href")
    }
    title_node = package.find(f".//{_DC_TITLE}")
    title = title_node.text or "" if title_node is not None else ""
    chapters: list[str] = []
    size = 0
    for node in package.iter():
        if _local(node.tag) != "itemref":
            continue
        href = manifest.get(node.get("idref"))
        if not href:
            continue
        path = posixpath.normpath(posixpath.join(base, urllib.parse.unquote(href)))
        chapter = html_text(_decode(archive.read(path), None))[1]
        chapters.append(chapter)
        size += len(chapter)
        if size > MAX_CHARS:
            break
    return title, "\n\n".join(chapters)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _tidy(text: str) -> str:
    """One space between words, at most one empty line between paragraphs."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    kept: list[str] = []
    for line in lines:
        if line or (kept and kept[-1]):
            kept.append(line)
    return "\n".join(kept).strip()


_EXTRACTORS: dict[str, Callable[[bytes, str | None], tuple[str, str]]] = {
    "html": _html,
    "text": _text,
    "pdf": _pdf,
    "docx": _docx,
    "epub": _epub,
}
