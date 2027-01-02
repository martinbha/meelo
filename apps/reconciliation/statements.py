"""Comparing a card statement with the purchases and payments already recorded.

Read-only. It supplies the statement to the same matchers that compare any two
rows, and says what they found; confirming a settlement stays a person's call.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from apps.core.ownership import owned_queryset
from apps.core.value_objects import Money
from apps.observations.models import CardStatement, ImportedObservation
from apps.transactions.models import CanonicalTransaction
from apps.transactions.money import read_money

from .duplicates import ObservationFacts
from .matching import (
    SETTLEMENT_WINDOW,
    SettlementCoverage,
    match_credit_card_settlement,
    match_statement_membership,
    summarize_settlement,
)

EXACT_PAYMENT = "amount_matches_statement"
PAID_EARLY = timedelta(days=19)
PAID_LATE = timedelta(days=10)


@dataclass(frozen=True, slots=True)
class StatementPayment:
    """A recorded card payment that may have settled this statement."""

    transaction: CanonicalTransaction
    amount: Money
    is_exact: bool


@dataclass(frozen=True, slots=True)
class StatementSummary:
    statement: CardStatement
    total: Money
    #: The card's own purchases in the period, each counted once however many
    #: screenshots showed it. ``None`` when the card is not known.
    purchases: Money | None
    purchase_count: int
    payments: tuple[StatementPayment, ...]
    #: Fees and interest billed in the period, which are spending too.
    charges: Money
    #: Refunds in the period, which the total already allows for.
    refunded: Money
    coverage: SettlementCoverage

    @property
    def gap(self) -> Money | None:
        if self.purchases is None:
            return None
        return self.total - (self.purchases + self.charges - self.refunded)

    @property
    def outstanding(self) -> Money:
        """What is left to pay, never less than nothing."""

        return Money(max(self.coverage.outstanding_minor, 0), self.total.currency)

    @property
    def is_paid(self) -> bool:
        return self.coverage.is_settled

    @property
    def payment_state(self) -> str:
        if self.coverage.is_overpaid:
            return "Paid, with money left over"
        if self.coverage.is_settled:
            return "Paid"
        return "Partly paid" if self.coverage.is_partially_settled else "Not paid yet"


def statement_facts(statement: CardStatement, total: Money) -> ObservationFacts:
    """The statement in the form every matcher compares."""

    card = statement.payment_instrument
    return ObservationFacts(
        observation_id=statement.pk,
        user_id=statement.user_id,
        occurred_at=statement.due_date,
        amount_minor=total.amount_minor,
        currency=statement.currency,
        direction=ImportedObservation.Direction.CREDIT,
        instrument_id=statement.payment_instrument_id,
        account_id=card.financial_account_id if card else None,
        source_document_id=statement.source_document_id,
    )


def _transaction_facts(
    transaction: CanonicalTransaction, amount: Money, *, merchant: str = ""
) -> ObservationFacts:
    return ObservationFacts(
        observation_id=transaction.pk,
        user_id=transaction.user_id,
        occurred_at=transaction.occurred_at,
        amount_minor=amount.amount_minor,
        currency=transaction.currency,
        direction=ImportedObservation.Direction.DEBIT,
        merchant=merchant,
        instrument_id=transaction.payment_instrument_id,
        account_id=transaction.financial_account_id,
    )


def _recorded(statement: CardStatement, kind: str) -> Any:
    return (
        owned_queryset(CanonicalTransaction, statement.user)
        .filter(transaction_type=kind, currency=statement.currency)
        .exclude(status=CanonicalTransaction.Status.VOIDED)
    )


def _paid_for(statement: CardStatement, paid_at: date) -> bool:
    """Whether a payment is near enough to this due date to be for this month.

    The two margins add up to one month, so a monthly payment counts towards one
    statement and never towards its neighbours.
    """

    return statement.due_date - PAID_EARLY <= paid_at <= statement.due_date + PAID_LATE


def _card_amounts(
    statement: CardStatement, kind: str, period: tuple[date, date], *, data_key: bytes
) -> list[int]:
    """Amounts of one type on this statement's card, over a range of days."""

    if statement.payment_instrument is None:
        return []
    return [
        read_money(row, "amount_encrypted", data_key=data_key).amount_minor
        for row in _recorded(statement, kind).filter(
            payment_instrument=statement.payment_instrument, occurred_at__range=period
        )
    ]


def summarize_statement(statement: CardStatement, *, data_key: bytes) -> StatementSummary:
    """Set one statement against what has been recorded for its card."""

    total = statement.read_money_field("total_encrypted", key=data_key)
    facts = statement_facts(statement, total)
    kinds = CanonicalTransaction.TransactionType
    card = statement.payment_instrument

    purchases: Money | None = None
    count = 0
    if card is not None:
        rows = _recorded(statement, kinds.PURCHASE).filter(
            payment_instrument=card,
            occurred_at__range=(statement.period_start, statement.period_end),
        )
        coverage = match_statement_membership(
            facts,
            [
                _transaction_facts(row, read_money(row, "amount_encrypted", data_key=data_key))
                for row in rows
            ],
            period_start=statement.period_start,
            period_end=statement.period_end,
            card_id=card.pk,
            statement_total_minor=total.amount_minor,
        )
        purchases = Money(coverage.matched_total_minor, statement.currency)
        count = len(coverage.proposals)

    payments = []
    nearby = _recorded(statement, kinds.CREDIT_CARD_PAYMENT).filter(
        occurred_at__range=(
            statement.due_date - SETTLEMENT_WINDOW,
            statement.due_date + SETTLEMENT_WINDOW,
        )
    )
    for row in nearby.order_by("occurred_at"):
        amount = read_money(row, "amount_encrypted", data_key=data_key)
        proposal = match_credit_card_settlement(
            _transaction_facts(
                row,
                amount,
                merchant=row.read_field("counterparty_encrypted", key=data_key)
                or row.read_field("merchant_encrypted", key=data_key),
            ),
            facts,
            settlement_account_id=card.settlement_account_id if card else None,
            statement_balance_minor=total.amount_minor,
        )
        if proposal is not None:
            payments.append(StatementPayment(row, amount, EXACT_PAYMENT in proposal.features))

    in_period = (statement.period_start, statement.period_end)
    fees = _card_amounts(statement, kinds.FEE, in_period, data_key=data_key)
    interest = _card_amounts(statement, kinds.INTEREST, in_period, data_key=data_key)
    refunded = _card_amounts(statement, kinds.REFUND, in_period, data_key=data_key)
    # A refund after the statement closed lowers what is owed; one inside the
    # period is already in its total.
    later = (statement.period_end + timedelta(days=1), statement.due_date)
    settlement = summarize_settlement(
        statement_minor=total.amount_minor,
        payments=[
            payment.amount.amount_minor
            for payment in payments
            if payment.is_exact or _paid_for(statement, payment.transaction.occurred_at)
        ],
        refunds=_card_amounts(statement, kinds.REFUND, later, data_key=data_key),
        fees=fees,
        interest=interest,
    )
    return StatementSummary(
        statement,
        total,
        purchases,
        count,
        tuple(payments),
        charges=Money(settlement.reportable_expense_minor, statement.currency),
        refunded=Money(sum(refunded), statement.currency),
        coverage=settlement,
    )


def summarize_statements(user: Any, *, data_key: bytes) -> Iterable[StatementSummary]:
    return [
        summarize_statement(statement, data_key=data_key)
        for statement in owned_queryset(CardStatement, user).select_related(
            "user", "payment_instrument"
        )
    ]
