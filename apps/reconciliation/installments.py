"""Installment purchases: counted once when bought, then paid off by card payments.

The purchase is the spending event, on the day it was made. Each month's payment
only reduces what is owed on the card, and cancelling takes back the part that
was never paid. None of those is a second expense.

Applying a payment or cancelling needs the card's ledger to be right, so the
purchase, the payment and the refund are confirmed and posted at that moment if
they were not already. A plan nobody has acted on leaves its purchase a draft.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from django.db import transaction as db_transaction

from apps.categorization.engine import CategorySource
from apps.core.audit import record_audit_event
from apps.core.encrypted_values import encode_money
from apps.core.errors import ConflictError, InvalidRequestError
from apps.core.ownership import owned_queryset
from apps.core.value_objects import Money
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.ledger.chart import ensure_ledger_account_for, ensure_spending_account
from apps.ledger.models import LedgerAccount, LedgerEntry
from apps.ledger.posting import Posting, post_balanced_transaction
from apps.transactions.lifecycle import is_posted, transition_transaction_status
from apps.transactions.models import CanonicalTransaction
from apps.transactions.money import read_money, store_money

from .matching import InstallmentPlan as PlanArithmetic
from .matching import InstallmentSettlement, model_installment_plan
from .models import InstallmentPayment, InstallmentPlan

_Type = CanonicalTransaction.TransactionType
_Status = CanonicalTransaction.Status
LIABILITY = FinancialAccount.AccountType.CREDIT_CARD_LIABILITY


class InstallmentError(InvalidRequestError):
    """This purchase, payment or refund cannot be used for the plan."""


@dataclass(frozen=True, slots=True)
class AppliedPayment:
    record: InstallmentPayment
    amount: Money


@dataclass(frozen=True, slots=True)
class PlanState:
    """A plan with everything derived from its linked transactions."""

    plan: InstallmentPlan
    arithmetic: PlanArithmetic
    payments: tuple[AppliedPayment, ...]
    currency: str

    def _money(self, minor: int) -> Money:
        return Money(minor, self.currency)

    @property
    def purchase(self) -> Money:
        return self._money(self.arithmetic.purchase_minor)

    @property
    def paid(self) -> Money:
        return self._money(self.arithmetic.settled_minor)

    @property
    def cancelled(self) -> Money:
        return self._money(self.arithmetic.cancelled_minor)

    @property
    def outstanding(self) -> Money:
        return self._money(self.arithmetic.outstanding_minor)

    @property
    def is_cancelled(self) -> bool:
        return self.plan.cancellation is not None and is_live(self.plan.cancellation)

    @property
    def is_open(self) -> bool:
        return not self.is_cancelled and not self.arithmetic.is_settled

    @property
    def label(self) -> str:
        if self.is_cancelled:
            return "Cancelled"
        if self.arithmetic.is_early_payoff:
            return "Paid off early"
        return "Paid off" if self.arithmetic.is_settled else "Active"

    @property
    def next_amount(self) -> Money:
        """The next scheduled instalment, never more than is left."""

        index = min(len(self.payments), self.plan.months - 1)
        return self._money(
            min(self.arithmetic.scheduled_minor[index], self.arithmetic.outstanding_minor)
        )

    def upcoming(self, after: date) -> list[tuple[date, Money]]:
        """Instalments expected after a month, for as long as anything is owed."""

        if not self.is_open:
            return []
        bought = self.arithmetic.purchase_date
        remaining = self.arithmetic.outstanding_minor
        elapsed = (after.year - bought.year) * 12 + after.month - bought.month
        rows = []
        for index in range(max(elapsed + 1, 0), self.plan.months):
            amount = min(self.arithmetic.scheduled_minor[index], remaining)
            if amount <= 0:
                break
            remaining -= amount
            month = bought.year * 12 + bought.month - 1 + index
            rows.append((date(month // 12, month % 12 + 1, 1), self._money(amount)))
        return rows


def is_live(transaction: CanonicalTransaction) -> bool:
    return transaction.status != _Status.VOIDED


def plan_state(plan: InstallmentPlan, *, data_key: bytes) -> PlanState:
    """Work out where a plan stands. A withdrawn payment no longer counts."""

    purchase = plan.purchase
    applied = tuple(
        AppliedPayment(record, record.read_money_field("amount_encrypted", key=data_key))
        for record in plan.payments.select_related("payment")
        if is_live(record.payment)
    )
    arithmetic = model_installment_plan(
        purchase_minor=read_money(purchase, "amount_encrypted", data_key=data_key).amount_minor,
        purchase_date=purchase.occurred_at,
        installment_months=plan.months,
        settlements=[
            InstallmentSettlement(item.record.payment.occurred_at, item.amount.amount_minor)
            for item in applied
        ],
        cancelled=plan.cancellation is not None and is_live(plan.cancellation),
    )
    return PlanState(plan, arithmetic, applied, purchase.currency)


def live_plans(user: Any) -> Any:
    """The user's plans whose purchase still stands."""

    return (
        owned_queryset(InstallmentPlan, user)
        .exclude(purchase__status=_Status.VOIDED)
        .select_related("purchase__payment_instrument", "purchase__financial_account")
        .select_related("cancellation")
    )


