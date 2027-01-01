"""Decisions a person made must survive whatever runs after them.

Each test here is a case where the system accepted an answer and then quietly
did something else: an older rule beating a newer one, a hand-picked category
overwritten, a row merged into nothing, a deleted event resurrected as deleted.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from apps.categorization.engine import CategorySource, classify
from apps.categorization.models import Category
from apps.categorization.rule_creation import create_rule_from_correction
from apps.core.errors import ConflictError
from apps.observations.models import ImportedObservation
from apps.observations.review import (
    ObservationActionError,
    accept_observation,
    correct_observation,
    merge_observations,
    reject_observation,
)
from apps.parsing.contracts import TransactionDirection
from apps.reconciliation.refunds import confirm_refund_match
from apps.reconciliation.services import confirm_duplicate_match, record_match
from apps.transactions.deletion import delete_transaction
from apps.transactions.models import CanonicalTransaction
from apps.transactions.services import create_manual_transaction, update_manual_transaction
from tests.factories import make_account, make_user
from tests.test_idempotency import KEY, parsed, seed

pytestmark = pytest.mark.django_db

MERCHANT = "스타벅스"


@pytest.fixture
def owner() -> Any:
    return make_user(email="decisions@example.com")


@pytest.fixture
def account(owner: Any) -> Any:
    return make_account(owner)


def category(owner: Any, name: str) -> Category:
    return Category.objects.create(
        user=owner,
        name_encrypted=name,
        name_blind_index=name,
        category_type=Category.CategoryType.EXPENSE,
    )


def details(owner: Any, account: Any, **overrides: Any) -> dict[str, Any]:
    return {
        "user": owner,
        "occurred_at": date(2026, 8, 1),
        "amount_minor": 100,
        "currency": "KRW",
        "transaction_type": "purchase",
        "financial_account": account,
        "merchant": MERCHANT,
        "data_key": KEY,
        "blind_index_key": KEY,
        **overrides,
    }


def rule(owner: Any, transaction: Any, chosen: Category, **options: Any) -> None:
    create_rule_from_correction(
        user=owner,
        transaction=transaction,
        category=chosen,
        scope="merchant",
        blind_index_key=KEY,
        encryption_key=KEY,
        merchant=MERCHANT,
        **options,
    )


def accept(owner: Any, observation: Any, account: Any) -> CanonicalTransaction:
    return accept_observation(
        observation.pk,
        user=owner,
        data_key=KEY,
        financial_account=account,
        transaction_type="purchase",
        confirmed=True,
    )


def test_the_newest_of_two_equal_rules_applies(owner: Any, account: Any) -> None:
    corrected = create_manual_transaction(**details(owner, account))
    rule(owner, corrected, category(owner, "dining"))
    groceries = category(owner, "groceries")
    rule(owner, corrected, groceries)

    later = create_manual_transaction(**details(owner, account))

    assert classify(later, user=owner).category == groceries


def test_a_hand_picked_category_survives_a_rule_applied_backwards(owner: Any, account: Any) -> None:
    mine = category(owner, "mine")
    chosen = create_manual_transaction(**details(owner, account, category=mine))
    other = create_manual_transaction(**details(owner, account))

    rule(owner, other, category(owner, "other"), apply_to_existing=True)

    chosen.refresh_from_db()
    assert chosen.category == mine
    assert chosen.category_source == CategorySource.MANUAL_OVERRIDE


def test_editing_records_a_changed_category_and_leaves_an_unchanged_one(
    owner: Any, account: Any
) -> None:
    guessed = category(owner, "guessed")
    draft = create_manual_transaction(**details(owner, account))
    CanonicalTransaction.objects.filter(pk=draft.pk).update(
        category=guessed, category_source=CategorySource.PARSER
    )

    same = update_manual_transaction(draft.pk, **details(owner, account, category=guessed))
    assert same.category_source == CategorySource.PARSER

    cleared = update_manual_transaction(draft.pk, **details(owner, account))
    assert cleared.category is None
    assert cleared.category_source == CategorySource.MANUAL_OVERRIDE


def test_a_refund_keeps_its_purchases_category_and_stays_findable(owner: Any, account: Any) -> None:
    purchase = seed(owner, parsed())[0]
    refund = seed(owner, parsed(direction=TransactionDirection.CREDIT), sha="5" * 64)[0]
    coat = category(owner, "coat")
    ImportedObservation.objects.filter(pk__in=[purchase.pk, refund.pk]).update(
        financial_account_guess=account, category_guess=coat, merchant_blind_index="1:abc"
    )
    match = record_match(
        user=owner,
        left_observation_id=purchase.pk,
        right_observation_id=refund.pk,
        match_type="refund_match",
        score=90,
    )

    transaction = confirm_refund_match(match.pk, user=owner, data_key=KEY)

    assert transaction.merchant_blind_index == "1:abc"
    decision = classify(transaction, user=owner)
    assert (decision.category, decision.source) == (coat, CategorySource.REFUND_PURCHASE)


def test_accepting_a_row_again_after_deletion_records_a_live_event(
    owner: Any, account: Any
) -> None:
    observation = seed(owner, parsed())[0]
    first = accept(owner, observation, account)
    delete_transaction(first.pk, user=owner, confirmed=True, data_key=KEY)

    second = accept(owner, observation, account)

    assert second.pk != first.pk
    assert second.status == CanonicalTransaction.Status.DRAFT
    assert accept(owner, observation, account).pk == second.pk
    first.refresh_from_db()
    assert first.status == CanonicalTransaction.Status.VOIDED


def test_an_accepted_row_cannot_drift_from_its_transaction(owner: Any, account: Any) -> None:
    observation = seed(owner, parsed())[0]
    accept(owner, observation, account)

    with pytest.raises(ConflictError):
        correct_observation(
            observation.pk,
            user=owner,
            data_key=KEY,
            key_version=1,
            corrections={"amount_minor": 999},
        )


def test_a_row_cannot_be_merged_into_itself_by_its_text_identifier(owner: Any) -> None:
    observation = seed(owner, parsed())[0]

    with pytest.raises(ObservationActionError):
        merge_observations(
            user=owner, winner_id=observation.pk, duplicate_ids=[str(observation.pk)]
        )


def test_a_rejected_row_cannot_swallow_a_live_one(owner: Any) -> None:
    rejected = seed(owner, parsed())[0]
    live = seed(owner, parsed(), sha="4" * 64)[0]
    match = record_match(
        user=owner,
        left_observation_id=rejected.pk,
        right_observation_id=live.pk,
        match_type="duplicate_observation",
        score=90,
    )
    reject_observation(rejected.pk, user=owner)

    with pytest.raises(ConflictError):
        confirm_duplicate_match(match.pk, user=owner, winner_id=rejected.pk)

    live.refresh_from_db()
    assert live.is_open


def test_a_malformed_merge_identifier_is_a_message_not_a_crash(owner: Any, client: Client) -> None:
    observation = seed(owner, parsed())[0]
    client.force_login(owner)

    response = client.post(
        reverse("observation-action", kwargs={"pk": observation.pk, "action": "merge"}),
        {"duplicate_ids": "not-an-identifier"},
    )

    assert response.status_code == 302
