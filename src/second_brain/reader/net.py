"""Download one URL, refusing every address that is not on the public internet.

The reader has a way out to the internet and a LAN behind it, so the LAN is kept out here, in code:
the host is resolved once, every address it resolves to must be public, and the connection goes to
one of those addresses. A second lookup by an HTTP library could get another answer (DNS rebinding).
Every redirect is a new URL and goes through the same checks. Only ports 80 and 443 are opened,
and the instance's own public addresses (`READER_BLOCKED`) are refused like private ones: behind
them is the home router, and its port forwards lead back into the LAN.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import ssl
import time
import urllib.parse
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from second_brain.reader import MAX_BYTES, ReaderError

FETCH_TIMEOUT = 30.0
MAX_REDIRECTS = 5
MAX_URL_CHARS = 2048
REDIRECTS = frozenset({301, 302, 303, 307, 308})
DEFAULT_PORTS = {"http": 80, "https": 443}
USER_AGENT = "Mozilla/5.0 (compatible; second-brain-reader)"
ACCEPT = (
    "text/html,application/xhtml+xml,text/plain;q=0.9,application/pdf;q=0.9,"
    "application/epub+zip;q=0.9,application/vnd.openxmlformats-officedocument.wordprocessingml.document;q=0.9"
)
_PRINTABLE = "".join(chr(code) for code in range(33, 127))
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_HOST_NAME = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$"
)
BLOCKED_ENV = "READER_BLOCKED"
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

Resolve = Callable[[str, int], list[str]]
Connect = Callable[[tuple[str, int], float], socket.socket]


@dataclass(frozen=True, slots=True)
class Download:
    final_url: str
    # The media type alone, lowercase: `text/html`, never its parameters.
    content_type: str
    charset: str | None
    body: bytes


@dataclass(frozen=True, slots=True)
class _Target:
    scheme: str
    host: str
    port: int
    path: str


@dataclass(frozen=True, slots=True)
class Blocklist:
    """Addresses refused on top of the non-public ones: networks, and names resolved at each fetch."""

    networks: tuple[IPNetwork, ...] = ()
    names: tuple[str, ...] = ()

    @classmethod
    def parse(cls, entries: Iterable[str]) -> Blocklist:
        networks: list[IPNetwork] = []
        names: list[str] = []
        for raw in entries:
            entry = raw.strip().lower().rstrip(".")
            if not entry:
                continue
            try:
                networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                if not _HOST_NAME.match(entry):
                    raise ValueError(f"not an address, a network or a host name: {raw!r}") from None
                names.append(entry)
        return cls(tuple(networks), tuple(names))

    @classmethod
    def from_env(cls) -> Blocklist:
        return cls.parse(os.environ.get(BLOCKED_ENV, "").split(","))

    def resolved(self, resolve: Resolve) -> tuple[IPNetwork, ...]:
        """The networks plus what the names point to now. A name that does not resolve stops the read."""
        found = list(self.networks)
        for name in self.names:
            try:
                addresses = resolve(name, 443)
            except ReaderError:
                addresses = []
            if not addresses:
                raise ReaderError(
                    "unresolvable", f"the brain's own address {name} does not resolve, refusing to read"
                )
            found += [ipaddress.ip_network(address.split("%")[0]) for address in addresses]
        return tuple(found)


def _listed(address: str, networks: tuple[IPNetwork, ...]) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            candidates.append(embedded)
    return any(candidate in network for candidate in candidates for network in networks)


def blocked(address: str) -> bool:
    """True for anything but a public unicast address, including v4 addresses hidden in a v6 one."""
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None and blocked(str(embedded)):
            return True
        if ip.is_site_local:
            return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def resolve_host(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise ReaderError("unresolvable", f"{host} does not resolve: {exc}") from None
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def parse_url(url: str) -> _Target:
    """The parts of a URL the reader is willing to open, or `bad_url`."""
    if len(url) > MAX_URL_CHARS or any(char.isspace() or ord(char) < 32 for char in url):
        raise ReaderError("bad_url", "the link is too long or has spaces or control characters in it")
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS:
        raise ReaderError("bad_url", f"only http and https links can be read, not {scheme or 'this'}")
    if parts.username is not None or parts.password is not None:
        raise ReaderError("bad_url", "a link with a user name or password in it is refused")
    try:
        port = parts.port or DEFAULT_PORTS[scheme]
        host = (parts.hostname or "").encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        raise ReaderError("bad_url", "the host or the port of the link is not valid") from None
    if not host:
        raise ReaderError("bad_url", "the link has no host")
    if port not in DEFAULT_PORTS.values():
        raise ReaderError("bad_url", f"only ports 80 and 443 are opened, not {port}")
    target = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
    return _Target(scheme, host, port, urllib.parse.quote(target, safe=_PRINTABLE))


class _PinnedHTTP(http.client.HTTPConnection):
    """An HTTP connection to an address already checked, whatever the host name says."""

    def __init__(self, host: str, port: int, address: str, timeout: float, connect: Connect) -> None:
        super().__init__(host, port, timeout=timeout)
        self._address = address
        self._open = connect

    def connect(self) -> None:
        self.sock = self._open((self._address, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    """The TLS twin: the socket goes to the checked address, the certificate is checked for the host."""

    def __init__(self, host: str, port: int, address: str, timeout: float, connect: Connect) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._address = address
        self._open = connect

    def connect(self) -> None:
        raw = self._open((self._address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)  # type: ignore[attr-defined]


def fetch(
    url: str,
    *,
    resolve: Resolve = resolve_host,
    connect: Connect = socket.create_connection,
    timeout: float = FETCH_TIMEOUT,
    max_bytes: int = MAX_BYTES,
    clock: Callable[[], float] = time.monotonic,
    blocklist: Blocklist | None = None,
) -> Download:
    """GET one URL with no cookie and no credential, following at most five checked redirects."""
    deadline = clock() + timeout
    blocklist = blocklist or Blocklist()
    own = blocklist.resolved(resolve)
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        target = parse_url(current)
        if target.host.rstrip(".") in blocklist.names:
            raise ReaderError("blocked_address", f"{target.host} is the brain's own address")
        addresses = resolve(target.host, target.port)
        if not addresses:
            raise ReaderError("unresolvable", f"{target.host} does not resolve")
        refused = [address for address in addresses if blocked(address) or _listed(address, own)]
        if refused:
            raise ReaderError(
                "blocked_address",
                f"{target.host} points to {refused[0]}, which is not a public internet address",
            )
        connection, response = _request(target, addresses, connect, deadline, clock)
        try:
            if response.status in REDIRECTS:
                location = response.getheader("Location")
                if not location:
                    raise ReaderError("http_error", f"the server answered {response.status} with no Location")
                current = urllib.parse.urljoin(current, location)
                continue
            if response.status != 200:
                raise ReaderError("http_error", f"the server answered {response.status}")
            return _download(current, response, deadline, clock, max_bytes)
        finally:
            connection.close()
    raise ReaderError("too_many_redirects", f"more than {MAX_REDIRECTS} redirects")


def _request(
    target: _Target,
    addresses: list[str],
    connect: Connect,
    deadline: float,
    clock: Callable[[], float],
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """Try the checked addresses in turn, IPv4 first: a container often has no IPv6 route."""
    ordered = sorted(addresses, key=lambda address: ":" in address)
    kind = _PinnedHTTPS if target.scheme == "https" else _PinnedHTTP
    last: Exception | None = None
    for address in ordered:
        connection = kind(target.host, target.port, address, _remaining(deadline, clock), connect)
        try:
            connection.request(
                "GET",
                target.path,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": ACCEPT,
                    "Accept-Encoding": "gzip, deflate",
                    "Connection": "close",
                },
            )
            return connection, connection.getresponse()
        except ssl.SSLError as exc:
            connection.close()
            raise ReaderError("tls_error", f"{target.host}: {exc.reason or exc}") from None
        except TimeoutError:
            connection.close()
            raise ReaderError("timeout", f"{target.host} did not answer in time") from None
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            last = exc
    raise ReaderError("unreachable", f"{target.host} is not reachable: {last}")


def _download(
    url: str,
    response: http.client.HTTPResponse,
    deadline: float,
    clock: Callable[[], float],
    max_bytes: int,
) -> Download:
    if response.getheader("Content-Type") is None:
        raise ReaderError("unsupported_type", "the server did not say what the content is")
    content_type = response.headers.get_content_type()
    declared = response.getheader("Content-Length")
    if declared is not None and declared.isdigit() and int(declared) > max_bytes:
        raise ReaderError("too_large", f"the content is larger than {max_bytes} bytes")
    chunks: list[bytes] = []
    size = 0
    try:
        while True:
            # Each read waits at most what was left at connect time; the worker is killed at its
            # own deadline in any case.
            _remaining(deadline, clock)
            chunk = response.read1(64 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise ReaderError("too_large", f"the content is larger than {max_bytes} bytes")
            chunks.append(chunk)
    except TimeoutError:
        raise ReaderError("timeout", "the download did not finish in time") from None
    except (OSError, http.client.HTTPException) as exc:
        raise ReaderError("unreachable", f"the download broke off: {exc}") from None
    body = _decoded(b"".join(chunks), response.getheader("Content-Encoding"), max_bytes)
    return Download(url, content_type, response.headers.get_content_charset(), body)


def _decoded(body: bytes, encoding: str | None, max_bytes: int) -> bytes:
    """Undo gzip or deflate, never past `max_bytes`: a small bomb must not become a big body."""
    name = (encoding or "identity").strip().lower()
    if name == "identity":
        return body
    if name not in ("gzip", "x-gzip", "deflate"):
        raise ReaderError("bad_response", f"the content is encoded as {name}, which the reader does not undo")
    wbits = 16 + zlib.MAX_WBITS if "gzip" in name else zlib.MAX_WBITS
    try:
        decoder = zlib.decompressobj(wbits)
        plain = decoder.decompress(body, max_bytes + 1)
    except zlib.error:
        raise ReaderError("bad_response", f"the {name} content is corrupt") from None
    if len(plain) > max_bytes or decoder.unconsumed_tail:
        raise ReaderError("too_large", f"the content is larger than {max_bytes} bytes once unpacked")
    return plain


def _remaining(deadline: float, clock: Callable[[], float]) -> float:
    left = deadline - clock()
    if left <= 0:
        raise ReaderError("timeout", "the link did not answer in time")
    return left
