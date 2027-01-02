"""Reviewer decisions: correct, accept, reject, merge, and reprocess.

Nothing here is implicit. An observation becomes financial history only when a
reviewer says so, every decision is audited, and every path refuses to touch a
row that belongs to somebody else.

Acceptance is the sharp edge: it creates the canonical transaction and, when
ledger accounts are supplied, posts the entries — all inside one transaction, so
a row can never end up accepted without its posting, or posted twice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.utils import timezone

from apps.categorization.engine import CategorySource, classify
from apps.categorization.models import Category
from apps.categorization.normalization import (
    display_merchant,
    merchant_blind_index,
    normalize_merchant,
)
from apps.core import metrics
from apps.core.audit import record_audit_event
from apps.core.blind_index import SearchKey
from apps.core.errors import ConflictError, ForbiddenError, InvalidRequestError
from apps.core.searchable import counterparty_index
from apps.core.value_objects import Currency, InvalidCurrencyError, Money
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.ledger.models import LedgerEntry
from apps.ledger.rules import PostingRuleAccounts, post_transaction_by_type
from apps.processing.retention import complete_review
from apps.transactions.idempotency import (
    OBSERVATION_SOURCE,
    save_once,
    source_key,
    source_key_for_revision,
)
from apps.transactions.models import CanonicalTransaction
from apps.transactions.money import store_money
from apps.transactions.services import category_metadata

from .models import ImportedObservation
from .overlap import possible_repeat
from .risk import HIGH_RISK_THRESHOLD
from .services import rescore_observation

#: Fields a reviewer may correct. Anything outside this set is rejected rather
#: than silently ignored, so a typo in a form name cannot lose a correction.
CORRECTABLE_FIELDS = frozenset(
    {
        "occurred_at",
        "posted_at",
        "merchant",
        "amount_minor",
        "currency",
        "direction",
        "transaction_type_guess",
        "financial_account_guess",
        "payment_instrument_guess",
        "category_guess",
        "installment_months",
    }
)

#: Longest plan tracked. A larger number on a screen is a misread.
MAXIMUM_INSTALLMENT_MONTHS = 60

#: Order corrections are applied in. Currency comes before the amount so an
#: amount corrected in the same request is encoded in the corrected currency.
CORRECTION_ORDER = (
    "currency",
    "amount_minor",
    "occurred_at",
    "posted_at",
    "merchant",
    "direction",
    "transaction_type_guess",
    "financial_account_guess",
    "payment_instrument_guess",
    "category_guess",
    "installment_months",
)

#: Flags cleared once the reviewer supplies the field they complained about.
FLAGS_CLEARED_BY: Mapping[str, tuple[str, ...]] = {
    "occurred_at": ("missing_date", "ambiguous_date"),
    "merchant": ("missing_merchant", "ambiguous_merchant"),
    "amount_minor": ("missing_amount", "ambiguous_amount"),
    "direction": ("missing_direction", "unknown_direction"),
}


class ObservationActionError(InvalidRequestError):
    """A review action cannot be applied to this observation."""

    code = "OBSERVATION_ACTION_INVALID"


@dataclass(frozen=True, slots=True)
class DecryptedObservation:
    """An observation with its values readable, for display and comparison."""

    observation: ImportedObservation
    merchant: str
    amount: Money | None
    balance_after: Money | None
    approval_code: str
    source_region: str

    @property
    def amount_minor(self) -> int | None:
        return self.amount.amount_minor if self.amount is not None else None

    @property
    def merchant_display(self) -> str:
        """The merchant as the source printed it, with spacing tidied.

        Never the normalized form: that is a lookup key, and showing it would
        name a shop the user has not seen on any receipt.
        """

        return display_merchant(self.merchant)


def _decrypt(observation: ImportedObservation, field: str, *, data_key: bytes) -> str:
    if not getattr(observation, field):
        return ""
    return observation.decrypt_field(field, key=data_key)


def _money_or_none(value: str) -> Money | None:
    if not value:
        return None
    minor, _, currency = value.partition(":")
    try:
        return Money(int(minor), currency)
    except (TypeError, ValueError, InvalidCurrencyError):
        return None


def decrypt_observation(
    observation: ImportedObservation, *, user: Any, data_key: bytes
) -> DecryptedObservation:
    """Read one observation's encrypted values, for its owner only."""

    assert_reviewable(observation, user)
    return DecryptedObservation(
        observation=observation,
        merchant=_decrypt(observation, "merchant_raw_encrypted", data_key=data_key),
        amount=_money_or_none(_decrypt(observation, "amount_encrypted", data_key=data_key)),
        balance_after=_money_or_none(
            _decrypt(observation, "balance_after_encrypted", data_key=data_key)
        ),
        approval_code=_decrypt(observation, "approval_code_encrypted", data_key=data_key),
        source_region=_decrypt(observation, "source_region_json_encrypted", data_key=data_key),
    )


