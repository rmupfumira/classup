"""Guard for outbound requests to user-supplied URLs (SSRF, audit F-12).

A school admin can register any webhook URL, so the platform must never
let that URL reach something on its own network: localhost, the Railway
private network, cloud metadata, or any other non-public address.

Checking the hostname string is not enough (a public name can resolve to
10.0.0.5, and a DNS-rebinding name can change answer between the check and
the request). So:

* ``vet_url()`` checks scheme, port and host syntax, resolves the name and
  rejects it when ANY answer is not a public unicast address. Run it when
  the URL is saved.
* ``safe_post()`` vets again right before sending and then connects to the
  exact IP it just vetted (TLS still verifies the certificate against the
  hostname through SNI), with redirects off and proxies from the
  environment ignored. A rebinding answer after the check is never used.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx

ALLOWED_SCHEMES = {"http", "https"}

# Hostnames that are internal by convention, whatever they resolve to.
_BLOCKED_HOSTNAMES = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "instance-data",
}
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".railway.internal",
    ".svc",
    ".cluster.local",
    ".home.arpa",
    ".lan",
    ".intranet",
    ".corp",
)

# NAT64 well-known prefix: 64:ff9b::a.b.c.d reaches IPv4 a.b.c.d.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class UnsafeURLError(ValueError):
    """The URL points somewhere the platform must not send requests."""


@dataclass(frozen=True)
class VettedURL:
    url: str
    scheme: str
    hostname: str
    port: int
    ip: str  # the vetted address the request must connect to


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped:
        return ip.ipv4_mapped
    if ip.sixtofour:
        return ip.sixtofour
    if ip.teredo:
        return ip.teredo[1]
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    # Deprecated IPv4-compatible form ::a.b.c.d
    if int(ip) >> 32 == 0 and int(ip) > 1:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address | str) -> bool:
    """True for anything that is not a plain public unicast address."""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.strip("[]").split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        inner = _embedded_ipv4(ip)
        if inner is not None and is_blocked_ip(inner):
            return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
        # Catches CGNAT 100.64/10 (Alibaba metadata 100.100.100.200),
        # benchmarking, documentation and other special ranges.
        or not ip.is_global
    )


def check_url_syntax(url: str) -> tuple[str, str, int]:
    """Scheme/host/port checks that need no DNS. Returns (scheme, host, port)."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeURLError("URL is required.")
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError("URL is not valid.") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeURLError(
            f"Invalid URL scheme '{parts.scheme}'. Only http and https are allowed."
        )
    if parts.username or parts.password:
        raise UnsafeURLError("URL must not contain a username or password.")

    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeURLError("URL must include a host name.")

    if port is None:
        port = 443 if scheme == "https" else 80
    # Standard web ports or unprivileged ones; never SSH/SMTP/Redis-style
    # low service ports.
    if not (port in (80, 443) or 1024 <= port <= 65535):
        raise UnsafeURLError("URL port is not allowed. Use 80, 443 or a port from 1024.")

    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeURLError("URL cannot point to internal hostnames.")

    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None and is_blocked_ip(literal):
        raise UnsafeURLError("URL cannot point to private or reserved IP addresses.")

    # Numeric forms such as "2130706433" or "0x7f.1" are caught after DNS
    # resolution in vet_url(), which sees the real address.
    return scheme, host, port


async def _resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=5.0
        )
    except (socket.gaierror, UnicodeError, asyncio.TimeoutError) as exc:
        raise UnsafeURLError("URL host name could not be resolved.") from exc
    ips: list[str] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        ip = str(sockaddr[0]).split("%", 1)[0]
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise UnsafeURLError("URL host name could not be resolved.")
    return ips


async def vet_url(url: str) -> VettedURL:
    """Full check: syntax plus DNS. Every resolved address must be public."""
    scheme, host, port = check_url_syntax(url)
    ips = await _resolve(host.strip("[]"), port)
    for ip in ips:
        if is_blocked_ip(ip):
            raise UnsafeURLError(
                "URL resolves to a private or reserved address and cannot be used."
            )
    return VettedURL(url=url.strip(), scheme=scheme, hostname=host, port=port, ip=ips[0])


def _pinned_url(vetted: VettedURL) -> str:
    parts = urlsplit(vetted.url)
    ip = vetted.ip
    host = f"[{ip}]" if ":" in ip else ip
    default = 443 if vetted.scheme == "https" else 80
    netloc = host if vetted.port == default else f"{host}:{vetted.port}"
    return urlunsplit((vetted.scheme, netloc, parts.path or "/", parts.query, ""))


async def safe_post(
    url: str,
    *,
    content: bytes | str,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.Response:
    """POST to a user-supplied URL, vetted at send time and pinned to the
    vetted IP. Raises ``UnsafeURLError`` when the URL is not allowed.
    The returned response has no body (closed unread)."""
    vetted = await vet_url(url)
    default = 443 if vetted.scheme == "https" else 80
    host_header = vetted.hostname if vetted.port == default else f"{vetted.hostname}:{vetted.port}"
    send_headers = dict(headers or {})
    send_headers["Host"] = host_header
    extensions = {"sni_hostname": vetted.hostname} if vetted.scheme == "https" else {}
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, trust_env=False, transport=transport,
    ) as client:
        request = client.build_request(
            "POST", _pinned_url(vetted), content=content, headers=send_headers,
            extensions=extensions,
        )
        # Status line and headers only: the body is never read, so a
        # receiver cannot stream a huge response into memory.
        response = await client.send(request, follow_redirects=False, stream=True)
        await response.aclose()
        return response
