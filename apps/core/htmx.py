"""How pages and HTMX work together here.

**Every page is a page first.** Links and forms are ordinary HTML and work with
JavaScript off. ``hx-boost`` on the body turns them into requests that replace
only ``#main-content``; nothing may depend on that having happened.

**One template, two shells.** A page extends ``base_template``, never a named
file. The context processor picks ``base.html`` for a browser and
``partial.html`` for HTMX, so a boosted response never nests a second header.

**Partials.** A response that replaces less than the page lives in a template
whose name starts with ``_`` beside the page that uses it, and sets its own
``hx-target``.

**Unsafe requests carry a token.** Every POST form contains ``{% csrf_token %}``.
HTMX submits the form's own fields, so no header configuration is needed, and a
control outside a form may not send an unsafe request.

**Errors are shown.** The swap configuration in ``base.html`` swaps 4xx and 5xx
responses too, so a refused form comes back with its reasons.

**Alpine.js is not used.** Its standard build evaluates expressions found in
attributes, which the production policy (``script-src 'self'``) forbids. Small
behaviour goes in ``static/js/app.js``; anything with state is rendered by the
server.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.cache import patch_vary_headers


def is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


class HtmxMiddleware:
    """Keep boosted navigation and the browser's own behaviour in agreement."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        # The same address has two representations. Without this a cached partial
        # could be shown as a whole page.
        patch_vary_headers(response, ["HX-Request"])
        if (
            is_htmx(request)
            and response.status_code in {301, 302, 303}
            and urlsplit(response["Location"]).path
            in {settings.LOGIN_URL, reverse("two-factor-verify")}
        ):
            # Signing in changes the header as well as the content. Followed
            # silently, the sign-in form would appear under a signed-in menu.
            location = response["Location"]
            replacement = HttpResponse(status=204, headers={"HX-Redirect": location})
            replacement.cookies = response.cookies
            return replacement
        return response
