"""Setting up accounts, cards and categories through the pages a person uses."""

from __future__ import annotations

from typing import Any

import pytest
from django.urls import reverse

from apps.core.crypto import is_encrypted_value
from apps.core.key_management import get_user_data_key, load_master_key
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.ledger.chart import ensure_ledger_account_for
from tests.test_pipeline_failure_modes import worker_user as worker_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(worker_user: Any, client: Any, settings: Any) -> Any:
    settings.FIELD_ENCRYPTION_REQUIRED = True
    client.force_login(worker_user)
    return worker_user


def data_key(user: Any) -> bytes:
    return get_user_data_key(user=user, actor=user, master_key=load_master_key())


def post(client: Any, name: str, data: dict[str, Any], *args: Any) -> Any:
    return client.post(reverse(name, args=args), data)


def account_data(name: str = "Everyday", **values: Any) -> dict[str, Any]:
    return {
        "name": name,
        "institution": "KB",
        "account_type": "checking",
        "currency": "KRW",
        "is_active": "on",
        **values,
    }


def add_account(client: Any, name: str = "Everyday", **values: Any) -> FinancialAccount:
    response = post(client, "financial-account-new", account_data(name, **values))
    assert response.status_code == 302, response.context["form"].errors
    return FinancialAccount.objects.order_by("-created_at").first()


def card_data(**values: Any) -> dict[str, Any]:
    return {
        "name": "Card",
        "issuer": "KB국민카드",
        "instrument_type": "credit_card",
        "last_four": "1234",
        "is_active": "on",
        **values,
    }


def test_an_account_is_stored_encrypted_and_indexed(owner: Any, client: Any) -> None:
    account = add_account(client)

    assert is_encrypted_value(account.name_encrypted)
    assert is_encrypted_value(account.institution_encrypted)
    assert account.name_blind_index and account.institution_blind_index
    assert "Everyday" in client.get(reverse("financial-account-list")).content.decode()


def test_a_duplicate_name_is_reported_on_the_name_field(owner: Any, client: Any) -> None:
    add_account(client)
    response = post(client, "financial-account-new", account_data("everyday "))

    assert response.context["form"].errors["name"] == ["This name is already in use."]
    assert FinancialAccount.objects.count() == 1


@pytest.mark.parametrize(
    ("kind", "account_type", "settlement_type", "field"),
    [
        ("debit_card", "credit_card_liability", None, "financial_account"),
        ("credit_card", "checking", None, "financial_account"),
        ("credit_card", "credit_card_liability", "loan", "settlement_account"),
        ("debit_card", "checking", "savings", "settlement_account"),
    ],
)
def test_a_bad_mapping_is_reported_on_its_own_field(
    owner: Any,
    client: Any,
    kind: str,
    account_type: str,
    settlement_type: str | None,
    field: str,
) -> None:
    data = card_data(
        instrument_type=kind,
        financial_account=add_account(client, "Main", account_type=account_type).pk,
    )
    if settlement_type:
        data["settlement_account"] = add_account(client, "Other", account_type=settlement_type).pk

    response = post(client, "instrument-new", data)

    assert list(response.context["form"].errors) == [field]
    assert not PaymentInstrument.objects.exists()


def test_a_renamed_account_takes_its_ledger_with_it(owner: Any, client: Any) -> None:
    first = add_account(client, "Old")
    key = data_key(owner)
    ledger = ensure_ledger_account_for(first, name="Old", data_key=key)
    post(client, "financial-account-edit", account_data("New"), first.pk)
    second = add_account(client, "Old")
    other = ensure_ledger_account_for(second, name="Old", data_key=key)

    ledger.refresh_from_db()
    assert ledger.read_field("name_encrypted", key=key) == "New"
    assert other.pk != ledger.pk