def can_have_plan(transaction: CanonicalTransaction) -> bool:
    return (
        transaction.transaction_type == _Type.PURCHASE
        and is_live(transaction)
        and transaction.payment_instrument_id is not None
        and transaction.financial_account.account_type == LIABILITY
    )


def _credit_card(purchase: CanonicalTransaction) -> PaymentInstrument:
    card = purchase.payment_instrument
    if card is None or purchase.financial_account.account_type != LIABILITY:
        raise InstallmentError("Installments need a credit card with a liability account.")
    return card


@db_transaction.atomic
def create_plan(purchase_id: Any, *, user: Any, months: int) -> InstallmentPlan:
    """Track one purchase as installments. Repeating the call returns the plan."""

    purchase = (
        owned_queryset(CanonicalTransaction, user)
        .select_for_update()
        .filter(pk=purchase_id)
        .first()
    )
    if purchase is None:
        raise InstallmentError("Transaction not found.")
    existing = InstallmentPlan.objects.filter(purchase=purchase).first()
    if existing is not None:
        return existing
    if purchase.transaction_type != _Type.PURCHASE or not is_live(purchase):
        raise InstallmentError("Only a purchase can be paid in installments.")
    _credit_card(purchase)
    if not 2 <= months <= 60:
        raise InstallmentError("Installments run for 2 to 60 months.")
    plan = InstallmentPlan.objects.create(user=user, purchase=purchase, months=months)
    record_audit_event(
        user=user,
        event_type="installment_plan_created",
        obj=plan,
        metadata={"transaction_id": str(purchase.pk), "months": months},
    )
    return plan


def _lock(plan_id: Any, user: Any) -> InstallmentPlan:
    plan = (
        owned_queryset(InstallmentPlan, user)
        .select_for_update(of=("self",))
        .select_related("purchase", "cancellation")
        .filter(pk=plan_id)
        .first()
    )
    if plan is None or not is_live(plan.purchase):
        raise InstallmentError("Installment plan not found.")
    return plan


class _Books:
    """Posts the transactions of one plan, each at most once."""

    def __init__(self, user: Any, *, data_key: bytes, key_version: int) -> None:
        self.user = user
        self.data_key = data_key
        self.key_version = key_version

    def account(self, financial_account: FinancialAccount) -> LedgerAccount:
        return ensure_ledger_account_for(
            financial_account,
            name=financial_account.read_field("name_encrypted", key=self.data_key),
            data_key=self.data_key,
            key_version=self.key_version,
        )

    def spending(self) -> LedgerAccount:
        return ensure_spending_account(
            self.user, data_key=self.data_key, key_version=self.key_version
        )

    def post(
        self, transaction: CanonicalTransaction, *, debit: LedgerAccount, credit: LedgerAccount
    ) -> None:
        if transaction.status == _Status.DRAFT:
            transaction = transition_transaction_status(
                transaction.pk,
                user=self.user,
                status=_Status.CONFIRMED,
                data_key=self.data_key,
            )
        if is_posted(transaction):
            return
        amount = read_money(transaction, "amount_encrypted", data_key=self.data_key)
        post_balanced_transaction(
            transaction,
            [
                Posting(debit, LedgerEntry.EntryType.DEBIT, amount),
                Posting(credit, LedgerEntry.EntryType.CREDIT, amount),
            ],
            data_key=self.data_key,
            key_version=self.key_version,
        )

    def post_purchase(self, purchase: CanonicalTransaction) -> None:
        self.post(purchase, debit=self.spending(), credit=self.account(purchase.financial_account))

    def post_payment(
        self, payment: CanonicalTransaction, *, liability: FinancialAccount, card: PaymentInstrument
    ) -> None:
        # The card app and the bank app both show a payment. The bank account it
        # left is the transaction's own account in one and the card's configured
        # settlement account in the other.
        source = (
            card.settlement_account
            if payment.financial_account_id == liability.pk
            else payment.financial_account
        )
        if source is None:
            raise InstallmentError("Set the card's settlement account first.")
        self.post(payment, debit=self.account(liability), credit=self.account(source))


