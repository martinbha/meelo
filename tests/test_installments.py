"""Installments from acceptance to payoff, with the totals worked out by hand.

A 600,000 purchase over six months: 600,000 of spending on the day, nothing
more in any later month, and a card balance that falls as payments arrive.
"""

from __future__ import annotations

from datetime import date
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps as django_apps
from django.db import connection
from django.urls import reverse

from apps.core.errors import ApplicationError
from apps.core.key_management import get_user_data_key, load_master_key
from apps.core.value_objects import Money
from apps.instruments.models import PaymentInstrument
from apps.ledger.balances import financial_account_balances
from apps.observations.models import ImportedObservation
from apps.observations.review import accept_observation
from apps.reconciliation.installments import (
    apply_payment,
    available_payments,
    cancel_plan,
    create_plan,
    plan_state,
)
from apps.reconciliation.models import InstallmentPlan
from apps.reports.spending import monthly_spending
from apps.transactions.deletion import delete_transaction
from apps.transactions.models import CanonicalTransaction
from tests.factories import make_document, make_transaction, make_user
from tests.test_pipeline_failure_modes import worker_user as worker_user
from tests.test_setup_pages import add_account, card_data

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(worker_user: Any, client: Any, settings: Any) -> Any:
    settings.FIELD_ENCRYPTION_REQUIRED = True
    client.force_login(worker_user)
    return worker_user


@pytest.fixture
def key(owner: Any) -> bytes:
    return get_user_data_key(user=owner, actor=owner, master_key=load_master_key())


@pytest.fixture
def card(owner: Any, client: Any) -> PaymentInstrument:
    bank = add_account(client, "Bank")
    response = client.post(
        reverse("instrument-new"),
        card_data(new_liability_name="Card balance", settlement_account=bank.pk),
    )
    assert response.status_code == 302
    return PaymentInstrument.objects.get()


@pytest.fixture
def purchase(owner: Any, card: PaymentInstrument, key: bytes) -> CanonicalTransaction:
    """The purchase as a screenshot produces it: accepted, with six months on it."""

    row = ImportedObservation(
        user=owner,
        source_document=make_document(owner),
        row_index=0,
        import_key="installment-row",
        occurred_at="2026-05-10",
        currency="KRW",
        direction="debit",
        transaction_type_guess="purchase",
        overall_confidence=0.99,
        installment_months=6,
        payment_instrument_guess=card,
        financial_account_guess=card.financial_account,
    )
    row.encrypt_fields(
        {"amount_encrypted": "600000:KRW", "merchant_raw_encrypted": "Laptop shop"}, key=key
    )
    row.save()
    return accept_observation(row.pk, user=owner, data_key=key)


def pay(
    owner: Any, account: Any, key: bytes, amount: int, on: date, **values: Any
) -> CanonicalTransaction:
    row = make_transaction(
        owner,
        account,
        transaction_type="credit_card_payment",
        occurred_at=on,
        amount_encrypted=f"{amount}:KRW",
        merchant_encrypted="",
        merchant_blind_index="",
        **values,
    )
    row.encrypt_fields({"amount_encrypted": f"{amount}:KRW"}, key=key)
    row.save()
    return row


def owed(owner: Any, card: PaymentInstrument, key: bytes) -> int:
    balances = financial_account_balances(owner, data_key=key)
    return balances.get(card.financial_account_id, {}).get("KRW", 0)


def spent(owner: Any, key: bytes, month: int) -> int:
    return (
        monthly_spending(owner, year=2026, month=month, data_key=key)
        .totals("KRW")
        .net_spending_minor
    )


def apply(plan: InstallmentPlan, payment: Any, amount: int, key: bytes) -> Any:
    return apply_payment(
        plan.pk,
        user=plan.user,
        payment_id=payment.pk,
        amount=Money(amount, "KRW"),
        data_key=key,
    )


def state_of(plan: InstallmentPlan, key: bytes) -> Any:
    return plan_state(InstallmentPlan.objects.get(pk=plan.pk), data_key=key)


def test_accepting_an_installment_row_starts_a_plan(
    owner: Any, purchase: CanonicalTransaction, key: bytes
) -> None:
    plan = InstallmentPlan.objects.get()
    assert (plan.purchase, plan.months) == (purchase, 6)
    assert purchase.status == CanonicalTransaction.Status.DRAFT
    state = state_of(plan, key)
    assert state.outstanding == Money(600_000, "KRW")
    assert [amount.amount_minor for _, amount in state.upcoming(date(2026, 5, 1))] == [100_000] * 5


