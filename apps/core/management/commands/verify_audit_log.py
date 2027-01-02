"""Check every user's audit log for entries changed or removed outside the app."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError

from apps.core.audit import verify_audit_chain
from apps.core.management.selection import selected_users


class Command(BaseCommand):
    help = "Verify the audit log's digest chain, failing when any user's is broken."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--email", help="Check one user only.")

    def handle(self, *args: Any, **options: Any) -> None:
        checked = broken = 0
        for user in selected_users(options["email"]):
            checked += 1
            if not verify_audit_chain(user):
                broken += 1
                # The identifier rather than the address: this output is logged.
                self.stderr.write(f"Audit log broken for user {user.pk}.")
        if broken:
            raise CommandError(f"{broken} of {checked} audit log(s) were altered.")
        self.stdout.write(f"{checked} audit log(s) intact.")
