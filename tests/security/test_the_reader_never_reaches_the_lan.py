"""The reader has a way out to the internet with the LAN behind it, so the LAN is kept out in code.

Every address a link resolves to must be public, the connection goes to an address that passed the
check, and a redirect is a new link checked from scratch. Nothing here may connect anywhere: a
blocked link fails before the connector is called.
"""

from __future__ import annotations

import socket

import pytest

from second_brain.reader import ReaderError
from second_brain.reader.net import Blocklist, blocked, fetch, parse_url

BLOCKED = [
    "127.0.0.1",
    "127.10.0.1",
    "10.0.0.5",
    "172.16.3.4",
    "172.31.255.255",
    "192.168.1.10",
    "169.254.169.254",
    "100.64.0.1",
    "100.127.255.254",
    "0.0.0.0",
    "0.1.2.3",
    "224.0.0.1",
    "239.255.255.250",
    "240.0.0.1",
    "255.255.255.255",
    "192.0.2.10",
    "198.18.0.1",
    "::1",
    "::",
    "fe80::1",
    "fe80::1%eth0",
    "fc00::1",
    "fd12:3456:789a::1",
    "fec0::1",
    "ff02::1",
    "::ffff:10.0.0.1",
    "::ffff:127.0.0.1",
    "2002:c0a8:0101::1",
    "64:ff9b::a00:1",
]


def _never_connect(address: tuple[str, int], timeout: float) -> socket.socket:
    raise AssertionError(f"the reader tried to connect to {address}")


@pytest.mark.parametrize("address", BLOCKED)
def test_every_non_public_address_is_blocked(address: str) -> None:
    assert blocked(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "1.1.1.1", "2606:4700:4700::1111"])
def test_a_public_address_is_not_blocked(address: str) -> None:
    assert not blocked(address)


@pytest.mark.parametrize("address", BLOCKED)
def test_a_name_that_resolves_to_a_blocked_address_is_never_opened(address: str) -> None:
    with pytest.raises(ReaderError) as refused:
        fetch("https://inside.example.com/", resolve=lambda host, port: [address], connect=_never_connect)
    assert refused.value.code == "blocked_address"


@pytest.mark.parametrize("url", ["http://127.0.0.1/mcp", "http://[::1]/", "https://10.0.0.1:443/admin"])
def test_a_literal_private_address_is_never_opened(url: str) -> None:
    with pytest.raises(ReaderError) as refused:
        fetch(url, connect=_never_connect)
    assert refused.value.code == "blocked_address"


def test_one_private_answer_among_public_ones_blocks_the_name() -> None:
    with pytest.raises(ReaderError) as refused:
        fetch(
            "https://mixed.example.com/",
            resolve=lambda host, port: ["93.184.215.14", "192.168.1.1"],
            connect=_never_connect,
        )
    assert refused.value.code == "blocked_address"


def test_a_redirect_to_a_private_address_is_refused(site) -> None:
    site.routes["/start"] = (302, {"Location": "http://router.example/admin"}, b"")
    site.names["router.example"] = ["192.168.1.1"]
    with pytest.raises(ReaderError) as refused:
        fetch("http://public.example/start", resolve=site.resolve, connect=site.connect)
    assert refused.value.code == "blocked_address"
    assert [path["path"] for path in site.requests] == ["/start"]


def test_a_redirect_to_a_literal_loopback_is_refused(site) -> None:
    site.routes["/start"] = (301, {"Location": "http://127.0.0.1/mcp"}, b"")
    with pytest.raises(ReaderError) as refused:
        fetch("http://public.example/start", resolve=site.resolve, connect=site.connect)
    assert refused.value.code == "blocked_address"


def test_a_redirect_to_another_scheme_is_refused(site) -> None:
    site.routes["/start"] = (302, {"Location": "file:///etc/passwd"}, b"")
    with pytest.raises(ReaderError) as refused:
        fetch("http://public.example/start", resolve=site.resolve, connect=site.connect)
    assert refused.value.code == "bad_url"


def test_the_connection_goes_to_the_address_that_was_checked(site) -> None:
    """A name that answers public first and private later (DNS rebinding) is resolved once."""
    answers = iter([["93.184.215.14"], ["10.0.0.5"]])
    site.routes["/page"] = (200, {"Content-Type": "text/plain"}, b"hello")

    def rebinding(host: str, port: int) -> list[str]:
        return next(answers)

    page = fetch("http://rebind.example/page", resolve=rebinding, connect=site.connect)
    assert page.body == b"hello"
    assert site.connected == [("93.184.215.14", 80)]