def test_payments_reduce_what_is_owed_and_are_never_spending(
    owner: Any, card: PaymentInstrument, purchase: CanonicalTransaction, key: bytes
) -> None:
    plan = InstallmentPlan.objects.get()
    june = pay(owner, card.settlement_account, key, 150_000, date(2026, 6, 25))
    july = pay(owner, card.financial_account, key, 100_000, date(2026, 7, 25))

    apply(plan, june, 100_000, key)
    # The whole 150,000 reached the card; 100,000 of it was this instalment.
    assert owed(owner, card, key) == 450_000
    apply(plan, july, 100_000, key)

    assert owed(owner, card, key) == 350_000
    assert state_of(plan, key).outstanding == Money(400_000, "KRW")
    assert state_of(plan, key).label == "Active"
    assert [spent(owner, key, month) for month in (5, 6, 7)] == [600_000, 0, 0]
    assert card.settlement_account_id
    bank = financial_account_balances(owner, data_key=key)[card.settlement_account_id]
    assert bank == {"KRW": -250_000}


def test_paying_the_rest_settles_the_plan_early(
    owner: Any, card: PaymentInstrument, purchase: CanonicalTransaction, key: bytes
) -> None:
    plan = InstallmentPlan.objects.get()
    apply(plan, pay(owner, card.settlement_account, key, 100_000, date(2026, 6, 25)), 100_000, key)
    rest = pay(owner, card.settlement_account, key, 500_000, date(2026, 7, 2))
    apply(plan, rest, 500_000, key)

    state = state_of(plan, key)
    assert state.label == "Paid off early"
    assert state.upcoming(date(2026, 7, 1)) == []
    assert owed(owner, card, key) == 0
    assert [spent(owner, key, month) for month in (5, 6, 7)] == [600_000, 0, 0]
    with pytest.raises(ApplicationError):
        cancel_plan(plan.pk, user=owner, occurred_at=date(2026, 8, 1), data_key=key)


def test_cancelling_takes_back_only_the_unpaid_part(
    owner: Any, card: PaymentInstrument, purchase: CanonicalTransaction, key: bytes
) -> None:
    plan = InstallmentPlan.objects.get()
    apply(plan, pay(owner, card.settlement_account, key, 100_000, date(2026, 6, 25)), 100_000, key)

    refund = cancel_plan(plan.pk, user=owner, occurred_at=date(2026, 7, 1), data_key=key)

    state = state_of(plan, key)
    assert state.label == "Cancelled"
    assert state.cancelled == Money(500_000, "KRW")
    assert state.outstanding == Money(0, "KRW")
    assert owed(owner, card, key) == 0
    assert [spent(owner, key, month) for month in (5, 6, 7)] == [600_000, 0, -500_000]

    # Withdrawing the refund brings the plan back exactly as it was.
    delete_transaction(refund.pk, user=owner, confirmed=True, data_key=key)
    state = state_of(plan, key)
    assert (state.label, state.outstanding) == ("Active", Money(500_000, "KRW"))
    assert owed(owner, card, key) == 500_000


def test_a_recorded_refund_is_used_rather_than_counted_twice(
    owner: Any, card: PaymentInstrument, purchase: CanonicalTransaction, key: bytes
) -> None:
    plan = InstallmentPlan.objects.get()
    refund = make_transaction(
        owner,
        card.financial_account,
        payment_instrument=card,
        transaction_type="refund",
        occurred_at=date(2026, 6, 1),
        amount_encrypted="600000:KRW",
    )
    cancel_plan(
        plan.pk, user=owner, occurred_at=date(2026, 6, 1), refund_id=refund.pk, data_key=key
    )
    assert CanonicalTransaction.objects.filter(transaction_type="refund").count() == 1
    assert spent(owner, key, 6) == -600_000
    assert owed(owner, card, key) == 0


def test_a_withdrawn_payment_is_owed_again(
    owner: Any, card: PaymentInstrument, purchase: CanonicalTransaction, key: bytes
) -> None:
    plan = InstallmentPlan.objects.get()
    payment = pay(owner, card.settlement_account, key, 100_000, date(2026, 6, 25))
    apply(plan, payment, 100_000, key)
    delete_transaction(payment.pk, user=owner, confirmed=True, data_key=key)
    assert state_of(plan, key).outstanding == Money(600_000, "KRW")
    assert owed(owner, card, key) == 600_000


