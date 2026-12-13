"""User-owned display names and form choices."""

from typing import Any

from .blind_index import SearchKey, blind_index
from .searchable import normalize_name


def name_index(model: Any, name: str, user: Any, key: SearchKey | bytes) -> str:
    return blind_index(
        "identifier", f"{model._meta.label_lower}:{normalize_name(name)}", user_id=user.pk, key=key
    )


def named_choices(form: Any, key: bytes) -> Any:
    def label(item: Any) -> str:
        name = item.read_field("name_encrypted", key=key)
        suffix = getattr(item, "last_four", "")
        return f"{name} · {suffix}" if suffix else str(name)

    for field in form.fields.values():
        if hasattr(field, "label_from_instance"):
            field.label_from_instance = label
    return form
