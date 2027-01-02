"""Walking one user's category tree without a query per level."""

from __future__ import annotations

from typing import Any

from .models import Category


def children_by_parent(user: Any) -> dict[Any, list[Any]]:
    """Each category's direct children, by identifier. Roots are under ``None``."""

    children: dict[Any, list[Any]] = {}
    for pk, parent_id in Category.objects.filter(user_id=user.pk).values_list("pk", "parent_id"):
        children.setdefault(parent_id, []).append(pk)
    return children


def descendants(children: dict[Any, list[Any]], category_id: Any) -> set[Any]:
    """A category and everything beneath it, from an already loaded tree."""

    found: set[Any] = set()
    pending = [category_id]
    while pending:
        current = pending.pop()
        if current not in found:
            found.add(current)
            pending.extend(children.get(current, ()))
    return found


def with_descendants(user: Any, category_id: Any) -> set[Any]:
    """A category and everything filed beneath it."""

    return descendants(children_by_parent(user), category_id)
