"""Outbound HTTP for every tool, through the SSRF guard.

A URL a caller supplies (read_paper's url, a file path that is a URL, a catalog link) is
fetched only if it resolves to a public http(s) host, and every redirect is checked
again. `_get`, `_get_bytes` and `_get_doc` are the only ways a tool should fetch; each
sends the polite-pool User-Agent (config.user_agent) and caps what it reads.
"""
import ipaddress
import json
import os
import socket
import urllib.parse
import urllib.request

from . import config

HTTP_TIMEOUT = int(os.environ.get("LEGUMISTA_TOOL_HTTP_TIMEOUT", "30"))
GET_MAX_BYTES = int(os.environ.get("LEGUMISTA_TOOL_GET_MAX_BYTES", str(40_000_000)))


# --- SSRF guard: only fetch public http(s) hosts, and re-check every redirect ---
# Model-supplied URLs (read_paper's url, a remote file path, a link from a catalog or
# mine record)
# must never be turned into requests against loopback, link-local (incl. the cloud
# metadata endpoint 169.254.169.254), or private/RFC-1918 addresses. We resolve the
# host up front and reject blocked targets, then follow redirects through a handler
# that re-validates each hop (a public URL can 302 to http://169.254.169.254/).
class BlockedURLError(Exception):
    """Raised when a URL resolves to a disallowed scheme/host/address."""


# NAT64's well-known prefix carries an IPv4 address in its low 32 bits. Python counts
# 64:ff9b::/96 as global, so `64:ff9b::a9fe:a9fe` — the metadata endpoint, on a NAT64
# network — would pass an is_global test unless it is unwrapped first.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _ip_is_blocked(ip_str: str) -> bool:
    """True unless `ip_str` is a public unicast address.

    An allowlist (`is_global`) rather than a list of private ranges: the ranges are not
    all "private" — 100.64.0.0/10 (shared address space) holds Alibaba Cloud's metadata
    service and Tailscale's addresses, and is_private misses it. The named checks stay
    as a second net. IPv4 addresses embedded in IPv6 (mapped, NAT64, 6to4) are judged
    as the IPv4 address they reach."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True                       # unparseable (or a scoped fe80::1%eth0) -> refuse
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
    return bool(not ip.is_global or ip.is_loopback or ip.is_link_local or ip.is_private
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def _validate_url(url: str) -> None:
    """Raise BlockedURLError unless `url` is a public http(s) target."""
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme not in ("http", "https"):
        raise BlockedURLError(f"refusing non-http(s) URL scheme: {parsed.scheme or '(none)'!r}")
    host = parsed.hostname
    if not host:
        raise BlockedURLError("URL has no host")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise BlockedURLError(f"cannot resolve host {host!r}: {e}")
    for info in infos:
        if _ip_is_blocked(info[4][0]):
            raise BlockedURLError(
                f"refusing to fetch private/loopback/link-local address ({host} -> {info[4][0]})")


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl)             # re-validate before following the hop
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_GUARDED_OPENER = urllib.request.build_opener(_GuardedRedirectHandler)


def _open_guarded(req: urllib.request.Request, timeout: int):
    """urlopen `req` through the SSRF guard (validates the URL + every redirect)."""
    _validate_url(req.full_url)
    return _GUARDED_OPENER.open(req, timeout=timeout)


def _get(url: str, accept: str = "application/json"):
    req = urllib.request.Request(url, headers={"User-Agent": config.user_agent(mailto=True),
                                               "Accept": accept})
    with _open_guarded(req, HTTP_TIMEOUT) as resp:
        raw = resp.read(GET_MAX_BYTES).decode("utf-8", "replace")
    return json.loads(raw) if "json" in accept else raw


def _get_bytes(url: str, limit: int = 40_000_000) -> bytes:
    """Fetch a URL as raw bytes (for PDFs), size-capped."""
    req = urllib.request.Request(url, headers={"User-Agent": config.user_agent(mailto=True),
                                               "Accept": "*/*"})
    with _open_guarded(req, HTTP_TIMEOUT) as resp:
        return resp.read(limit)


def _get_doc(url: str, limit: int = 40_000_000):
    """Fetch a paper's URL: (bytes, the URL it ended at after redirects, Content-Type)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": config.user_agent(mailto=True),
        "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.5"})
    with _open_guarded(req, HTTP_TIMEOUT) as resp:
        return resp.read(limit), resp.geturl(), resp.headers.get("Content-Type", "")
