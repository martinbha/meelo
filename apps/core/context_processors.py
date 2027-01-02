from django.http import HttpRequest

from .htmx import is_htmx


def htmx_template(request: HttpRequest) -> dict[str, str]:
    """Select a content-only template base for boosted HTMX navigation."""

    return {"base_template": "partial.html" if is_htmx(request) else "base.html"}