def assert_reviewable(observation: ImportedObservation, user: Any) -> ImportedObservation:
    """Refuse to act on an observation the requesting user does not own."""

    if not getattr(user, "is_authenticated", False) or observation.user_id != user.pk:
        raise ForbiddenError("This observation belongs to another user.")
    return observation


def _lock(observation_id: Any, user: Any) -> ImportedObservation:
    locked = (
        ImportedObservation.objects.select_for_update()
        .filter(pk=observation_id, user_id=user.pk)
        .first()
    )
    if locked is None:
        raise ForbiddenError("This observation belongs to another user.")
    return locked


def _owned(model: Any, value: Any, user: Any, label: str) -> Any:
    if value is None:
        return None
    if value.user_id != user.pk:
        raise ObservationActionError(f"The {label} does not belong to this user.")
    return value


def _clear_flags(observation: ImportedObservation, field: str) -> None:
    removable = set(FLAGS_CLEARED_BY.get(field, ()))
    if not removable:
        return
    observation.review_flags = [
        flag for flag in observation.review_flags or () if str(flag) not in removable
    ]


@db_transaction.atomic
def correct_observation(
    observation_id: Any,
    *,
    user: Any,
    data_key: bytes,
    key_version: int,
    corrections: Mapping[str, Any],
    search_key: bytes | None = None,
) -> ImportedObservation:
    """Apply reviewer corrections, keeping a record of what was changed.

    The parser's original values stay in the audit trail through the field
    names recorded on the row; an invalid correction is refused outright rather
    than partially applied.
    """

    observation = _lock(observation_id, user)
    if observation.review_status in ImportedObservation.RESOLVED_STATUSES:
        raise ConflictError("Rejected or merged observations cannot be corrected.")
    if observation.canonical_transaction_id is not None:
        # The transaction would keep the old values while this row claimed new ones.
        raise ConflictError("An accepted observation cannot be corrected; edit the transaction.")

    unknown = set(corrections) - CORRECTABLE_FIELDS
    if unknown:
        raise ObservationActionError(f"Unknown correctable fields: {', '.join(sorted(unknown))}.")

    changed: list[str] = []
    # Currency is applied first so that a same-call amount correction is encoded
    # in the corrected currency rather than the one being replaced.
    for field in sorted(corrections, key=lambda name: CORRECTION_ORDER.index(name)):
        if _apply_correction(
            observation,
            field,
            corrections[field],
            user=user,
            data_key=data_key,
            key_version=key_version,
        ):
            changed.append(field)
            _clear_flags(observation, field)

    if not changed:
        return observation

    if (
        "payment_instrument_guess" in changed
        and observation.payment_instrument_guess is not None
        and "financial_account_guess" not in changed
    ):
        observation.financial_account_guess = observation.payment_instrument_guess.financial_account
        changed.append("financial_account_guess")
    if "merchant" in changed:
        if "category_guess" not in changed and "category_guess" not in (
            observation.corrected_fields or []
        ):
            observation.category_guess = None
        merchant = str(corrections["merchant"] or "")
        try:
            normalized = normalize_merchant(merchant)
        except InvalidRequestError:
            normalized = ""
        observation.encrypt_fields(
            {"merchant_normalized_encrypted": normalized}, key=data_key, key_version=key_version
        )
        observation.merchant_blind_index = (
            merchant_blind_index(merchant, user_id=user.pk, key=search_key)
            if normalized and search_key
            else ""
        )
    observation.corrected_fields = sorted(set(observation.corrected_fields or []) | set(changed))
    observation.review_status = ImportedObservation.ReviewStatus.CORRECTED
    observation.reviewed_by = user
    observation.reviewed_at = timezone.now()
    observation.full_clean(exclude=["merged_into"])
    observation.save()
    rescore_observation(observation)

    record_audit_event(
        user=user,
        event_type="observation_corrected",
        obj=observation,
        # Field names only: an audit log must never become a second copy of the
        # financial data it describes.
        metadata={
            "fields": sorted(changed),
            "source_document_id": str(observation.source_document_id),
        },
    )
    metrics.record(metrics.OBSERVATION_CORRECTED, status="corrected")
    if "amount" in changed:
        metrics.record(metrics.OBSERVATION_DISAGREEMENT, status="corrected")
    return observation


