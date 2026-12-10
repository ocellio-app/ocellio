"""AUTH-02/SW-10: real_client_ip believes CF-Connecting-IP only from a
Cloudflare edge; from anyone else the peer is the client. Rate-limit keys and
audit IPs come from here, so a direct caller of the origin must not be able
to pick their own IP. Degrades safely to "anon".
"""
from __future__ import annotations

from pathlib import Path

from starlette.requests import Request

from ocellio.client_ip import from_cloudflare, real_client_ip

CF_EDGE = "162.158.0.10"        # inside 162.158.0.0/15
CF_EDGE_V6 = "2400:cb00::1"     # inside 2400:cb00::/32


def _request(headers: dict[str, str] | None = None,
             client: tuple[str, int] | None = ("203.0.113.7", 54321)) -> Request:
    """Build a minimal ASGI http Request. `client` is the peer that surfaces
    as request.client.host; pass None to simulate a missing peer."""
    scope = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode())
                    for k, v in (headers or {}).items()],
        "client": client,
    }
    return Request(scope)


def test_cf_header_counts_when_the_request_came_from_cloudflare():
    req = _request(headers={"cf-connecting-ip": "9.9.9.9", "x-forwarded-for": "1.2.3.4"},
                   client=(CF_EDGE, 1234))
    assert real_client_ip(req) == "9.9.9.9"


def test_cf_header_from_anyone_else_is_ignored():
    # A direct caller of the origin sets the header to pick its own key.
    req = _request(headers={"cf-connecting-ip": "9.9.9.9"}, client=("203.0.113.7", 1234))
    assert real_client_ip(req) == "203.0.113.7"


def test_cf_header_from_the_private_proxy_is_ignored():
    # The proxy hop itself is private; uvicorn resolves it via X-Forwarded-For
    # before this runs, so a private peer here means "not from Cloudflare".
    req = _request(headers={"cf-connecting-ip": "9.9.9.9"}, client=("172.18.0.5", 1234))
    assert real_client_ip(req) == "172.18.0.5"


def test_cf_header_is_stripped_and_ipv6_edges_count():
    assert real_client_ip(_request(headers={"cf-connecting-ip": "  9.9.9.9  "},
                                   client=(CF_EDGE, 1))) == "9.9.9.9"
    assert real_client_ip(_request(headers={"cf-connecting-ip": "2001:db8::7"},
                                   client=(CF_EDGE_V6, 1))) == "2001:db8::7"


def test_from_cloudflare_ranges_and_bad_input():
    assert from_cloudflare(CF_EDGE) and from_cloudflare(CF_EDGE_V6)
    assert from_cloudflare("::ffff:162.158.0.10")          # IPv4-mapped
    assert not from_cloudflare("203.0.113.7")
    assert not from_cloudflare("testclient") and not from_cloudflare(None)


def test_falls_back_to_peer_without_cf_header():
    req = _request(headers={"x-forwarded-for": "1.2.3.4"}, client=("198.51.100.2", 4444))
    assert real_client_ip(req) == "198.51.100.2"


def test_falls_back_to_anon_without_client():
    assert real_client_ip(_request(headers={}, client=None)) == "anon"


def test_container_trusts_proxy_headers_only_from_private_networks():
    dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text()
    assert '"--forwarded-allow-ips", "*"' not in dockerfile
    assert ('FORWARDED_ALLOW_IPS="127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"'
            in dockerfile)
