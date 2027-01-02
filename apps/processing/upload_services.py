from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core import metrics
from apps.core.audit import record_audit_event
from apps.core.context import request_id_context
from apps.core.encrypted_fields import require_encryption_key
from apps.core.errors import ConflictError

from .models import ProcessingJob, SourceDocument
from .retention import retention_deadline
from .sources import retain_source, source_available
from .validation import FileTooLargeError, fingerprint_uploaded_file, validate_uploaded_file


class DuplicateUploadError(ConflictError):
    code = "DUPLICATE_UPLOAD"

    def __init__(self, document: SourceDocument) -> None:
        super().__init__(
            "This screenshot was already uploaded.", details={"document_id": str(document.pk)}
        )
        self.document = document

    @property
    def public_details(self) -> dict[str, Any]:
        return {"document_id": str(self.document.pk)}


def _may_upload_again(document: SourceDocument) -> bool:
    """Whether the same file is a fresh start rather than a duplicate.

    A failed or deleted screenshot has usually lost its original, and the page
    tells the person to upload it again — so refusing that file as a duplicate
    would leave them nowhere to go. One whose rows already became transactions
    is different: reading it again would offer the same money twice.
    """

    if document.processing_status not in {
        SourceDocument.Status.FAILED,
        SourceDocument.Status.DELETED,
    }:
        return False
    active = ProcessingJob.objects.filter(
        document_id=document.pk,
        status__in=(ProcessingJob.Status.QUEUED, ProcessingJob.Status.RUNNING),
    )
    accepted = document.imported_observations.filter(canonical_transaction__isnull=False)
    return not active.exists() and not accepted.exists()


def _may_restore(document: SourceDocument) -> bool:
    """Whether this upload can replace an original that is no longer stored.

    The rows already read from it are kept and nothing is queued, so bringing
    the image back cannot offer the same money twice.
    """

    return document.processing_status in {
        SourceDocument.Status.READY_FOR_REVIEW,
        SourceDocument.Status.CONFIRMED,
    } and not source_available(document)


def _image_bytes(uploaded_file: Any) -> bytes:
    """The whole upload, refusing to read past the limit whatever it claimed."""

    uploaded_file.seek(0)
    image: bytes = uploaded_file.read(settings.MAX_UPLOAD_SIZE + 1)
    if len(image) > settings.MAX_UPLOAD_SIZE:
        raise FileTooLargeError("The screenshot exceeds the upload size limit.")
    return image


def _restore_source(
    document: SourceDocument,
    image: bytes,
    *,
    retention_policy: str,
    deadline: datetime,
    data_key: bytes | None,
) -> SourceDocument:
    retain_source(
        document, image, data_key=data_key, key_version=document.user.encryption_key_version
    )
    document.retention_policy = retention_policy
    document.retention_deadline = deadline
    document.original_deleted_at = None
    document.save(update_fields=["retention_policy", "retention_deadline", "original_deleted_at"])
    record_audit_event(
        user=document.user,
        event_type="screenshot_uploaded",
        obj=document,
        metadata={"mime_type": document.mime_type, "restored": True},
    )
    return document


@transaction.atomic
def create_uploaded_document(
    *,
    user: Any,
    uploaded_file: Any,
    statement_month: date | None = None,
    retention_policy: str = SourceDocument.RetentionPolicy.IMMEDIATE,
    data_key: bytes | None = None,
) -> SourceDocument:
    require_encryption_key(data_key, field="processing.SourceDocument.original_filename_encrypted")
    validated = validate_uploaded_file(uploaded_file)
    deadline = retention_deadline(retention_policy)
    content_type = validated.mime_type
    digest = fingerprint_uploaded_file(uploaded_file)
    existing = (
        SourceDocument.objects.select_for_update().filter(user=user, file_sha256=digest).first()
    )
    if existing is not None and not _may_upload_again(existing):
        if not _may_restore(existing):
            raise DuplicateUploadError(existing)
        return _restore_source(
            existing,
            _image_bytes(uploaded_file),
            retention_policy=retention_policy,
            deadline=deadline,
            data_key=data_key,
        )

    # The row is reused when the file comes back, so its history stays in one
    # place and the one-row-per-file constraint keeps its meaning.
    document_id = existing.pk if existing is not None else uuid.uuid4()
    image = _image_bytes(uploaded_file)
    try:
        with transaction.atomic():
            document = existing or SourceDocument(id=document_id, user=user)
            document.file_sha256 = digest
            document.mime_type = content_type
            document.file_size = len(image)
            document.image_width = validated.width
            document.image_height = validated.height
            document.temporary_path = ""
            document.processing_status = SourceDocument.Status.QUEUED
            document.retention_policy = retention_policy
            document.statement_month = statement_month
            document.retention_deadline = deadline
            filename = str(uploaded_file.name)
            if data_key is not None:
                document.encrypt_fields(
                    {"original_filename_encrypted": filename},
                    key=data_key,
                    key_version=user.encryption_key_version,
                )
            else:
                document.original_filename_encrypted = filename
            if existing is not None:
                document.uploaded_at = timezone.now()
                document.error_code = ""
                document.error_message_encrypted = ""
                document.cleanup_error_code = ""
                document.processing_attempt_count = 0
                document.processing_started_at = None
                document.processing_completed_at = None
                document.next_processing_attempt_at = None
                document.original_deleted_at = None
            document.save()
            retain_source(
                document, image, data_key=data_key, key_version=user.encryption_key_version
            )
            ProcessingJob.objects.create(
                user=user,
                document_id=document.id,
                task_name="process_document",
                payload={
                    "document_id": str(document.id),
                    "request_id": request_id_context.get(),
                },
            )
            record_audit_event(
                user=user,
                event_type="screenshot_uploaded",
                obj=document,
                metadata={
                    "mime_type": content_type,
                    "file_size": len(image),
                    "replaces_earlier_upload": existing is not None,
                },
            )
            metrics.record(metrics.UPLOAD_RECEIVED, status="accepted")
    except IntegrityError as exc:
        existing = SourceDocument.objects.filter(user=user, file_sha256=digest).first()
        if existing is not None:
            metrics.record(metrics.UPLOAD_REJECTED, reason="duplicate")
            raise DuplicateUploadError(existing) from exc
        metrics.record(metrics.UPLOAD_REJECTED, reason="integrity_error")
        raise
    return document
