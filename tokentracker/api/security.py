"""Checks that protect the dashboard and the ingest API from other sites.

A web page in a browser can send requests to 127.0.0.1. With DNS rebinding,
such a page can also read the answers, but its requests carry the page's own
host name in the Host header. `HostCheck` refuses every request whose Host is
not a name of this machine, and adds security headers to every response.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import shutil
import subprocess
import time

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse

log = logging.getLogger("tokentracker.api")

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_HOSTS_ENV = "TOKEN_TRACKER_ALLOWED_HOSTS"
# Tailscale can start after the dashboard (at boot). Until its name is known, a request for an unknown host
# makes the server look for the name again, at most this often.
TAILSCALE_RETRY_SECONDS = 60.0
# The dashboard loads its script and styles from /assets and has no inline script or style.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
}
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


def tailscale_dns_name(timeout: float = 3.0) -> str | None:
    """Return the Tailscale DNS name of this machine (`Self.DNSName`), or None."""
    tailscale = shutil.which("tailscale")
    if tailscale is None:
        return None
    try:
        result = subprocess.run([tailscale, "status", "--json"], capture_output=True, timeout=timeout, check=True)
        name = json.loads(result.stdout)["Self"]["DNSName"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(name, str):
        return None
    return host_name(name) or None


def allowed_hosts(bind_host: str, tailscale: str | None) -> frozenset[str]:
    """Return the host names that the server answers to.

    These are the loopback names, the address the server binds to, the
    Tailscale DNS name of this machine, and the names in TOKEN_TRACKER_ALLOWED_HOSTS
    (separated by commas).
    """
    names = set(LOOPBACK_HOSTS)
    if bind_host not in ("", "0.0.0.0", "::"):
        names.add(host_name(bind_host))
    names.update(host_name(name) for name in os.environ.get(ALLOWED_HOSTS_ENV, "").split(",") if name.strip())
    if tailscale:
        names.add(tailscale)
    return frozenset(names)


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


class HostCheck:
    """ASGI middleware: answer 400 to a request with a foreign Host header, and add `SECURITY_HEADERS`."""

    def __init__(self, app, bind_host: str):
        self.app = app
        self.bind_host = bind_host
        self.tailscale = tailscale_dns_name()  # once at start
        self.allowed = allowed_hosts(bind_host, self.tailscale)
        self._retry_at = time.monotonic() + TAILSCALE_RETRY_SECONDS
        if self.tailscale is None:
            log.warning("no Tailscale DNS name found; the dashboard answers only to %s", ", ".join(sorted(self.allowed)))

    async def is_allowed(self, host: str) -> bool:
        if host in self.allowed or self.tailscale is not None or time.monotonic() < self._retry_at:
            return host in self.allowed
        self._retry_at = time.monotonic() + TAILSCALE_RETRY_SECONDS
        self.tailscale = await run_in_threadpool(tailscale_dns_name)
        self.allowed = allowed_hosts(self.bind_host, self.tailscale)
        return host in self.allowed

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = next((value.decode("latin-1") for key, value in scope["headers"] if key == b"host"), "")
        if not await self.is_allowed(host_name(host)):
            await PlainTextResponse("Invalid host header", status_code=400, headers=SECURITY_HEADERS)(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)
