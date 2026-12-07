from __future__ import annotations

import gzip

import pytest

from second_brain.reader import ReaderError
from second_brain.reader.net import fetch


def _fetch(site, path: str, **kwargs):
    return fetch(f"http://public.example{path}", resolve=site.resolve, connect=site.connect, **kwargs)


def test_a_page_comes_back_with_its_type_charset_and_final_url(site) -> None:
    site.routes["/old"] = (301, {"Location": "/new"}, b"")
    site.routes["/new"] = (200, {"Content-Type": "text/html; charset=ISO-8859-1"}, b"<p>caf\xe9</p>")
    page = _fetch(site, "/old")
    assert page.final_url == "http://public.example/new"
    assert page.content_type == "text/html"
    assert page.charset == "iso-8859-1"
    assert page.body == b"<p>caf\xe9</p>"


def test_an_error_status_is_an_error(site) -> None:
    with pytest.raises(ReaderError) as refused:
        _fetch(site, "/missing")
    assert refused.value.code == "http_error"
    assert "404" in refused.value.message


def test_a_redirect_without_location_is_an_error(site) -> None:
    site.routes["/r"] = (302, {}, b"")
    with pytest.raises(ReaderError) as refused:
        _fetch(site, "/r")
    assert refused.value.code == "http_error"


def test_a_body_without_content_type_is_refused(site) -> None:
    site.routes["/x"] = (200, {}, b"hello")
    with pytest.raises(ReaderError) as refused:
        _fetch(site, "/x")
    assert refused.value.code == "unsupported_type"


def test_a_declared_length_over_the_limit_is_refused_before_reading(site) -> None:
    site.routes["/big"] = (200, {"Content-Type": "application/pdf"}, b"x" * 2048)
    with pytest.raises(ReaderError) as refused:
        _fetch(site, "/big", max_bytes=1024)
    assert refused.value.code == "too_large"


def test_gzip_is_undone(site) -> None:
    site.routes["/z"] = (
        200,
        {"Content-Type": "text/plain", "Content-Encoding": "gzip"},
        gzip.compress(b"plain"),
    )
    assert _fetch(site, "/z").body == b"plain"


def test_a_gzip_bomb_is_refused_once_it_unpacks_past_the_limit(site) -> None:
    bomb = gzip.compress(b"\0" * (4 * 1024 * 1024))
    site.routes["/bomb"] = (200, {"Content-Type": "text/plain", "Content-Encoding": "gzip"}, bomb)
    with pytest.raises(ReaderError) as refused:
        _fetch(site, "/bomb", max_bytes=1024 * 1024)
    assert refused.value.code == "too_large"


def test_an_unknown_encoding_is_refused(site) -> None:
    site.routes["/br"] = (200, {"Content-Type": "text/plain", "Content-Encoding": "br"}, b"...")
    with pytest.raises(ReaderError) as refused:
        _fetch(site, "/br")
    assert refused.value.code == "bad_response"


def test_ipv4_is_tried_before_ipv6(site) -> None:
    site.names["dual.example"] = ["2606:4700:4700::1111", "1.1.1.1"]
    site.routes["/"] = (200, {"Content-Type": "text/plain"}, b"ok")
    fetch("http://dual.example/", resolve=site.resolve, connect=site.connect)
    assert site.connected == [("1.1.1.1", 80)]


def test_a_name_with_no_address_is_unresolvable(site) -> None:
    with pytest.raises(ReaderError) as refused:
        fetch("http://nowhere.example/", resolve=lambda host, port: [], connect=site.connect)
    assert refused.value.code == "unresolvable"


def test_a_link_that_cannot_be_connected_is_unreachable() -> None:
    def refuse(address, timeout):
        raise ConnectionRefusedError("refused")

    with pytest.raises(ReaderError) as refused:
        fetch("http://down.example/", resolve=lambda host, port: ["1.1.1.1"], connect=refuse)
    assert refused.value.code == "unreachable"


def test_the_deadline_covers_the_whole_download(site) -> None:
    site.routes["/slow"] = (200, {"Content-Type": "text/plain"}, b"late")
    ticks = iter([0.0, 1.0, 100.0, 100.0, 100.0, 100.0])
    with pytest.raises(ReaderError) as refused:
        _fetch(site, "/slow", timeout=30.0, clock=lambda: next(ticks))
    assert refused.value.code == "timeout"


def test_a_path_with_non_ascii_characters_is_sent_encoded(site) -> None:
    site.routes["/caf%C3%A9"] = (200, {"Content-Type": "text/plain"}, b"ok")
    assert _fetch(site, "/café").body == b"ok"


def test_https_connects_to_the_checked_address_and_checks_the_certificate_for_the_host() -> None:
    from second_brain.reader.net import _PinnedHTTPS

    opened: list[tuple[str, int]] = []
    wrapped: list[str] = []

    class Context:
        def wrap_socket(self, sock, server_hostname):
            wrapped.append(server_hostname)
            return sock

    def connect(address, timeout):
        opened.append(address)
        return object()

    connection = _PinnedHTTPS("example.com", 443, "93.184.215.14", 5.0, connect)
    connection._context = Context()
    connection.connect()
    assert opened == [("93.184.215.14", 443)]
    assert wrapped == ["example.com"]
