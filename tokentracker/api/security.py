"""Checks on where a request to the dashboard or the ingest API comes from."""

from __future__ import annotations

import ipaddress

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# Headers that a reverse proxy (for example Tailscale Serve or Funnel) adds to a request.
PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "tailscale-funnel-request")


def host_name(header: str) -> str:
    """Return the host part of a Host header, in lower case, without the port and the final dot."""
    value = header.strip().lower()
    if value.startswith("["):  # an IPv6 address: [::1]:8765
        value = value[1:].partition("]")[0]
    elif value.count(":") == 1:
        value = value.partition(":")[0]
    return value.rstrip(".")


def is_direct_local(scope_client: tuple[str, int] | None, headers) -> bool:
    """True for a request that a program on this machine sent straight to the server, not through a proxy."""
    try:
        loopback = scope_client is not None and ipaddress.ip_address(scope_client[0]).is_loopback
    except ValueError:
        loopback = False
    return (
        loopback
        and host_name(headers.get("host", "")) in LOOPBACK_HOSTS
        and not any(name in headers for name in PROXY_HEADERS)
    )