def test_more_than_five_redirects_are_refused(site) -> None:
    for hop in range(7):
        site.routes[f"/{hop}"] = (302, {"Location": f"/{hop + 1}"}, b"")
    with pytest.raises(ReaderError) as refused:
        fetch("http://public.example/0", resolve=site.resolve, connect=site.connect)
    assert refused.value.code == "too_many_redirects"
    assert len(site.requests) == 6


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/file",
        "file:///etc/passwd",
        "gopher://example.com/",
        "https://user:secret@example.com/",
        "https://example.com/a b",
        "https:///nohost",
        "https://example.com:99999/",
    ],
)
def test_only_plain_http_and_https_links_are_opened(url: str) -> None:
    with pytest.raises(ReaderError) as refused:
        parse_url(url)
    assert refused.value.code == "bad_url"


def test_the_request_carries_no_cookie_and_no_credential(site) -> None:
    site.routes["/page"] = (200, {"Content-Type": "text/plain", "Set-Cookie": "id=1"}, b"one")
    site.routes["/again"] = (302, {"Location": "/page"}, b"")
    fetch("http://public.example/again", resolve=site.resolve, connect=site.connect)
    for request in site.requests:
        assert "cookie" not in request
        assert "authorization" not in request
        assert "second-brain-reader" in request["user-agent"]


@pytest.mark.parametrize(
    "url",
    ["http://example.com:8080/", "https://example.com:8443/", "http://example.com:22/"],
)
def test_only_ports_80_and_443_are_opened(url: str) -> None:
    with pytest.raises(ReaderError) as refused:
        fetch(url, resolve=lambda host, port: ["93.184.215.14"], connect=_never_connect)
    assert refused.value.code == "bad_url"


def test_a_redirect_to_another_port_is_refused(site) -> None:
    """The instance's public address on a forwarded port is the router's way into the LAN."""
    site.routes["/start"] = (302, {"Location": "http://203.0.113.7:8080/admin"}, b"")
    with pytest.raises(ReaderError) as refused:
        fetch("http://public.example/start", resolve=site.resolve, connect=site.connect)
    assert refused.value.code == "bad_url"
    assert [request["path"] for request in site.requests] == ["/start"]


OWN = Blocklist.parse(["198.51.100.0/30", "2001:db8:1::/48", "home.example.net"])


def _own_resolve(host: str, port: int) -> list[str]:
    return {"home.example.net": ["81.2.69.160"], "alias.example.com": ["81.2.69.160"]}.get(host, [host])


@pytest.mark.parametrize(
    "url",
    [
        "http://home.example.net/",
        "http://alias.example.com/",
        "http://81.2.69.160/",
        "https://[::ffff:81.2.69.160]/",
        "http://198.51.100.2/",
        "http://[2001:db8:1::5]/",
    ],
)
def test_the_brain_s_own_public_addresses_are_refused(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("second_brain.reader.net.blocked", lambda address: False)
    with pytest.raises(ReaderError) as refused:
        fetch(url, resolve=_own_resolve, connect=_never_connect, blocklist=OWN)
    assert refused.value.code == "blocked_address"


def test_a_redirect_to_the_brain_s_own_address_is_refused(site) -> None:
    site.routes["/start"] = (302, {"Location": "http://home.example.net/"}, b"")
    site.names["home.example.net"] = ["81.2.69.160"]
    with pytest.raises(ReaderError) as refused:
        fetch(
            "http://public.example/start",
            resolve=site.resolve,
            connect=site.connect,
            blocklist=Blocklist.parse(["home.example.net"]),
        )
    assert refused.value.code == "blocked_address"


def test_an_own_name_that_does_not_resolve_stops_every_read() -> None:
    with pytest.raises(ReaderError) as refused:
        fetch(
            "http://example.com/",
            resolve=lambda host, port: [] if host == "home.example.net" else ["93.184.215.14"],
            connect=_never_connect,
            blocklist=Blocklist.parse(["home.example.net"]),
        )
    assert refused.value.code == "unresolvable"


@pytest.mark.parametrize("entry", ["not a host!", "http://x.example", "10.0.0.0/33"])
def test_a_bad_blocklist_entry_is_refused(entry: str) -> None:
    with pytest.raises(ValueError):
        Blocklist.parse([entry])