def _apply_correction(
    observation: ImportedObservation,
    field: str,
    value: Any,
    *,
    user: Any,
    data_key: bytes,
    key_version: int,
) -> bool:
    """Set one field, returning whether it actually changed."""

    if field == "merchant":
        text = str(value or "")
        current = _decrypt(observation, "merchant_raw_encrypted", data_key=data_key)
        if text == current:
            return False
        observation.encrypt_fields(
            {"merchant_raw_encrypted": text}, key=data_key, key_version=key_version
        )
        return True

    if field == "amount_minor":
        if value is None:
            raise ObservationActionError("An amount correction cannot be empty.")
        if not observation.currency:
            # Guessing a currency here would post a real amount in the wrong
            # one. Corrections apply currency first, so submitting both works.
            raise ObservationActionError("Set the currency before correcting the amount.")
        currency_code = str(observation.currency)
        try:
            money = Money(int(value), currency_code)
        except (TypeError, ValueError, InvalidCurrencyError) as exc:
            raise ObservationActionError("Amounts must be whole minor units.") from exc
        if money.amount_minor <= 0:
            raise ObservationActionError("Amounts must be greater than zero.")
        plaintext = f"{money.amount_minor}:{money.resolved_currency.code}"
        if plaintext == _decrypt(observation, "amount_encrypted", data_key=data_key):
            return False
        observation.encrypt_fields(
            {"amount_encrypted": plaintext}, key=data_key, key_version=key_version
        )
        return True

    if field == "currency":
        try:
            code = Currency(str(value)).code
        except InvalidCurrencyError as exc:
            raise ObservationActionError("Currency must be a three-letter code.") from exc
        if code == observation.currency:
            return False
        observation.currency = code
        # The encrypted amount carries its own currency suffix. Leaving it on
        # the old code would make acceptance post in a currency the reviewer
        # just corrected away from.
        existing = _money_or_none(_decrypt(observation, "amount_encrypted", data_key=data_key))
        if existing is not None:
            observation.encrypt_fields(
                {"amount_encrypted": f"{existing.amount_minor}:{code}"},
                key=data_key,
                key_version=key_version,
            )
        return True

    if field in {"occurred_at", "posted_at"}:
        if value is not None and not isinstance(value, date):
            raise ObservationActionError(f"{field} must be a date.")
        if getattr(observation, field) == value:
            return False
        setattr(observation, field, value)
        return True

    if field == "direction":
        if value not in ImportedObservation.Direction.values:
            raise ObservationActionError("Direction must be debit, credit, or unknown.")
        if observation.direction == value:
            return False
        observation.direction = value
        return True

    if field == "transaction_type_guess":
        if value not in CanonicalTransaction.TransactionType.values:
            raise ObservationActionError("Unknown transaction type.")
        if observation.transaction_type_guess == value:
            return False
        observation.transaction_type_guess = value
        return True

    if field == "installment_months":
        if value is not None and (not isinstance(value, int) or value < 1):
            raise ObservationActionError("Installment counts must be at least one month.")
        if observation.installment_months == value:
            return False
        observation.installment_months = value
        return True

    models: Mapping[str, tuple[Any, str]] = {
        "financial_account_guess": (FinancialAccount, "financial account"),
        "payment_instrument_guess": (PaymentInstrument, "payment instrument"),
        "category_guess": (Category, "category"),
    }
    model, label = models[field]
    resolved = _owned(model, value, user, label)
    if getattr(observation, f"{field}_id") == (resolved.pk if resolved else None):
        return False
    setattr(observation, field, resolved)
    return True


