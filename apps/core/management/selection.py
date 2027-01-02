"""Which users a maintenance command works on."""

from __future__ import annotations

from typing import Any

from django.core.management.base import CommandError

from apps.users.models import User


def selected_users(email: str | None) -> Any:
    """Everyone in a stable order, or the one user ``--email`` names."""

    users = User.objects.order_by("email")
    if not email:
        return users
    users = users.filter(email=email.strip().lower())
    if not users.exists():
        raise CommandError(f"No user exists for {email}.")
    return users
