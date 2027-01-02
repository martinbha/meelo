"""Give every form control the framework's class, in one place.

Forms here are rendered with ``{{ form.as_p }}``. Setting the class as each
widget is rendered keeps styling out of the forms and out of the templates.
"""

from __future__ import annotations

from typing import Any

from django.forms.renderers import DjangoTemplates
from django.http import HttpRequest


def control_class(widget: dict[str, Any]) -> str:
    """The Bootstrap class for one rendered control, or none for its container."""

    kind = widget.get("type", "")
    if kind == "hidden" or "optgroups" in widget and kind in {"radio", "checkbox"}:
        return ""
    if kind in {"checkbox", "radio"}:
        return "form-check-input"
    return "form-select" if kind == "select" or "optgroups" in widget else "form-control"


class BootstrapRenderer(DjangoTemplates):
    def render(
        self, template_name: str, context: dict[str, Any], request: HttpRequest | None = None
    ) -> str:
        widget = context.get("widget")
        if isinstance(widget, dict):
            attrs = widget.setdefault("attrs", {})
            added = control_class(widget)
            if added and added not in str(attrs.get("class", "")).split():
                attrs["class"] = f"{attrs.get('class', '')} {added}".strip()
        return super().render(template_name, context, request)
