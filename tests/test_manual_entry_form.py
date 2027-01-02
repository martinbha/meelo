"""Manual entry through the real pages: mapping errors, and rows that are history."""

from __future__ import annotations

from typing import Any

import pytest
from django.urls import reverse

from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.observations.forms import ObservationCorrectionForm, ReviewActionForm
from apps.transactions.models import CanonicalTransaction
from tests.factories import make_account, make_transaction
from tests.test_pipeline_failure_modes import worker_user as worker_user


def choices(form: Any, field: str) -> Any:
    return form.fields[field].queryset


pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(worker_user: Any, client: Any, settings: Any) -> Any:
    client.force_login(worker_user)
    return worker_user


def make_card(user: Any, account: FinancialAccount, **values: Any) -> PaymentInstrument:
    return PaymentInstrument.objects.create(
        user=user,
        **{
            "financial_account": account,
            "name_encrypted": "card",
            "name_blind_index": "manual-card",
            "instrument_type": "debit_card",
            "last_four": "1234",
            **values,
        },
    )


def entry(account: FinancialAccount, **values: Any) -> dict[str, Any]:
    return {
        "occurred_at": "2026-08-15",
        "amount": "4200",
        "currency": "KRW",
        "transaction_type": "purchase",
        "financial_account": str(account.pk),
        "merchant": "Cafe",
        **values,
    }


def test_a_card_on_another_account_is_a_field_error(owner: Any, client: Any) -> None:
    first = make_account(owner)
    second = make_account(owner, name_blind_index="second")
    card = make_card(owner, second)

    response = client.post(
        reverse("transaction-new"), entry(first, payment_instrument=str(card.pk))
    )

    assert response.status_code == 200
    assert "payment_instrument" in response.context["form"].errors
    assert not CanonicalTransaction.objects.exists()


@pytest.mark.parametrize("status", ["confirmed", "voided"])
def test_history_is_shown_instead_of_offered_for_editing(
    owner: Any, client: Any, status: str
) -> None:
    account = make_account(owner)
    row = make_transaction(owner, account, status=status)
    edit = reverse("transaction-edit", args=[row.pk])

    response = client.get(edit)
    assert response.status_code == 302
    assert response.url == reverse("transaction-detail", args=[row.pk])
    assert edit not in client.get(reverse("transaction-list")).content.decode()
    assert client.post(edit, entry(account)).status_code == 409
    row.refresh_from_db()
    assert row.amount_encrypted == "100:KRW"


def test_a_draft_keeps_its_deactivated_account(owner: Any, client: Any) -> None:
    account = make_account(owner)
    row = make_transaction(owner, account)
    FinancialAccount.objects.filter(pk=account.pk).update(is_active=False)

    response = client.post(
        reverse("transaction-edit", args=[row.pk]), entry(account, merchant="Corrected")
    )

    assert response.status_code == 302
    new = client.post(reverse("transaction-new"), entry(account))
    assert "financial_account" in new.context["form"].errors


def test_review_pickers_offer_only_active_accounts_and_cards(owner: Any) -> None:
    active = make_account(owner)
    closed = make_account(owner, name_blind_index="closed", is_active=False)
    card = make_card(owner, active, is_active=False)

    form = ObservationCorrectionForm(user=owner)
    assert list(choices(form, "financial_account_guess")) == [active]
    assert not choices(form, "payment_instrument_guess").exists()
    assert list(choices(ReviewActionForm(user=owner), "financial_account")) == [active]

    kept = ObservationCorrectionForm(
        user=owner,
        initial={"financial_account_guess": closed.pk, "payment_instrument_guess": card.pk},
    )
    assert closed in choices(kept, "financial_account_guess")
    assert card in choices(kept, "payment_instrument_guess")
