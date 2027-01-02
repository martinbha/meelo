"""What one transaction is made of and where it came from, for its owner to read."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db.models import Q

from apps.categorization.models import Category
from apps.core.models import AuditEvent
from apps.core.selection_labels import readable_encrypted_value
from apps.core.value_objects import Money
from apps.ledger.models import LedgerEntry
from apps.ledger.posting import entry_amount

from .models import CanonicalTransaction

#: Why a transaction has the category it has, in words.
CATEGORY_SOURCE_LABELS: dict[str, str] = {
    "manual_override": "Chosen by you",
    "refund_purchase": "Taken from the refunded purchase",
    "user_rule": "Merchant rule",
    "card_rule": "Card rule",
    "merchant_alias": "Merchant alias",
    "counterparty_rule": "Counterparty rule",
    "prior_confirmation": "Same as last time",
    "parser": "Suggested at import",
    "uncategorized": "Not categorized",
}

CATEGORY_EVENTS = (
    "transaction_created",
    "observation_accepted",
    "category_changed",
    "category_rule_applied",
)


@dataclass(frozen=True, slots=True)
class LedgerLeg:
    """One side of the posting, with the account it landed in."""

    account_name: str
    entry_type: str
    amount: Money
    financial_account_id: Any


@dataclass(frozen=True, slots=True)
class CategoryChange:
    at: datetime
    category: str
    source: str


def ledger_legs(transaction: CanonicalTransaction, *, data_key: bytes) -> list[LedgerLeg]:
    entries = (
        LedgerEntry.objects.filter(transaction=transaction)
        .select_related("account__financial_account", "transaction")
        .order_by("created_at", "-entry_type", "pk")
    )
    legs = []
    for entry in entries:
        account = entry.account
        # The real account's current name where there is one; the ledger's own
        # name for the accounts that exist only in the books.
        named = account.financial_account or account
        legs.append(
            LedgerLeg(
                account_name=readable_encrypted_value(named, "name_encrypted", data_key=data_key)
                or "Account name unavailable",
                entry_type=entry.get_entry_type_display(),
                amount=entry_amount(entry, data_key=data_key),
                financial_account_id=account.financial_account_id,
            )
        )
    return legs


def category_history(
    transaction: CanonicalTransaction, *, user: Any, data_key: bytes
) -> list[CategoryChange]:
    """Every category this transaction has had, oldest first.

    Read from the audit log, which records identifiers and never names. Events
    from before the log recorded a category are left out rather than guessed at.
    """

    events = [
        event
        for event in AuditEvent.objects.filter(
            Q(object_id=transaction.pk) | Q(metadata__canonical_transaction_id=str(transaction.pk)),
            user=user,
            event_type__in=CATEGORY_EVENTS,
        ).order_by("created_at", "id")
        if "category_id" in event.metadata
    ]
    used = {event.metadata["category_id"] for event in events} - {""}
    names = {
        str(category.pk): readable_encrypted_value(category, "name_encrypted", data_key=data_key)
        for category in Category.objects.filter(user=user, pk__in=used)
    }
    return [
        CategoryChange(
            at=event.created_at,
            category=(
                names.get(str(event.metadata["category_id"])) or "A category since removed"
                if event.metadata["category_id"]
                else "Uncategorized"
            ),
            source=CATEGORY_SOURCE_LABELS.get(
                str(event.metadata.get("category_source") or event.metadata.get("source")), ""
            ),
        )
        for event in events
    ]
