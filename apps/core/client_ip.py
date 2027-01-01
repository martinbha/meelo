"""Which address a request really came from, when a proxy stands in front.

Behind Caddy every request's ``REMOTE_ADDR`` is Caddy's own. Counting failed
logins against that address counts everybody together, so five bad guesses from
anywhere would lock out the one person the system is for.

``X-Forwarded-For`` carries the real address, and anybody can also send one of
their own. What makes it usable is reading from the right-hand end: each proxy
appends the address it actually saw, so only the entries our own proxies added
can be believed. ``TRUSTED_PROXY_COUNT`` says how many that is, and zero means
the header is ignored entirely.
"""

from __future__ import annotations

from ipaddress import ip_address

from django.conf import settings
from django.http import HttpRequest


def client_ip(request: HttpRequest) -> str:
    """The client's address as our outermost trusted proxy saw it."""

    remote = str(request.META.get("REMOTE_ADDR") or "")
    trusted = int(getattr(settings, "TRUSTED_PROXY_COUNT", 0))
    if trusted < 1:
        return remote
    hops = [
        hop.strip() for hop in str(request.META.get("HTTP_X_FORWARDED_FOR", "")).split(",") if hop
    ]
    if len(hops) < trusted:
        return remote
    try:
        return str(ip_address(hops[-trusted]))
    except ValueError:
        return remote
