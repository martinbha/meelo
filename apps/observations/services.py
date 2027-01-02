"""Turn parser output into stored observations, atomically and idempotently.

The import is the boundary between the parsing layer, which deals in
dataclasses, and the database, which deals in encrypted rows. Two properties
matter most:

* **Atomic.** Either every row of a parse lands or none does, so review never
  sees half a screenshot.
* **Idempotent.** The same OCR run parsed by the same parser version cannot
  create a second set of rows, so a retried worker is harmless.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from django.db import IntegrityError
from django.db import transaction as db_transaction

from apps.categorization.engine import classify
from apps.categorization.normalization import merchant_blind_index, normalize_merchant
from apps.categorization.starters import starter_category
from apps.core import metrics
from apps.core.audit import record_audit_event
from apps.core.blind_index import SearchKey
from apps.core.encrypted_values import encode_json
from apps.core.errors import ConflictError, InvalidRequestError
from apps.core.searchable import approval_code_index, counterparty_index
from apps.core.value_objects import Currency, Money
from apps.instruments.models import PaymentInstrument
from apps.ocr.models import OcrRun
from apps.parsing.contracts import ParsedObservation, TransactionDirection
from apps.parsing.institutions import INSTITUTION_PARSER_CLASSES
from apps.parsing.registry import ParserSelection
from apps.processing.models import SourceDocument
from apps.transactions.models import CanonicalTransaction

from .models import ImportedObservation
from .risk import projections, score_flags
from .statements import store_statement

#: Confidence factors that name a review concern rather than a measurement.
FLAG_FACTORS = ("requires_review",)


class ObservationImportError(InvalidRequestError):
    """Parser output could not be stored as observations."""

    code = "OBSERVATION_IMPORT_FAILED"


@dataclass(frozen=True, slots=True)
class ImportResult:
    """What one import attempt did."""

    observations: tuple[ImportedObservation, ...]
    created: bool
    parser_name: str
    parser_version: str

    @property
    def count(self) -> int:
        return len(self.observations)


def _direction(value: TransactionDirection | None) -> str:
    if value is None:
        return ImportedObservation.Direction.UNKNOWN
    return {
        TransactionDirection.DEBIT: ImportedObservation.Direction.DEBIT,
        TransactionDirection.CREDIT: ImportedObservation.Direction.CREDIT,
    }.get(value, ImportedObservation.Direction.UNKNOWN)


def _money_plaintext(observation: ParsedObservation) -> str:
    """Encode an amount as ``minor_units:CURRENCY`` before encryption."""

    minor = observation.amount_minor
    if minor is None or not observation.currency:
        return ""
    return f"{minor}:{Currency(observation.currency).code}"


def _balance_plaintext(observation: ParsedObservation) -> str:
    if observation.balance_after is None or not observation.currency:
        return ""
    currency = Currency(observation.currency)
    return f"{Money.from_decimal(observation.balance_after, currency).amount_minor}:{currency.code}"


def _source_region(observation: ParsedObservation) -> str:
    region = observation.source_region
    if region is None:
        return ""
    return encode_json(
        {
            "left": region.left,
            "top": region.top,
            "right": region.right,
            "bottom": region.bottom,
        }
    )


def _review_flags(observation: ParsedObservation) -> list[str]:
    """Names of the concerns this row carries. Never values."""

    flags = [f"missing_{name}" for name in sorted(observation.missing_fields)]
    flags.extend(f"ambiguous_{name}" for name in sorted(observation.ambiguous_fields))
    if observation.direction is None or observation.direction is TransactionDirection.UNKNOWN:
        flags.append("unknown_direction")
    balance_status = observation.confidence_factors.get("balance_status")
    if balance_status == "invalid":
        flags.append("balance_mismatch")
    if observation.confidence_factors.get("institution_fallback"):
        flags.append("parser_fallback")
    if observation.confidence_factors.get("parser_error"):
        flags.append("parser_error")
    if observation.confidence_factors.get("degraded_ocr"):
        flags.append("degraded_ocr")
    if observation.is_settlement:
        flags.append("settlement_candidate")
    return sorted(set(flags))


def _confidences(observation: ParsedObservation) -> tuple[float, float, float]:
    """Split OCR confidence from parser confidence, then combine them.

    They are stored separately because they fail differently: a blurry image
    lowers the first, a layout the parser does not understand lowers the second.
    """

    factors = observation.confidence_factors
    ocr = _as_float(factors.get("token_confidence"))
    field_scores = [
        _as_float(factors.get(name))
        for name in ("date_confidence", "amount_confidence", "direction_confidence")
        if name in factors
    ]
    parser = sum(field_scores) / len(field_scores) if field_scores else 0.0
    if not field_scores:
        # The generic parser reports no per-field scores; fall back to its
        # support score, which the registry stamps onto every row.
        parser = observation.parser_support_score
    overall = min(ocr, parser) if ocr and parser else max(ocr, parser)
    return _clamp(ocr), _clamp(parser), _clamp(overall)


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


CARD_PROFILES = {
    parser.profile.name: parser.profile
    for parser in INSTITUTION_PARSER_CLASSES
    if parser.profile.default_source_type == "card_transaction_list"
}


def _card_type(parsed: ParsedObservation, source: str) -> str:
    kinds = CanonicalTransaction.TransactionType
    if parsed.is_settlement:
        return kinds.CREDIT_CARD_PAYMENT
    if (
        parsed.parser_name in CARD_PROFILES
        and source in {"card_transaction_list", "card_transaction_detail", "credit_card_statement"}
        and not parsed.confidence_factors.get("institution_fallback")
    ):
        if parsed.direction == TransactionDirection.DEBIT:
            return kinds.PURCHASE
        if parsed.direction == TransactionDirection.CREDIT:
            return kinds.REFUND
    return kinds.UNKNOWN


def _cards(
    document: SourceDocument, parser_name: str, data_key: bytes
) -> dict[str, PaymentInstrument | None]:
    profile = CARD_PROFILES.get(parser_name)
    if not profile:
        return {}
    issuers = {
        marker.casefold().replace(" ", "")
        for marker in (*profile.institution_markers, profile.name, profile.display_name)
    }
    by_suffix: dict[str, PaymentInstrument | None] = {}
    for card in PaymentInstrument.objects.filter(
        user_id=document.user_id,
        is_active=True,
        financial_account__user_id=document.user_id,
        financial_account__is_active=True,
    ).select_related("financial_account"):
        issuer = card.read_field("issuer_encrypted", key=data_key).casefold().replace(" ", "")
        if card.last_four and issuer in issuers:
            by_suffix[card.last_four] = None if card.last_four in by_suffix else card
    return by_suffix


def _build(
    *,
    document: SourceDocument,
    ocr_run: OcrRun | None,
    parsed: ParsedObservation,
    row_index: int,
    source: str,
) -> ImportedObservation:
    ocr_confidence, parser_confidence, overall = _confidences(parsed)
    flags = _review_flags(parsed)
    # A freshly imported row has no account or card mapping yet, so the unknown
    # mapping penalty always applies; re-scoring happens when review maps it.
    risk_score, _ = score_flags(flags, overall_confidence=overall, has_mapping=False)
    return ImportedObservation(
        **projections(flags),
        import_key=ImportedObservation.build_import_key(
            source_document_id=document.pk,
            ocr_run_id=ocr_run.pk if ocr_run is not None else None,
            parser_name=parsed.parser_name,
            parser_version=parsed.parser_version,
            parser_output_version=parsed.output_version,
            row_index=row_index,
        ),
        risk_score=risk_score,
        user_id=document.user_id,
        source_document=document,
        ocr_run=ocr_run,
        row_index=row_index,
        occurred_at=parsed.occurred_on,
        currency=(parsed.currency or "").upper(),
        direction=_direction(parsed.direction),
        transaction_type_guess=_card_type(parsed, source),
        installment_months=parsed.installment_months,
        ocr_confidence=ocr_confidence,
        parser_confidence=parser_confidence,
        overall_confidence=overall,
        parser_name=parsed.parser_name,
        parser_version=parsed.parser_version,
        parser_output_version=parsed.output_version,
        review_flags=flags,
        requires_review=bool(flags) or bool(parsed.confidence_factors.get("requires_review")),
    )


def _encrypt_fields(
    record: ImportedObservation,
    parsed: ParsedObservation,
    *,
    data_key: bytes,
    key_version: int,
    blind_index_key: SearchKey | bytes | None = None,
) -> None:
    """Encrypt every value-bearing field once the record has an identity.

    The merchant is stored twice on purpose: the raw text as the source printed
    it, which is what a person is shown, and a normalized form that exists only
    to be looked up. Overwriting the first with the second would tell the user
    their coffee came from a shop whose name they have never seen.
    """

    normalized = ""
    if parsed.merchant:
        try:
            normalized = normalize_merchant(parsed.merchant)
        except InvalidRequestError:
            # A merchant that normalizes to nothing is not a lookup key. The
            # raw text is still kept; only the index is skipped.
            normalized = ""
    if blind_index_key is not None:
        # Written on the same pass as the ciphertext, so an indexed row and an
        # encrypted row are never two different sets. A value that normalizes
        # to nothing gets no token: an index over "" would match every row that
        # also had nothing, which reads as a hit and is not one.
        if normalized:
            record.merchant_blind_index = merchant_blind_index(
                parsed.merchant or "", user_id=record.user_id, key=blind_index_key
            )
        record.approval_code_blind_index = approval_code_index(
            parsed.approval_code or "", user_id=record.user_id, key=blind_index_key
        )

    plaintexts = {
        "merchant_raw_encrypted": parsed.merchant or "",
        "merchant_normalized_encrypted": normalized,
        "counterparty_raw_encrypted": parsed.counterparty or "",
        "amount_encrypted": _money_plaintext(parsed),
        "balance_after_encrypted": _balance_plaintext(parsed),
        "approval_code_encrypted": parsed.approval_code or "",
        "source_region_json_encrypted": _source_region(parsed),
    }
    record.encrypt_fields(plaintexts, key=data_key, key_version=key_version)


def existing_import(
    *, ocr_run: OcrRun, parser_name: str, parser_version: str
) -> tuple[ImportedObservation, ...]:
    """Observations already imported for one run and parser version."""

    return tuple(
        ImportedObservation.objects.filter(
            ocr_run=ocr_run, parser_name=parser_name, parser_version=parser_version
        ).order_by("row_index")
    )


def _replace_prior_open_observations(*, document: SourceDocument, ocr_run: OcrRun | None) -> int:
    """Remove only open rows produced by an earlier pass of this document."""

    candidates = ImportedObservation.objects.filter(
        source_document=document,
        review_status=ImportedObservation.ReviewStatus.UNREVIEWED,
    )
    if ocr_run is not None:
        candidates = candidates.exclude(ocr_run=ocr_run)
    count = candidates.count()
    candidates.delete()
    return count


@db_transaction.atomic
def import_parser_selection(
    *,
    document: SourceDocument,
    ocr_run: OcrRun | None,
    selection: ParserSelection,
    data_key: bytes,
    key_version: int,
    blind_index_key: SearchKey | bytes | None = None,
    actor: Any | None = None,
) -> ImportResult:
    """Store one parse as observations, exactly once.

    Rolling back is confined to this transaction: a failure leaves earlier
    imports, the OCR runs, and every canonical transaction untouched.
    """

    locked_document = (
        SourceDocument.objects.select_for_update()
        .filter(pk=document.pk, user_id=document.user_id)
        .first()
    )
    if locked_document is None:
        raise ObservationImportError("The source document could not be found for its owner.")
    document = locked_document

    parser_name = selection.metadata.name
    parser_version = selection.metadata.version
    if ocr_run is not None and ocr_run.user_id != document.user_id:
        raise ObservationImportError("The OCR run does not belong to the document owner.")

    if ocr_run is not None:
        already = existing_import(
            ocr_run=ocr_run, parser_name=parser_name, parser_version=parser_version
        )
        if already:
            return ImportResult(already, False, parser_name, parser_version)

    replaced_count = _replace_prior_open_observations(document=document, ocr_run=ocr_run)

    source = selection.support.detected_source_type
    if not document.source_type_override and source in SourceDocument.SourceType.values:
        document.source_type = source
        document.save(update_fields=["source_type"])
    cards = _cards(document, parser_name, data_key)
    parsed_statement = selection.statement
    statement = store_statement(
        document,
        parsed_statement,
        parser=selection.metadata,
        card=cards.get(parsed_statement.summary.instrument_suffix or "")
        if parsed_statement
        else None,
        data_key=data_key,
        key_version=key_version,
    )
    records: list[ImportedObservation] = []
    # Parser order is the screen's reading order, so the row index it yields is
    # also the order review should present.
    for row_index, parsed in enumerate(selection.observations):
        record = _build(
            document=document, ocr_run=ocr_run, parsed=parsed, row_index=row_index, source=source
        )
        record.statement = statement
        card = cards.get(parsed.instrument_suffix or "")
        if card:
            record.payment_instrument_guess = card
            record.financial_account_guess = card.financial_account
            rescore_observation(record, save=False)
        record.full_clean(exclude=["merged_into"])
        _encrypt_fields(
            record,
            parsed,
            data_key=data_key,
            key_version=key_version,
            blind_index_key=blind_index_key,
        )
        if (
            blind_index_key
            and record.transaction_type_guess in {"purchase", "refund"}
            and parsed.merchant
        ):
            candidate = CanonicalTransaction(
                user_id=document.user_id,
                merchant_blind_index=record.merchant_blind_index,
                payment_instrument=card,
                financial_account=record.financial_account_guess,
                transaction_type=record.transaction_type_guess,
                currency=record.currency,
            )
            candidate.encrypt_fields(
                {
                    "merchant_encrypted": parsed.merchant,
                    "counterparty_encrypted": parsed.counterparty or "",
                },
                key=data_key,
                key_version=key_version,
            )
            candidate.counterparty_blind_index = counterparty_index(
                parsed.counterparty or "", user_id=document.user_id, key=blind_index_key
            )
            record.category_guess = classify(
                candidate, user=document.user, data_key=data_key
            ).category or starter_category(
                parsed.merchant,
                user=document.user,
                data_key=data_key,
                search_key=blind_index_key,
                version=key_version,
            )
        records.append(record)

    try:
        with metrics.timed(metrics.DATABASE_IMPORT, parser=parser_name):
            created = ImportedObservation.objects.bulk_create(records)
    except IntegrityError as exc:
        raise ConflictError("These observations were already imported for this OCR run.") from exc

    record_audit_event(
        user=actor if actor is not None else document.user,
        event_type="observations_imported",
        obj=document,
        metadata={
            "parser": parser_name,
            "parser_version": parser_version,
            "observation_count": len(created),
            "replaced_observation_count": replaced_count,
            "ocr_run_id": str(ocr_run.pk) if ocr_run is not None else "",
        },
    )
    return ImportResult(tuple(created), True, parser_name, parser_version)


def rescore_observation(observation: ImportedObservation, *, save: bool = True) -> int:
    """Recompute a row's stored risk from its current state.

    Risk is first scored at import, when nothing is mapped yet. Once review
    assigns an account or card, or corrects a flagged field, the stored score is
    stale and the queue would keep ranking the row as though it were still
    blocked — so every mutation path calls this.
    """

    flags = [str(flag) for flag in observation.review_flags or ()]
    has_mapping = (
        observation.financial_account_guess_id is not None
        or observation.payment_instrument_guess_id is not None
    )
    score, _ = score_flags(
        flags, overall_confidence=observation.overall_confidence, has_mapping=has_mapping
    )
    updates = projections(flags)
    for name, value in updates.items():
        setattr(observation, name, value)
    observation.risk_score = score
    if save:
        observation.save(update_fields=[*updates, "risk_score", "updated_at"])
    return score


def observations_for_document(
    document: SourceDocument, *, statuses: Sequence[str] | None = None
) -> Any:
    """Every observation of one document, in screen order."""

    queryset = ImportedObservation.objects.filter(source_document=document)
    if statuses is not None:
        queryset = queryset.filter(review_status__in=list(statuses))
    return queryset.order_by("row_index", "created_at")