def available_payments(
    plan: InstallmentPlan, *, data_key: bytes
) -> list[tuple[CanonicalTransaction, Money]]:
    """Card payments that could cover an instalment, with what is left of each."""

    purchase = plan.purchase
    card = _credit_card(purchase)
    used = set(plan.payments.values_list("payment_id", flat=True))
    rows = []
    for payment in (
        owned_queryset(CanonicalTransaction, plan.user)
        .filter(
            transaction_type=_Type.CREDIT_CARD_PAYMENT,
            currency=purchase.currency,
            occurred_at__gte=purchase.occurred_at,
        )
        .exclude(status=_Status.VOIDED)
        .exclude(pk__in=used)
        .select_related("financial_account")
        .order_by("occurred_at", "created_at")
    ):
        left = _unallocated(payment, data_key=data_key)
        if left.amount_minor > 0 and _pays_card(payment, card):
            rows.append((payment, left))
    return rows


def _pays_card(payment: CanonicalTransaction, card: PaymentInstrument) -> bool:
    """Whether a payment could be for this card, and is not plainly another's."""

    if payment.payment_instrument_id not in {None, card.pk}:
        return False
    if payment.financial_account.account_type == LIABILITY:
        return payment.financial_account_id == card.financial_account_id
    return card.settlement_account_id in {None, payment.financial_account_id}


def _unallocated(payment: CanonicalTransaction, *, data_key: bytes) -> Money:
    left = read_money(payment, "amount_encrypted", data_key=data_key)
    for record in InstallmentPayment.objects.filter(payment=payment).exclude(
        plan__purchase__status=_Status.VOIDED
    ):
        left = left - record.read_money_field("amount_encrypted", key=data_key)
    return left


@db_transaction.atomic
def apply_payment(
    plan_id: Any,
    *,
    user: Any,
    payment_id: Any,
    amount: Money,
    data_key: bytes,
    key_version: int = 1,
) -> InstallmentPayment:
    """Put part of a recorded card payment towards a plan.

    Paying everything that is left is how a plan is paid off early; it needs no
    separate action.
    """

    plan = _lock(plan_id, user)
    state = plan_state(plan, data_key=data_key)
    if not state.is_open:
        raise ConflictError("This plan is already finished.")
    # Locked so two plans cannot both spend the same part of one payment.
    payment = (
        owned_queryset(CanonicalTransaction, user).select_for_update().filter(pk=payment_id).first()
    )
    choices = {item.pk: left for item, left in available_payments(plan, data_key=data_key)}
    if payment is None or payment.pk not in choices:
        raise InstallmentError("Choose a payment made on this card after the purchase.")
    if amount.amount_minor <= 0 or amount.resolved_currency.code != plan.purchase.currency:
        raise InstallmentError("Enter an amount in the purchase currency.")
    if amount.amount_minor > min(state.outstanding.amount_minor, choices[payment.pk].amount_minor):
        raise InstallmentError("That is more than is owed, or more than this payment has left.")

    card = _credit_card(plan.purchase)
    books = _Books(user, data_key=data_key, key_version=key_version)
    books.post_purchase(plan.purchase)
    books.post_payment(payment, liability=plan.purchase.financial_account, card=card)
    record = InstallmentPayment(user=user, plan=plan, payment=payment)
    record.encrypt_fields(
        {"amount_encrypted": encode_money(amount)}, key=data_key, key_version=key_version
    )
    record.save()
    record_audit_event(
        user=user,
        event_type="installment_payment_linked",
        obj=plan,
        metadata={"transaction_id": str(payment.pk)},
    )
    return record


