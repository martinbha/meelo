"""Flag possible repeats without silently collapsing genuine repeat purchases."""

from typing import Any

from apps.core.value_objects import Money
from apps.transactions.models import CanonicalTransaction
from apps.transactions.money import read_money

from .models import ImportedObservation


def possible_repeat(
    row: ImportedObservation,
    amount: Money | None,
    data_key: bytes,
    *,
    account_id: Any = None,
    kind: str | None = None,
) -> bool:
    kind = kind or row.transaction_type_guess
    if (
        row.canonical_transaction_id
        or not row.merchant_blind_index
        or row.occurred_at is None
        or not amount
        or kind not in {"purchase", "refund"}
    ):
        return False
    matches = CanonicalTransaction.objects.filter(
        user_id=row.user_id,
        merchant_blind_index=row.merchant_blind_index,
        occurred_at=row.occurred_at,
        currency=row.currency,
        transaction_type=kind,
    ).exclude(status=CanonicalTransaction.Status.VOIDED)
    # Two lines visible together on one screen can be genuine repeat purchases.
    if row.ocr_run_id:
        matches = matches.exclude(observations__ocr_run_id=row.ocr_run_id)
    if account_id or row.financial_account_guess_id:
        matches = matches.filter(financial_account_id=account_id or row.financial_account_guess_id)
    if row.payment_instrument_guess_id:
        matches = matches.filter(payment_instrument_id=row.payment_instrument_guess_id)
    return any(
        read_money(item, "amount_encrypted", data_key=data_key).amount_minor == amount.amount_minor
        for item in matches
    )