def test_one_payment_cannot_be_spent_twice(
    owner: Any, card: PaymentInstrument, purchase: CanonicalTransaction, key: bytes
) -> None:
    second = make_transaction(
        owner,
        card.financial_account,
        payment_instrument=card,
        occurred_at=date(2026, 5, 11),
        amount_encrypted="300000:KRW",
    )
    first, other = InstallmentPlan.objects.get(), create_plan(second.pk, user=owner, months=3)
    payment = pay(owner, card.settlement_account, key, 150_000, date(2026, 6, 25))
    apply(first, payment, 100_000, key)

    assert [left for _, left in available_payments(other, data_key=key)] == [Money(50_000, "KRW")]
    with pytest.raises(ApplicationError):
        apply(other, payment, 100_000, key)
    apply(other, payment, 50_000, key)
    # Both purchases, less one payment, however it was divided.
    assert owed(owner, card, key) == 750_000


def test_payments_that_cannot_be_for_this_card_are_refused(
    owner: Any, client: Any, card: PaymentInstrument, purchase: CanonicalTransaction, key: bytes
) -> None:
    plan = InstallmentPlan.objects.get()
    elsewhere = add_account(client, "Other bank")
    too_early = pay(owner, card.settlement_account, key, 100_000, date(2026, 5, 9))
    wrong_bank = pay(owner, elsewhere, key, 100_000, date(2026, 6, 25))
    for payment in (too_early, wrong_bank, purchase):
        with pytest.raises(ApplicationError):
            apply(plan, payment, 100_000, key)
    good = pay(owner, card.settlement_account, key, 900_000, date(2026, 6, 25))
    for amount in (0, 600_001):
        with pytest.raises(ApplicationError):
            apply(plan, good, amount, key)
    # Nothing was posted by any refused attempt.
    assert owed(owner, card, key) == 0


def test_the_pages_run_a_plan_from_start_to_cancellation(
    owner: Any, client: Any, card: PaymentInstrument, purchase: CanonicalTransaction, key: bytes
) -> None:
    plan = InstallmentPlan.objects.get()
    url = reverse("installment-detail", args=[plan.pk])
    payment = pay(owner, card.settlement_account, key, 100_000, date(2026, 6, 25))
    assert url in client.get(reverse("transaction-detail", args=[purchase.pk])).content.decode()

    too_much = {"action": "pay", "payment": str(payment.pk), "amount": "100.5"}
    assert client.post(url, too_much).status_code == 400
    client.post(url, {"action": "pay", "payment": str(payment.pk), "amount": "100000"})
    record = plan.payments.get()
    client.post(url, {"action": "remove", "record": "nonsense"})
    assert plan.payments.count() == 1
    client.post(url, {"action": "remove", "record": str(record.pk)})
    assert not plan.payments.exists()
    client.post(url, {"action": "cancel", "occurred_at": "2026-07-01"})
    assert state_of(plan, key).is_cancelled
    assert "Cancelled" in client.get(url).content.decode()
    assert client.get(reverse("installment-list")).status_code == 200

    client.force_login(make_user())
    assert client.get(url).status_code == 404
    assert client.post(url, {"action": "cancel", "occurred_at": "2026-07-01"}).status_code == 404


def test_a_purchase_can_be_put_on_a_plan_by_hand(
    owner: Any, client: Any, card: PaymentInstrument
) -> None:
    row = make_transaction(owner, card.financial_account, payment_instrument=card)
    client.post(reverse("installment-new", args=[row.pk]), {"months": "1"})
    assert not InstallmentPlan.objects.exists()
    client.post(reverse("installment-new", args=[row.pk]), {"months": "3"})
    client.post(reverse("installment-new", args=[row.pk]), {"months": "12"})
    assert InstallmentPlan.objects.get().months == 3


def test_purchases_accepted_earlier_are_given_their_plan(
    owner: Any, purchase: CanonicalTransaction
) -> None:
    InstallmentPlan.objects.all().delete()
    migration = import_module("apps.reconciliation.migrations.0004_backfill_installment_plans")
    editor = SimpleNamespace(connection=connection)
    migration.create_plans(django_apps, editor)
    migration.create_plans(django_apps, editor)
    assert InstallmentPlan.objects.get().months == 6
