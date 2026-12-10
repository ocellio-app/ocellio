"""ocellio.client_ip — single source of truth for the trusted client IP (M1).

Security-sensitive keys (rate-limit buckets, audit-log IPs) come from here.

CF-Connecting-IP names the visitor, but any client can send that header. It
is believed only when the request reached ocellio from a Cloudflare edge
(AUTH-02/SW-10): the peer must lie in Cloudflare's published ranges.
Otherwise — someone talking to the origin directly — the peer itself is the
client.

The peer is request.client.host. Behind a reverse proxy the socket peer is the proxy
in the Docker network; uvicorn trusts proxy headers only from private
networks (FORWARDED_ALLOW_IPS in the Dockerfile, never '*'), so it replaces
the peer with the hop that reached the proxy — the Cloudflare edge, or the
direct caller. Keep this module dependency-free (fastapi + stdlib) so every
route can import it without risking an import cycle.
"""
from __future__ import annotations

import ipaddress

from fastapi import Request

# Cloudflare edge ranges, https://www.cloudflare.com/ips-v4 and /ips-v6
# (as of 2026-11-27). Update when Cloudflare publishes new ranges.
CLOUDFLARE_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
    "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
))


def from_cloudflare(host: str | None) -> bool:
    """True if *host* is an address inside Cloudflare's edge ranges."""
    try:
        addr = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in CLOUDFLARE_NETWORKS)


def real_client_ip(request: Request) -> str:
    """Return the trusted client IP for rate-limit keying and audit records.

    Order: CF-Connecting-IP when the peer is a Cloudflare edge → the peer
    (request.client.host) → "anon" when no peer is available.
    """
    peer = request.client.host if request.client else None
    cf = request.headers.get("cf-connecting-ip")
    if cf and cf.strip() and from_cloudflare(peer):
        return cf.strip()
    return peer or "anon"


def rate_key(ip: str | None) -> str:
    """The rate-limit bucket of a client IP (task 06aca2a7, a48 review).

    An IPv6 client usually controls a whole /64, so keying on the full
    address let it rotate past every limit. IPv6 keys on its /64, an
    IPv4-mapped IPv6 address on its IPv4 address, IPv4 on itself. Audit rows
    keep the full address; only the limiter buckets are coarser."""
    if not ip or ip == "anon":
        return "anon"
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)