def _link_accepted(
    observation: ImportedObservation, canonical: CanonicalTransaction, *, user: Any
) -> None:
    """Point a reviewed row at the transaction it produced."""

    observation.canonical_transaction = canonical
    observation.review_status = (
        ImportedObservation.ReviewStatus.CORRECTED
        if observation.corrected_fields
        else ImportedObservation.ReviewStatus.ACCEPTED
    )
    observation.reviewed_by = user
    observation.reviewed_at = timezone.now()
    observation.save(
        update_fields=[
            "canonical_transaction",
            "review_status",
            "reviewed_by",
            "reviewed_at",
            "updated_at",
        ]
    )


def _start_installment_plan(
    observation: ImportedObservation, canonical: CanonicalTransaction, *, user: Any
) -> None:
    """Track a credit-card purchase the screen said was split over months.

    Imported here because reconciliation depends on this module.
    """

    from apps.reconciliation.installments import can_have_plan, create_plan

    months = observation.installment_months or 1
    if months > 1 and can_have_plan(canonical):
        create_plan(canonical.pk, user=user, months=min(months, MAXIMUM_INSTALLMENT_MONTHS))


def _acceptance_key(observation: ImportedObservation) -> str:
    """The idempotency key for this acceptance cycle.

    Deleting a transaction voids it and returns its row to review. Accepting the
    row again is a new event, so it must not converge on the voided one — but a
    retry within the same cycle still has to. Counting the voided events gives
    each cycle its own key without storing a counter.
    """

    voided = CanonicalTransaction.objects.filter(
        user_id=observation.user_id,
        source_idempotency_key__startswith=source_key(OBSERVATION_SOURCE, observation.pk),
        status=CanonicalTransaction.Status.VOIDED,
    ).count()
    return source_key_for_revision(OBSERVATION_SOURCE, observation.pk, voided)


def _requires_confirmation(observation: ImportedObservation) -> bool:
    """Whether accepting this row should demand a second, explicit confirmation."""

    return observation.risk_score >= HIGH_RISK_THRESHOLD or observation.amount_uncertain