@db_transaction.atomic
def remove_payment(plan_id: Any, *, user: Any, record_id: Any) -> None:
    """Undo a link made by mistake. The card payment itself is untouched."""

    plan = _lock(plan_id, user)
    record = plan.payments.filter(pk=record_id).first()
    if record is None:
        raise InstallmentError("That payment is not part of this plan.")
    if plan.cancellation is not None and is_live(plan.cancellation):
        raise ConflictError("This plan was cancelled. Delete the refund first.")
    payment_id = record.payment_id
    record.delete()
    record_audit_event(
        user=user,
        event_type="installment_payment_unlinked",
        obj=plan,
        metadata={"transaction_id": str(payment_id)},
    )


def available_refunds(
    plan: InstallmentPlan, state: PlanState, *, data_key: bytes
) -> list[tuple[CanonicalTransaction, Money]]:
    """Refunds already recorded on the card that could be this cancellation."""

    purchase = plan.purchase
    rows = []
    for refund in (
        owned_queryset(CanonicalTransaction, plan.user)
        .filter(
            transaction_type=_Type.REFUND,
            currency=purchase.currency,
            payment_instrument_id=purchase.payment_instrument_id,
            financial_account_id=purchase.financial_account_id,
            occurred_at__gte=purchase.occurred_at,
        )
        .exclude(status=_Status.VOIDED)
        .exclude(cancelled_installment_plan__isnull=False)
    ):
        amount = read_money(refund, "amount_encrypted", data_key=data_key)
        # An issuer may also return what was already paid, but never more than
        # the purchase and never less than what is still owed.
        if state.outstanding.amount_minor <= amount.amount_minor <= state.purchase.amount_minor:
            rows.append((refund, amount))
    return rows


@db_transaction.atomic
def cancel_plan(
    plan_id: Any,
    *,
    user: Any,
    occurred_at: date,
    data_key: bytes,
    refund_id: Any = None,
    key_version: int = 1,
) -> CanonicalTransaction:
    """Cancel what is left of a plan, as one refund against the purchase.

    Uses the refund already recorded when there is one. Otherwise one is made for
    exactly the unpaid part, in the purchase's own category, so spending falls by
    what was never paid and by nothing else.
    """

    plan = _lock(plan_id, user)
    state = plan_state(plan, data_key=data_key)
    if not state.is_open:
        raise ConflictError("This plan is already finished.")
    purchase = plan.purchase
    if refund_id is not None:
        refunds = {item.pk: item for item, _ in available_refunds(plan, state, data_key=data_key)}
        refund = refunds.get(refund_id)
        if refund is None:
            raise InstallmentError("Choose a refund of this purchase on the same card.")
    else:
        last = max([purchase.occurred_at, *_payment_dates(state.payments)])
        if occurred_at < last:
            raise InstallmentError("A plan cannot be cancelled before its last payment.")
        refund = CanonicalTransaction(
            user=user,
            created_by=user,
            occurred_at=occurred_at,
            currency=purchase.currency,
            transaction_type=_Type.REFUND,
            financial_account=purchase.financial_account,
            payment_instrument=purchase.payment_instrument,
            category=purchase.category,
            category_source=(
                CategorySource.REFUND_PURCHASE
                if purchase.category_id
                else CategorySource.UNCATEGORIZED
            ),
            merchant_blind_index=purchase.merchant_blind_index,
        )
        store_money(
            refund,
            "amount_encrypted",
            state.outstanding,
            data_key=data_key,
            key_version=key_version,
        )
        refund.encrypt_fields(
            {"merchant_encrypted": purchase.read_field("merchant_encrypted", key=data_key)},
            key=data_key,
            key_version=key_version,
        )
        refund.full_clean(validate_constraints=False)
        refund.save()

    books = _Books(user, data_key=data_key, key_version=key_version)
    books.post_purchase(purchase)
    books.post(refund, debit=books.account(purchase.financial_account), credit=books.spending())
    plan.cancellation = refund
    plan.save(update_fields=["cancellation", "updated_at"])
    record_audit_event(
        user=user,
        event_type="installment_plan_cancelled",
        obj=plan,
        metadata={"transaction_id": str(refund.pk), "refund_already_recorded": bool(refund_id)},
    )
    return refund


def _payment_dates(payments: Sequence[AppliedPayment]) -> list[date]:
    return [item.record.payment.occurred_at for item in payments]
