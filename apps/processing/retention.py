from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.audit import record_audit_event
from apps.core.errors import InvalidRequestError
from apps.observations.models import ImportedObservation

from .models import SourceDocument
from .sources import discard_source
from .state import transition_document

#: The default policy deletes an original once its rows are reviewed. This is
#: the limit for a review that never happens.
ABANDONED_REVIEW_DAYS = 30

RETENTION_DAYS: dict[str, int] = {
    SourceDocument.RetentionPolicy.IMMEDIATE: ABANDONED_REVIEW_DAYS,
    SourceDocument.RetentionPolicy.ONE_DAY: 1,
    SourceDocument.RetentionPolicy.SEVEN_DAYS: 7,
    SourceDocument.RetentionPolicy.THIRTY_DAYS: 30,
}


def retention_deadline(policy: str, *, uploaded_at: Any | None = None) -> Any:
    if policy not in RETENTION_DAYS:
        raise InvalidRequestError("Unsupported screenshot retention policy.")
    start = uploaded_at or timezone.now()
    return start + timedelta(days=RETENTION_DAYS[policy])


def _record_removal(document: SourceDocument, *, user: Any, reason: str) -> None:
    record_audit_event(
        user=user,
        event_type="screenshot_deleted",
        obj=document,
        metadata={"retention_policy": document.retention_policy, "reason": reason},
    )


@transaction.atomic
def delete_document(document_id: Any, *, user: Any) -> SourceDocument:
    """Delete a document because its owner asked to. Accepted rows are kept."""

    document = SourceDocument.objects.select_for_update().filter(pk=document_id, user=user).first()
    if document is None:
        raise InvalidRequestError("Document not found.")
    if document.processing_status != SourceDocument.Status.DELETED:
        discard_source(document)
        document = transition_document(document.pk, user=user, status=SourceDocument.Status.DELETED)
        _record_removal(document, user=user, reason="requested")
    return document


@transaction.atomic
def complete_review(document_id: Any, *, user: Any) -> bool:
    """Close a document once every row from it has been decided.

    Accepted, rejected and merged rows are all decisions; a row that was only
    corrected still waits for one. Under the default policy the original has
    then served its purpose and goes. A chosen 1, 7 or 30 days still stands.
    """

    documents = SourceDocument.objects.filter(pk=document_id, user=user)
    # Checked before locking: a document being read again is locked by the
    # worker, and has open rows coming in any case.
    if not documents.filter(processing_status=SourceDocument.Status.READY_FOR_REVIEW).exists():
        return False
    document = documents.select_for_update().get()
    statuses = ImportedObservation.ReviewStatus
    undecided = ImportedObservation.objects.filter(
        Q(review_status=statuses.UNREVIEWED)
        | Q(review_status=statuses.CORRECTED, canonical_transaction=None),
        source_document=document,
    )
    if document.processing_status != SourceDocument.Status.READY_FOR_REVIEW or undecided.exists():
        return False
    document = transition_document(document.pk, user=user, status=SourceDocument.Status.CONFIRMED)
    if document.retention_policy == SourceDocument.RetentionPolicy.IMMEDIATE and discard_source(
        document
    ):
        _record_removal(document, user=user, reason="reviewed")
    return True


def expire_documents(*, now: Any | None = None) -> int:
    """Remove originals whose time is up. Their rows and history stay."""

    cutoff = now or timezone.now()
    count = 0
    with transaction.atomic():
        documents = SourceDocument.objects.select_for_update(skip_locked=True).filter(
            original_deleted_at=None,
            retention_deadline__lte=cutoff,
            processing_status__in=[
                SourceDocument.Status.READY_FOR_REVIEW,
                SourceDocument.Status.CONFIRMED,
                SourceDocument.Status.FAILED,
            ],
        )
        for document in documents.select_related("user"):
            if discard_source(document):
                _record_removal(document, user=document.user, reason="expired")
                count += 1
    return count
