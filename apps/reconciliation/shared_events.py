"""One purchase or card payment seen on two screens, recorded once.

A debit-card purchase appears in the card app and again in the bank app. A card
payment leaves the bank and arrives on the card. Each pair is one event, so
confirming it leaves both rows pointing at one transaction. Confirming only the
relationship would leave each row free to be accepted on its own, and the month
would count the same money twice.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from django.db import transaction as db_transaction

from apps.core import metrics
from apps.core.audit import record_audit_event
from apps.core.blind_index import SearchKey
from apps.core.errors import ConflictError
from apps.instruments.models import PaymentInstrument
from apps.ledger.confirmation import PostingBlockedError, confirm_transaction, posting_problem
from apps.observations.models import ImportedObservation
from apps.observations.review import (
    accept_observation,
    decrypt_observation,
    link_accepted,
    lock_observation,
)
from apps.processing.retention import complete_review
from apps.transactions.models import CanonicalTransaction

from .duplicates import ObservationFacts
from .matching import MatchProposal, match_credit_card_settlement, match_debit_card_to_bank
from .models import ReconciliationMatch
from .services import (
    ReconciliationError,
    dismiss_competing_matches,
    facts_from,
    lock_match,
    record_proposals,
    resolve_match,
)

_Match = ReconciliationMatch.MatchType
_Type = CanonicalTransaction.TransactionType

#: What each kind of shared event is recorded as.
EVENT_TYPES: dict[str, str] = {
    _Match.DEBIT_CARD_BANK_MATCH: _Type.PURCHASE,
    _Match.CREDIT_CARD_PAYMENT: _Type.CREDIT_CARD_PAYMENT,
}


class SharedEventError(ReconciliationError):
    """The pair cannot become one event. The message is fixed text, so it is shown."""

    @property
    def public_message(self) -> str:
        return self.message


def _is_card_row(row: ImportedObservation) -> bool:
    return row.payment_instrument_guess_id is not None or (
        row.source_document.effective_source_type.startswith(("card_", "credit_card_"))
    )


def propose_shared_events(
    *,
    user: Any,
    data_key: bytes,
    key_version: int = 1,
    start_date: date | None = None,
    end_date: date | None = None,
) -> tuple[ReconciliationMatch, ...]:
    """Pair card rows with the bank rows that show the same money."""

    rows = (
        ImportedObservation.objects.filter(user_id=user.pk, occurred_at__isnull=False)
        .exclude(review_status__in=ImportedObservation.RESOLVED_STATUSES)
        .select_related("source_document", "payment_instrument_guess")
    )
    if start_date is not None:
        rows = rows.filter(occurred_at__gte=start_date)
    if end_date is not None:
        rows = rows.filter(occurred_at__lte=end_date)

    cards: list[tuple[ImportedObservation, ObservationFacts]] = []
    bank: list[tuple[ImportedObservation, ObservationFacts]] = []
    for row in rows:
        values = decrypt_observation(row, user=user, data_key=data_key)
        facts = facts_from(
            row,
            merchant=values.merchant,
            amount_minor=values.amount_minor,
            approval_code=values.approval_code,
        )
        (cards if _is_card_row(row) else bank).append((row, facts))

    proposals: list[MatchProposal] = []
    for card_row, card_facts in cards:
        for bank_row, bank_facts in bank:
            if card_row.canonical_transaction_id and bank_row.canonical_transaction_id:
                continue  # Each already has its answer.
            proposal = _propose(card_row, card_facts, bank_facts)
            if proposal is not None:
                proposals.append(proposal)
    return record_proposals(
        user=user, proposals=proposals, data_key=data_key, key_version=key_version
    )


def _propose(
    card_row: ImportedObservation, card_facts: ObservationFacts, bank_facts: ObservationFacts
) -> MatchProposal | None:
    card = card_row.payment_instrument_guess
    if card_row.transaction_type_guess == _Type.CREDIT_CARD_PAYMENT:
        source = card.settlement_account_id if card else None
        if source and bank_facts.account_id and source != bank_facts.account_id:
            return None
        proposal = match_credit_card_settlement(
            bank_facts, card_facts, settlement_account_id=source
        )
        # Both screens print the same payment, so anything but the same amount is
        # some other payment.
        exact = proposal is not None and "amount_matches_statement" in proposal.features
        return proposal if exact else None
    if card is None or card.instrument_type != PaymentInstrument.InstrumentType.DEBIT_CARD:
        return None
    if bank_facts.account_id and bank_facts.account_id != card.financial_account_id:
        return None
    return match_debit_card_to_bank(
        card_facts, bank_facts, card_account_id=card.financial_account_id
    )


@db_transaction.atomic
def confirm_shared_event(
    match_id: Any,
    *,
    user: Any,
    data_key: bytes,
    key_version: int = 1,
    search_key: SearchKey | bytes | None = None,
) -> CanonicalTransaction:
    """Record a confirmed pair as one transaction, posted once.

    Whichever row was already accepted keeps its transaction and the other joins
    it. Repeating the call returns the same transaction.
    """

    match = lock_match(match_id, user)
    if match.match_type not in EVENT_TYPES:
        raise ReconciliationError("This kind of match has its own confirmation.")
    if match.status == ReconciliationMatch.Status.REJECTED:
        raise ConflictError("This candidate was already rejected.")
    rows = [
        lock_observation(pk, user)
        for pk in sorted((match.left_observation_id, match.right_observation_id), key=str)
    ]
    recorded = {
        row.canonical_transaction_id for row in rows if row.canonical_transaction_id is not None
    }
    if match.status == ReconciliationMatch.Status.CONFIRMED and len(recorded) == 1:
        return CanonicalTransaction.objects.get(pk=recorded.pop(), user=user)
    if any(row.review_status in ImportedObservation.RESOLVED_STATUSES for row in rows):
        raise SharedEventError("One of these rows was already rejected or merged.")
    if len(recorded) > 1:
        raise SharedEventError(
            "Both rows were already accepted as separate transactions. Delete one of them, "
            "then confirm this match."
        )

    card_row, bank_row = _sides(rows)
    if match.match_type == _Match.DEBIT_CARD_BANK_MATCH:
        amounts = {decrypt_observation(row, user=user, data_key=data_key).amount for row in rows}
        if len(amounts) != 1:
            raise SharedEventError("The two rows show different amounts, so correct one first.")
    if recorded:
        canonical = _joined(recorded.pop(), match=match, user=user)
    else:
        canonical = _accepted(
            card_row,
            bank_row,
            match=match,
            user=user,
            data_key=data_key,
            key_version=key_version,
            search_key=search_key,
        )
    if problem := posting_problem(canonical):
        raise PostingBlockedError(problem)
    canonical = confirm_transaction(
        canonical.pk, user=user, data_key=data_key, key_version=key_version
    )
    for row in rows:
        if row.canonical_transaction_id != canonical.pk:
            row.refresh_from_db()
        if row.canonical_transaction_id is None:
            link_accepted(row, canonical, user=user)
            complete_review(row.source_document_id, user=user)

    resolve_match(match, ReconciliationMatch.Status.CONFIRMED, user=user)
    dismiss_competing_matches(match, rows, user=user)
    record_audit_event(
        user=user,
        event_type="reconciliation_match_confirmed",
        obj=match,
        metadata={
            "match_type": match.match_type,
            "score": match.match_score,
            "canonical_transaction_id": str(canonical.pk),
        },
    )
    metrics.record(metrics.MATCH_CONFIRMED, match_type=match.match_type, status="confirmed")
    return canonical


def _sides(
    rows: list[ImportedObservation],
) -> tuple[ImportedObservation, ImportedObservation]:
    """The card's row and the bank's row. Either will do when both look alike."""

    first, second = rows
    return (second, first) if _is_card_row(second) and not _is_card_row(first) else (first, second)


def _joined(transaction_id: Any, *, match: ReconciliationMatch, user: Any) -> CanonicalTransaction:
    """The transaction one row already has, if the other may join it."""

    canonical = CanonicalTransaction.objects.select_for_update().get(pk=transaction_id, user=user)
    if canonical.transaction_type != EVENT_TYPES[match.match_type]:
        raise SharedEventError(
            "One row was already accepted as a different type of transaction. Delete that "
            "transaction, then confirm this match."
        )
    taken = (
        ReconciliationMatch.objects.filter(
            user=user, match_type=match.match_type, status=ReconciliationMatch.Status.CONFIRMED
        )
        .exclude(pk=match.pk)
        .filter(left_observation__canonical_transaction=canonical)
    )
    if taken.exists():
        # A second purchase joining it would disappear from every total.
        raise SharedEventError("One of these rows is already matched to another row.")
    return canonical


def _accepted(
    card_row: ImportedObservation,
    bank_row: ImportedObservation,
    *,
    match: ReconciliationMatch,
    user: Any,
    data_key: bytes,
    key_version: int,
    search_key: SearchKey | bytes | None,
) -> CanonicalTransaction:
    """Accept the better row of an undecided pair.

    The card's row names the shop and the card, so it describes a purchase. A
    payment is described by the bank account it left, with the card it paid.
    """

    card = card_row.payment_instrument_guess
    card_account = card_row.financial_account_guess or (card.financial_account if card else None)
    if match.match_type == _Match.DEBIT_CARD_BANK_MATCH:
        row, account, other = card_row, card_account or bank_row.financial_account_guess, None
    else:
        row, other = bank_row, card_account
        account = bank_row.financial_account_guess or (card.settlement_account if card else None)
    if account is None:
        raise SharedEventError(
            "Choose the bank account on the bank's row first, under Correct fields."
        )
    return accept_observation(
        row.pk,
        user=user,
        data_key=data_key,
        financial_account=account,
        transfer_account=other,
        transaction_type=EVENT_TYPES[match.match_type],
        # Comparing both rows side by side is the explicit confirmation.
        confirmed=True,
        key_version=key_version,
        search_key=search_key,
    )
