"""Confirming through the browser moves the balances a person would work out by hand.

Each case starts from a known opening balance and ends on the accounts page's own
figures, because a posted entry nobody sees in a balance is the bug this prevents.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.urls import reverse

from apps.financial_accounts.models import FinancialAccount
from apps.ledger.balances import financial_account_balances
from apps.ledger.models import LedgerEntry
from apps.ledger.posting import transaction_net_minor
from apps.transactions.models import CanonicalTransaction
from tests.test_pipeline_failure_modes import worker_user as worker_user
from tests.test_setup_pages import add_account, card_data, data_key, post

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(worker_user: Any, client: Any, settings: Any) -> Any:
    settings.FIELD_ENCRYPTION_REQUIRED = True
    client.force_login(worker_user)
    return worker_user


@pytest.fixture
def bank(owner: Any, client: Any) -> FinancialAccount:
    return add_account(client, "Bank", opening_balance="100000")


def record(client: Any, account: FinancialAccount, kind: str, amount: int, **values: Any) -> Any:
    response = client.post(
        reverse("transaction-new"),
        {
            "occurred_at": "2026-08-15",
            "amount": str(amount),
            "currency": "KRW",
            "transaction_type": kind,
            "financial_account": account.pk,
            "merchant": "Corner Cafe",
            "confirm": "1",
            **values,
        },
        follow=True,
    )
    assert response.status_code == 200, response.context["form"].errors
    return CanonicalTransaction.objects.latest("created_at")


def balance(owner: Any, account: FinancialAccount) -> int:
    return financial_account_balances(owner, data_key=data_key(owner)).get(account.pk, {})["KRW"]


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("purchase", 94_700), ("fee", 94_700), ("income", 105_300), ("refund", 105_300)],
)
def test_a_confirmed_entry_moves_its_account(
    owner: Any, client: Any, bank: FinancialAccount, kind: str, expected: int
) -> None:
    transaction = record(client, bank, kind, 5_300)

    assert transaction.status == CanonicalTransaction.Status.CONFIRMED
    assert balance(owner, bank) == expected
    assert transaction_net_minor(transaction, data_key=data_key(owner)) == 0
    assert f"{expected:,}" in client.get(reverse("financial-account-list")).content.decode()


@pytest.mark.parametrize(
    ("kind", "other_type"),
    [("internal_transfer", "savings"), ("bank_transfer", "savings"), ("cash_withdrawal", "cash")],
)
def test_money_moved_between_accounts_leaves_one_and_reaches_the_other(
    owner: Any, client: Any, bank: FinancialAccount, kind: str, other_type: str
) -> None:
    other = add_account(client, "Other", account_type=other_type, opening_balance="1000")

    record(client, bank, kind, 30_000, transfer_account=other.pk)

    assert (balance(owner, bank), balance(owner, other)) == (70_000, 31_000)


def test_a_withdrawal_finds_the_only_cash_account_by_itself(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    cash = add_account(client, "Wallet", account_type="cash")

    record(client, bank, "cash_withdrawal", 20_000)

    assert (balance(owner, bank), balance(owner, cash)) == (80_000, 20_000)


def test_a_credit_purchase_is_owed_until_the_card_is_paid(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    response = post(
        client,
        "instrument-new",
        card_data(new_liability_name="Card debt", settlement_account=bank.pk),
    )
    assert response.status_code == 302
    card = owner.payment_instruments.get()
    debt = card.financial_account

    record(client, debt, "purchase", 42_000, payment_instrument=card.pk)
    assert (balance(owner, bank), balance(owner, debt)) == (100_000, 42_000)

    # Read from the bank's screen, then from the card's: both pay the same debt.
    record(client, bank, "credit_card_payment", 30_000)
    record(client, debt, "credit_card_payment", 12_000, payment_instrument=card.pk)
    assert (balance(owner, bank), balance(owner, debt)) == (58_000, 0)


def test_a_draft_says_what_it_needs_and_confirms_once_it_has_it(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    draft = record(client, bank, "internal_transfer", 30_000)
    url = reverse("transaction-detail", args=[draft.pk])
    assert draft.status == CanonicalTransaction.Status.DRAFT
    assert balance(owner, bank) == 100_000
    assert "Choose the account the money was moved to." in client.get(url).content.decode()

    savings = add_account(client, "Savings", account_type="savings")
    CanonicalTransaction.objects.filter(pk=draft.pk).update(transfer_account=savings)
    for _ in range(2):
        client.post(reverse("transaction-confirm", args=[draft.pk]))

    assert (balance(owner, bank), balance(owner, savings)) == (70_000, 30_000)
    assert LedgerEntry.objects.filter(transaction=draft).count() == 2


def test_saving_a_draft_changes_no_balance_until_all_are_confirmed(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    for amount in (1_000, 2_000):
        client.post(
            reverse("transaction-new"),
            {
                "occurred_at": "2026-08-15",
                "amount": str(amount),
                "currency": "KRW",
                "transaction_type": "purchase",
                "financial_account": bank.pk,
            },
        )
    record(client, bank, "unknown", 500)
    assert balance(owner, bank) == 100_000
    assert "3 drafts not included" in client.get(reverse("transaction-list")).content.decode()

    response = client.post(reverse("drafts-confirm"), follow=True)

    assert balance(owner, bank) == 97_000
    shown = [str(message) for message in response.context["messages"]]
    assert shown[0] == "2 transaction(s) confirmed."
    assert shown[1].startswith("1 draft(s) need more detail.")


def test_deleting_a_confirmed_entry_puts_the_balance_back(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    from apps.transactions.deletion import delete_transaction

    transaction = record(client, bank, "purchase", 5_300)
    delete_transaction(transaction.pk, user=owner, confirmed=True, data_key=data_key(owner))

    assert balance(owner, bank) == 100_000


def test_another_users_draft_cannot_be_confirmed(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    from tests.factories import make_account, make_transaction, make_user

    stranger = make_user(email="posting-stranger@example.com")
    theirs = make_transaction(stranger, make_account(stranger))

    assert client.post(reverse("transaction-confirm", args=[theirs.pk])).status_code == 404
    client.post(reverse("drafts-confirm"))
    theirs.refresh_from_db()
    assert theirs.status == CanonicalTransaction.Status.DRAFT


def test_the_list_decrypts_one_page_whatever_the_history(
    owner: Any, client: Any, bank: FinancialAccount, monkeypatch: Any
) -> None:
    from apps.transactions import views

    for _ in range(5):
        record(client, bank, "purchase", 100)
    monkeypatch.setattr(views, "PAGE_SIZE", 2)
    original = views.read_money
    read: list[Any] = []

    def counting(transaction: Any, *args: Any, **kwargs: Any) -> Any:
        read.append(transaction.pk)
        return original(transaction, *args, **kwargs)

    monkeypatch.setattr(views, "read_money", counting)
    first = client.get(reverse("transaction-list"))
    assert len(read) == len(first.context["transactions"]) == 2

    seen = [
        row.pk
        for number in (1, 2, 3)
        for row in client.get(reverse("transaction-list"), {"page": number}).context["transactions"]
    ]
    # Five entries and the opening balance, each shown once.
    assert len(seen) == len(set(seen)) == 6


def test_a_parent_budget_includes_its_subcategories(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    def category(name: str, **values: Any) -> Any:
        response = post(
            client, "category-new", {"name": name, "category_type": "expense", **values}
        )
        assert response.status_code == 302, response.context["form"].errors
        return owner.categories.latest("created_at")

    food = category("Food", monthly_budget="50000", budget_currency="KRW")
    dining = category("Dining", parent=food.pk)
    cafes = category("Cafes", parent=dining.pk)
    for filed_under, amount in ((food, 1_000), (dining, 20_000), (cafes, 4_000)):
        record(client, bank, "purchase", amount, category=filed_under.pk)

    response = client.get(reverse("report-overview"), {"year": 2026, "month": 8})

    [(name, spent, limit, left)] = response.context["budgets"]
    assert name == "Food"
    assert (spent.amount_minor, limit.amount_minor, left.amount_minor) == (25_000, 50_000, 25_000)