@db_transaction.atomic
def accept_observation(
    observation_id: Any,
    *,
    user: Any,
    data_key: bytes,
    financial_account: FinancialAccount | None = None,
    transaction_type: str | None = None,
    ledger_accounts: PostingRuleAccounts | None = None,
    confirmed: bool = False,
    allow_repeat: bool = False,
    key_version: int = 1,
    search_key: SearchKey | bytes | None = None,
) -> CanonicalTransaction:
    """Turn one reviewed observation into a canonical transaction.

    Repeating the call returns the transaction already created rather than
    making a second one, and the ledger posting happens in the same database
    transaction as the status change.
    """

    observation = _lock(observation_id, user)
    existing = observation.canonical_transaction
    if existing is not None:
        # Idempotent: a retried click must not create a second transaction.
        return existing

    if observation.review_status in ImportedObservation.RESOLVED_STATUSES:
        raise ConflictError("Rejected or merged observations cannot be accepted.")
    if _requires_confirmation(observation) and not confirmed:
        raise ConflictError(
            "This observation is low confidence or has a disputed amount; "
            "confirm explicitly to accept it."
        )

    account = (
        _owned(FinancialAccount, financial_account, user, "financial account")
        or observation.financial_account_guess
        or (
            observation.payment_instrument_guess.financial_account
            if observation.payment_instrument_guess
            else None
        )
    )
    if account is None:
        raise ObservationActionError("Accepting an observation requires a financial account.")

    amount = _money_or_none(_decrypt(observation, "amount_encrypted", data_key=data_key))
    if amount is None or amount.amount_minor <= 0:
        raise ObservationActionError("An observation without a usable amount cannot be accepted.")
    if observation.occurred_at is None:
        raise ObservationActionError("An observation without a date cannot be accepted.")

    resolved_type = transaction_type or observation.transaction_type_guess
    if resolved_type not in CanonicalTransaction.TransactionType.values:
        raise ObservationActionError("Unknown transaction type.")

    if resolved_type in {"purchase", "refund"} and observation.merchant_blind_index:
        # Serialize reviews for this account so simultaneous accepts see each other.
        FinancialAccount.objects.select_for_update().get(pk=account.pk, user=user)
        if not allow_repeat and possible_repeat(
            observation, amount, data_key, account_id=account.pk, kind=resolved_type
        ):
            raise ConflictError("Possible duplicate. Confirm this is a separate purchase.")
    instrument = observation.payment_instrument_guess
    if instrument is not None and instrument.financial_account_id != account.pk:
        # The manual creation path enforces this too. A card attached to a
        # different account would post entries against the wrong balance.
        raise ObservationActionError(
            "The payment instrument is not compatible with the selected account."
        )

    canonical = CanonicalTransaction(
        user_id=user.pk,
        created_by=user,
        reviewed_by=user,
        occurred_at=observation.occurred_at,
        posted_at=observation.posted_at,
        currency=amount.resolved_currency.code,
        transaction_type=resolved_type,
        financial_account=account,
        payment_instrument=observation.payment_instrument_guess,
        category=observation.category_guess,
        # A guess carried over from the parser is recorded as one, so a report
        # asking for uncategorised rows does not count a row that has a
        # category, and so the priority engine knows how weak the evidence is.
        category_source=(
            CategorySource.PARSER
            if observation.category_guess_id is not None
            else CategorySource.UNCATEGORIZED
        ),
        # Carried across rather than recomputed: the index was built from the
        # merchant this row actually carries, and rebuilding it here would need
        # the search key that acceptance has no reason to hold.
        merchant_blind_index=observation.merchant_blind_index,
        status=CanonicalTransaction.Status.DRAFT,
        source_idempotency_key=_acceptance_key(observation),
    )
    if "category_guess" in (observation.corrected_fields or []):
        canonical.category_source = CategorySource.MANUAL_OVERRIDE
    # Encrypted with the reviewer's own key, under this row's identity, before
    # anything is written. The observation already held these values encrypted;
    # copying them out in clear would undo that at the moment they became
    # history.
    store_money(canonical, "amount_encrypted", amount, data_key=data_key, key_version=key_version)
    counterparty = _decrypt(observation, "counterparty_raw_encrypted", data_key=data_key)
    canonical.encrypt_fields(
        {
            "merchant_encrypted": _decrypt(
                observation, "merchant_raw_encrypted", data_key=data_key
            ),
            "counterparty_encrypted": counterparty,
        },
        key=data_key,
        key_version=key_version,
    )
    if search_key is not None:
        canonical.counterparty_blind_index = counterparty_index(
            counterparty, user_id=user.pk, key=search_key
        )
    decision = classify(canonical, user=user, data_key=data_key)
    canonical.category = decision.category
    canonical.category_source = decision.source
    try:
        # Constraint checks are left to the database: the idempotency key is
        # meant to collide when an attempt is repeated, and save_once resolves
        # that collision. Refusing it here would turn a converged retry into an
        # error the caller cannot act on.
        canonical.full_clean(validate_constraints=False)
    except ValidationError as exc:
        raise ObservationActionError(f"The canonical transaction is invalid: {exc}") from exc
    canonical, created = save_once(canonical)
    if created and ledger_accounts is not None:
        # Confirm before posting: the ledger only accepts confirmed rows, and a
        # failure here rolls back the acceptance with it. Skipped when another
        # attempt won the race — its transaction is the one that counts, and
        # posting against it again would double the entries.
        canonical.status = CanonicalTransaction.Status.CONFIRMED
        canonical.save(update_fields=["status", "updated_at"])
        post_transaction_by_type(
            canonical, ledger_accounts, data_key=data_key, key_version=key_version
        )

    if created:
        _start_installment_plan(observation, canonical, user=user)

    _link_accepted(observation, canonical, user=user)
    complete_review(observation.source_document_id, user=user)

    record_audit_event(
        user=user,
        event_type="observation_accepted",
        obj=observation,
        metadata={
            "canonical_transaction_id": str(canonical.pk),
            # The winner's type, not this attempt's: they can differ, and the
            # log has to describe the transaction that actually exists.
            "transaction_type": canonical.transaction_type,
            **category_metadata(canonical),
            "posted": created and ledger_accounts is not None,
            "converged": not created,
        },
    )
    return canonical


