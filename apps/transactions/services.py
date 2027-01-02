from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from django.db import transaction as db_transaction

from apps.categorization.engine import CategorySource, classify
from apps.categorization.models import Category
from apps.categorization.normalization import merchant_blind_index
from apps.core.audit import record_audit_event
from apps.core.blind_index import SearchKey
from apps.core.encrypted_fields import require_encryption_key
from apps.core.errors import InvalidRequestError
from apps.core.ownership import owned_queryset
from apps.core.searchable import counterparty_index
from apps.core.value_objects import Currency, Money
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument

from .invariants import validate_transaction_invariants
from .lifecycle import assert_editable_in_place
from .models import CanonicalTransaction
from .money import store_money


def _validate_related_objects(
    *,
    user: Any,
    account: FinancialAccount,
    instrument: PaymentInstrument | None,
    category: Category | None,
    transfer_account: FinancialAccount | None,
) -> None:
    if account.user_id != user.pk:
        raise InvalidRequestError("The financial account does not belong to this user.")
    if instrument is not None and (
        instrument.user_id != user.pk or instrument.financial_account_id != account.pk
    ):
        raise InvalidRequestError("The payment instrument is not compatible with the account.")
    if category is not None and category.user_id != user.pk:
        raise InvalidRequestError("The category does not belong to this user.")
    if transfer_account is not None and (
        transfer_account.user_id != user.pk or transfer_account.pk == account.pk
    ):
        raise InvalidRequestError("The other account must be a different account of this user.")


def _amount(amount_minor: int | Decimal, currency: str) -> Money:
    try:
        minor = int(amount_minor)
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError("Amount must be an integer number of minor units.") from exc
    if minor <= 0:
        raise InvalidRequestError("Amount must be greater than zero.")
    return Money(minor, Currency(currency))


def _apply_blind_indexes(
    transaction: CanonicalTransaction,
    *,
    merchant: str,
    counterparty: str,
    blind_index_key: SearchKey | bytes | None,
) -> None:
    """Write the tokens that make this row findable.

    Without them a manually entered transaction is invisible to every exact
    lookup the system has: no alias matches it, no rule fires on it, and the
    "what did I file this merchant under last time" question returns nothing.
    None of that raises — the row saves, the reports add it up, and only the
    categorisation quietly stops working, which is why it went unnoticed.

    Each value is indexed in its own domain. A counterparty named ``4200`` and a
    merchant named ``4200`` must not produce the same token, or a match in one
    column would imply a match in the other.
    """

    if blind_index_key is None:
        return
    transaction.merchant_blind_index = (
        merchant_blind_index(merchant, user_id=transaction.user_id, key=blind_index_key)
        if merchant
        else ""
    )
    transaction.counterparty_blind_index = counterparty_index(
        counterparty, user_id=transaction.user_id, key=blind_index_key
    )


def category_metadata(transaction: CanonicalTransaction) -> dict[str, str]:
    """What the audit log records about a category: identifiers, never a name."""

    return {
        "category_id": str(transaction.category_id or ""),
        "category_source": str(transaction.category_source),
    }


def _categorize_undecided(
    transaction: CanonicalTransaction, *, user: Any, data_key: bytes | None
) -> None:
    """File a manual entry the way an imported one is, unless the user chose."""

    if transaction.category_source != CategorySource.UNCATEGORIZED:
        return
    decision = classify(transaction, user=user, data_key=data_key)
    transaction.category = decision.category
    transaction.category_source = decision.source


def _write_values(
    transaction: CanonicalTransaction,
    *,
    user: Any,
    amount: Money,
    merchant: str,
    counterparty: str,
    notes: str,
    data_key: bytes | None,
    blind_index_key: SearchKey | bytes | None,
    key_version: int,
) -> None:
    """Encrypt, index, categorize, validate and save, in the order each needs.

    Encryption comes after the row has an identity, because the associated data
    binds each value to this record.
    """

    store_money(transaction, "amount_encrypted", amount, data_key=data_key, key_version=key_version)
    values = {
        "merchant_encrypted": merchant,
        "counterparty_encrypted": counterparty,
        "notes_encrypted": notes,
    }
    if data_key is not None:
        transaction.encrypt_fields(values, key=data_key, key_version=key_version)
    else:
        require_encryption_key(data_key, field="transactions.CanonicalTransaction")
        for field, value in values.items():
            setattr(transaction, field, value)
    _apply_blind_indexes(
        transaction, merchant=merchant, counterparty=counterparty, blind_index_key=blind_index_key
    )
    _categorize_undecided(transaction, user=user, data_key=data_key)
    validate_transaction_invariants(transaction, data_key=data_key)
    transaction.save()


