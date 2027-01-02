"""The transaction page explains a transaction: its postings, sources and category."""

from __future__ import annotations

from typing import Any

import pytest
from django.urls import reverse

from apps.categorization.models import Category
from apps.categorization.services import set_category_manually
from apps.ledger.models import LedgerEntry
from apps.observations.models import ImportedObservation
from apps.reconciliation.models import ReconciliationMatch
from tests.factories import make_account, make_document, make_transaction, make_user
from tests.test_new_transaction_categories import enter, make_category, make_rule
from tests.test_pipeline_failure_modes import worker_user as worker_user
from tests.test_setup_pages import add_account

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(worker_user: Any, client: Any) -> Any:
    client.force_login(worker_user)
    return worker_user


def page(client: Any, row: Any) -> Any:
    return client.get(reverse("transaction-detail", args=[row.pk]))


def test_both_ledger_legs_are_shown_with_their_accounts(owner: Any, client: Any) -> None:
    account = add_account(client, "Salary account", opening_balance="2400000")
    row = account.canonical_transactions.get()

    response = page(client, row)

    legs = response.context["legs"]
    assert {(leg.account_name, leg.entry_type) for leg in legs} == {
        ("Salary account", "Debit"),
        ("Opening balances", "Credit"),
    }
    assert {leg.amount.amount_minor for leg in legs} == {2_400_000}
    assert LedgerEntry.objects.count() == 2
    assert "Salary account" in response.content.decode()


def test_sources_and_matches_are_linked(owner: Any, client: Any) -> None:
    row = make_transaction(owner, make_account(owner))
    document = make_document(owner)
    linked, other = (
        ImportedObservation.objects.create(
            user=owner,
            source_document=document,
            row_index=index,
            import_key=f"detail-{index}",
            occurred_at="2026-08-07",
            amount_encrypted="100:KRW",
            merchant_raw_encrypted="Cafe",
            canonical_transaction=row if index == 0 else None,
        )
        for index in range(2)
    )
    match = ReconciliationMatch.objects.create(
        user=owner,
        left_observation=linked,
        right_observation=other,
        match_type="duplicate_observation",
    )

    response = page(client, row)
    body = response.content.decode()

    assert [item["observation"] for item in response.context["sources"]] == [linked]
    assert reverse("observation-review", args=[document.pk]) in body
    assert reverse("match-detail", args=[match.pk]) in body


def test_category_history_lists_each_change_and_why(owner: Any, client: Any) -> None:
    coffee, gifts = make_category(owner, "Coffee"), make_category(owner, "Gifts")
    make_rule(owner, coffee, "cafe seoul", "merchant_exact")
    row = enter(client, make_account(owner))
    set_category_manually(transaction_id=row.pk, user=owner, category=gifts)
    set_category_manually(transaction_id=row.pk, user=owner, category=None)
    Category.objects.filter(pk=gifts.pk).update(name_encrypted="Presents")

    history = page(client, row).context["history"]

    assert [(item.category, item.source) for item in history] == [
        ("Coffee", "Merchant rule"),
        ("Presents", "Chosen by you"),
        ("Uncategorized", "Chosen by you"),
    ]


def test_another_users_transaction_is_not_found(owner: Any, client: Any) -> None:
    other = make_user()
    assert page(client, make_transaction(other, make_account(other))).status_code == 404