@db_transaction.atomic
def reject_observation(observation_id: Any, *, user: Any, reason: str = "") -> ImportedObservation:
    """Discard a candidate. It stays stored, but never reaches reporting."""

    observation = _lock(observation_id, user)
    if observation.canonical_transaction_id is not None:
        raise ConflictError("An accepted observation cannot be rejected; void the transaction.")
    if observation.review_status == ImportedObservation.ReviewStatus.REJECTED:
        return observation

    observation.review_status = ImportedObservation.ReviewStatus.REJECTED
    observation.reviewed_by = user
    observation.reviewed_at = timezone.now()
    observation.save(update_fields=["review_status", "reviewed_by", "reviewed_at", "updated_at"])
    record_audit_event(
        user=user,
        event_type="observation_rejected",
        obj=observation,
        # The reason is a short reviewer note; it is recorded as a length only
        # so free text can never smuggle values into the audit log.
        metadata={"reason_length": len(reason)},
    )
    complete_review(observation.source_document_id, user=user)
    return observation


@db_transaction.atomic
def merge_observations(
    *, user: Any, winner_id: Any, duplicate_ids: Sequence[Any]
) -> ImportedObservation:
    """Fold duplicate rows into one, keeping every source traceable.

    The duplicates are not deleted: each keeps its own source document and now
    points at the row that won, so the evidence for the merge survives.
    """

    winner = _lock(winner_id, user)
    if winner.merged_into_id is not None:
        # Merging into an already-merged row would build a chain nobody can
        # follow back to the surviving transaction.
        raise ConflictError("The winning observation was itself merged into another row.")
    if winner.review_status == ImportedObservation.ReviewStatus.REJECTED:
        # Its duplicates would leave the queue behind a row nobody will report.
        raise ConflictError("A rejected observation cannot be the one that is kept.")
    merged: list[ImportedObservation] = []
    for duplicate_id in duplicate_ids:
        # By text: one side usually arrives from a form as a string.
        if str(duplicate_id) == str(winner.pk):
            raise ObservationActionError("An observation cannot be merged into itself.")
        duplicate = _lock(duplicate_id, user)
        if duplicate.canonical_transaction_id is not None:
            raise ConflictError(
                "An observation with a confirmed transaction cannot be merged away."
            )
        if duplicate.review_status == ImportedObservation.ReviewStatus.MERGED:
            if duplicate.merged_into_id == winner.pk:
                continue  # Idempotent: already merged into this winner.
            raise ConflictError("This observation was already merged into another row.")
        duplicate.merged_into = winner
        duplicate.review_status = ImportedObservation.ReviewStatus.MERGED
        duplicate.reviewed_by = user
        duplicate.reviewed_at = timezone.now()
        duplicate.save(
            update_fields=[
                "merged_into",
                "review_status",
                "reviewed_by",
                "reviewed_at",
                "updated_at",
            ]
        )
        merged.append(duplicate)

    if merged:
        record_audit_event(
            user=user,
            event_type="observation_merged",
            obj=winner,
            metadata={
                "merged_observation_ids": sorted(str(item.pk) for item in merged),
                "source_document_ids": sorted({str(item.source_document_id) for item in merged}),
            },
        )
        for document_id in {item.source_document_id for item in merged}:
            complete_review(document_id, user=user)
    return winner


def has_posted_entries(canonical: CanonicalTransaction) -> bool:
    return LedgerEntry.objects.filter(transaction=canonical).exists()