@db_transaction.atomic
def create_manual_transaction(
    *,
    user: Any,
    occurred_at: date,
    amount_minor: int | Decimal,
    currency: str,
    transaction_type: str,
    financial_account: FinancialAccount,
    payment_instrument: PaymentInstrument | None = None,
    transfer_account: FinancialAccount | None = None,
    category: Category | None = None,
    merchant: str = "",
    counterparty: str = "",
    notes: str = "",
    data_key: bytes | None = None,
    blind_index_key: SearchKey | bytes | None = None,
    key_version: int = 1,
) -> CanonicalTransaction:
    _validate_related_objects(
        user=user,
        account=financial_account,
        instrument=payment_instrument,
        category=category,
        transfer_account=transfer_account,
    )
    transaction = CanonicalTransaction(
        user=user,
        created_by=user,
        occurred_at=occurred_at,
        currency=currency,
        transaction_type=transaction_type,
        financial_account=financial_account,
        payment_instrument=payment_instrument,
        transfer_account=transfer_account,
        category=category,
        # Picking a category by hand is a decision, and has to be recorded as
        # one or the next rule to run will overwrite it.
        category_source=(
            CategorySource.MANUAL_OVERRIDE if category is not None else CategorySource.UNCATEGORIZED
        ),
        status=CanonicalTransaction.Status.DRAFT,
    )
    _write_values(
        transaction,
        user=user,
        amount=_amount(amount_minor, currency),
        merchant=merchant,
        counterparty=counterparty,
        notes=notes,
        data_key=data_key,
        blind_index_key=blind_index_key,
        key_version=key_version,
    )
    record_audit_event(
        user=user,
        event_type="transaction_created",
        obj=transaction,
        metadata={
            "source": "manual",
            "transaction_type": transaction.transaction_type,
            **category_metadata(transaction),
        },
    )
    return transaction


@db_transaction.atomic
def update_manual_transaction(
    transaction_id: Any,
    *,
    user: Any,
    occurred_at: date,
    amount_minor: int | Decimal,
    currency: str,
    transaction_type: str,
    financial_account: FinancialAccount,
    payment_instrument: PaymentInstrument | None = None,
    transfer_account: FinancialAccount | None = None,
    category: Category | None = None,
    merchant: str = "",
    counterparty: str = "",
    notes: str = "",
    data_key: bytes | None = None,
    blind_index_key: SearchKey | bytes | None = None,
    key_version: int = 1,
) -> CanonicalTransaction:
    transaction = (
        owned_queryset(CanonicalTransaction, user)
        .select_for_update()
        .filter(pk=transaction_id)
        .first()
    )
    if transaction is None:
        raise InvalidRequestError("Transaction not found.")
    assert_editable_in_place(transaction)
    previous_category_id = transaction.category_id
    _validate_related_objects(
        user=user,
        account=financial_account,
        instrument=payment_instrument,
        category=category,
        transfer_account=transfer_account,
    )
    transaction.occurred_at = occurred_at
    transaction.currency = currency
    transaction.transaction_type = transaction_type
    transaction.financial_account = financial_account
    transaction.payment_instrument = payment_instrument
    transaction.transfer_account = transfer_account
    if transaction.category_id != (category.pk if category is not None else None):
        transaction.category_source = CategorySource.MANUAL_OVERRIDE
    transaction.category = category
    _write_values(
        transaction,
        user=user,
        amount=_amount(amount_minor, currency),
        merchant=merchant,
        counterparty=counterparty,
        notes=notes,
        data_key=data_key,
        blind_index_key=blind_index_key,
        key_version=key_version,
    )
    record_audit_event(
        user=user,
        event_type="transaction_corrected",
        obj=transaction,
        metadata={"source": "manual", "transaction_type": transaction.transaction_type},
    )
    if transaction.category_id != previous_category_id:
        record_audit_event(
            user=user,
            event_type="category_changed",
            obj=transaction,
            metadata=category_metadata(transaction),
        )
    return transaction
