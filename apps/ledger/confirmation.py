"""Confirming a transaction: working out what it moves, and posting that.

A draft says what happened. Confirming it is what changes a balance, so the two
steps are one: a transaction is never confirmed without its ledger entries, and
a posting that fails takes the confirmation back with it.

Nobody is asked for a ledger account. The transaction's type says which two
accounts it touches, and a person only ever names accounts they recognise. When
the type needs an account the transaction does not name, the refusal says which.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction as db_transaction

from apps.core.errors import ConflictError, InvalidRequestError
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.transactions.lifecycle import is_posted, transition_transaction_status
from apps.transactions.models import CanonicalTransaction

from .chart import (
    FINANCIAL_ACCOUNT_LEDGER_TYPES,
    ensure_income_account,
    ensure_ledger_account_for,
    ensure_spending_account,
)
from .models import LedgerAccount
from .rules import PostingRuleAccounts, post_transaction_by_type

_Type = CanonicalTransaction.TransactionType

#: Types whose other half is spending: what it was spent on is the category.
SPENDING_OFFSET_TYPES = frozenset({_Type.PURCHASE, _Type.FEE, _Type.INTEREST, _Type.REFUND})
#: Types that move money between two accounts the user owns.
MOVEMENT_TYPES = frozenset(
    {
        _Type.INTERNAL_TRANSFER,
        _Type.BANK_TRANSFER,
        _Type.CASH_WITHDRAWAL,
        _Type.CREDIT_CARD_PAYMENT,
        _Type.LOAN_PAYMENT,
    }
)


class PostingBlockedError(ConflictError):
    """The transaction does not yet say enough to be posted.

    The message is written for the person who has to fix it and never quotes
    their data, so it is shown as it stands.
    """

    code = "POSTING_BLOCKED"

    @property
    def public_message(self) -> str:
        return self.message


def _is_liability(account: FinancialAccount) -> bool:
    return FINANCIAL_ACCOUNT_LEDGER_TYPES.get(account.account_type) == (
        LedgerAccount.AccountType.LIABILITY
    )


def _only(accounts: set[FinancialAccount]) -> FinancialAccount | None:
    return next(iter(accounts)) if len(accounts) == 1 else None


def _other_account(transaction: CanonicalTransaction) -> FinancialAccount | None:
    """The account on the far side: as stated, or the only one it could be."""

    if transaction.transfer_account is not None:
        return transaction.transfer_account
    own = transaction.financial_account
    if transaction.transaction_type == _Type.CASH_WITHDRAWAL:
        return _only(
            set(
                FinancialAccount.objects.filter(
                    user_id=transaction.user_id,
                    account_type=FinancialAccount.AccountType.CASH,
                    currency=transaction.currency,
                    is_active=True,
                ).exclude(pk=own.pk)
            )
        )
    if transaction.transaction_type != _Type.CREDIT_CARD_PAYMENT:
        return None
    card = transaction.payment_instrument
    if _is_liability(own):
        cards = (
            [card]
            if card is not None
            else PaymentInstrument.objects.filter(
                user_id=transaction.user_id, financial_account=own, is_active=True
            ).select_related("settlement_account")
        )
        return _only({item.settlement_account for item in cards if item.settlement_account})
    paid = PaymentInstrument.objects.filter(
        user_id=transaction.user_id, settlement_account=own, is_active=True
    ).select_related("financial_account")
    return _only({item.financial_account for item in paid})


def _missing_account(transaction: CanonicalTransaction) -> str:
    kind = transaction.transaction_type
    if kind == _Type.CASH_WITHDRAWAL:
        return "Choose the cash account this was withdrawn to."
    if kind == _Type.LOAN_PAYMENT:
        return "Choose the loan account that was paid."
    if kind == _Type.CREDIT_CARD_PAYMENT:
        if _is_liability(transaction.financial_account):
            return "Choose the bank account this card was paid from."
        return "Choose the card account that was paid."
    return "Choose the account the money was moved to."


def posting_destination(transaction: CanonicalTransaction) -> FinancialAccount | None:
    """The other account this transaction will post to, or why it cannot post.

    Writes nothing, so a page can ask it what is missing.
    """

    kind = transaction.transaction_type
    if kind in SPENDING_OFFSET_TYPES or kind == _Type.INCOME:
        return None
    if kind not in MOVEMENT_TYPES:
        raise PostingBlockedError("Choose what type of transaction this is, then confirm it.")
    other = _other_account(transaction)
    if other is None:
        raise PostingBlockedError(_missing_account(transaction))
    if other.pk == transaction.financial_account_id:
        raise PostingBlockedError("The other account must be a different account.")
    if kind in {_Type.CREDIT_CARD_PAYMENT, _Type.LOAN_PAYMENT} and (
        _is_liability(other) == _is_liability(transaction.financial_account)
    ):
        raise PostingBlockedError(
            "A card or loan payment needs one account that holds money and one that owes it."
        )
    return other


def posting_problem(transaction: CanonicalTransaction) -> str:
    """What has to be filled in before this can be confirmed, or nothing."""

    try:
        posting_destination(transaction)
    except PostingBlockedError as error:
        return error.message
    return ""


def _accounts(
    transaction: CanonicalTransaction, *, data_key: bytes | None, key_version: int
) -> PostingRuleAccounts:
    def ledger(account: FinancialAccount) -> LedgerAccount:
        return ensure_ledger_account_for(
            account,
            name=account.read_field("name_encrypted", key=data_key),
            data_key=data_key,
            key_version=key_version,
        )

    other = posting_destination(transaction)
    own = ledger(transaction.financial_account)
    if other is not None:
        far = ledger(other)
        liability = own if _is_liability(transaction.financial_account) else far
        return PostingRuleAccounts(own, transfer_account=far, liability_account=liability)
    ensure = (
        ensure_income_account
        if transaction.transaction_type == _Type.INCOME
        else ensure_spending_account
    )
    return PostingRuleAccounts(
        own, offset=ensure(transaction.user, data_key=data_key, key_version=key_version)
    )


@db_transaction.atomic
def confirm_transaction(
    transaction_id: Any, *, user: Any, data_key: bytes | None = None, key_version: int = 1
) -> CanonicalTransaction:
    """Confirm one transaction and post it. Repeating the call changes nothing."""

    transaction = (
        CanonicalTransaction.objects.select_for_update()
        .filter(pk=transaction_id, user_id=user.pk)
        .first()
    )
    if transaction is None:
        raise InvalidRequestError("Transaction not found.")
    if transaction.status == CanonicalTransaction.Status.VOIDED:
        raise ConflictError("A deleted transaction cannot be confirmed.")
    if is_posted(transaction):
        return transaction
    accounts = _accounts(transaction, data_key=data_key, key_version=key_version)
    if transaction.status == CanonicalTransaction.Status.DRAFT:
        transaction = transition_transaction_status(
            transaction.pk,
            user=user,
            status=CanonicalTransaction.Status.CONFIRMED,
            data_key=data_key,
        )
    post_transaction_by_type(transaction, accounts, data_key=data_key, key_version=key_version)
    return transaction


def confirm_if_ready(
    transaction: CanonicalTransaction,
    *,
    user: Any,
    data_key: bytes | None = None,
    key_version: int = 1,
) -> CanonicalTransaction:
    """Confirm a transaction that says enough, and leave any other a draft."""

    if posting_problem(transaction):
        return transaction
    return confirm_transaction(
        transaction.pk, user=user, data_key=data_key, key_version=key_version
    )
