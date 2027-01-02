from __future__ import annotations

from django.utils import timezone

from apps.core.key_scope import require_data_key, worker_data_key_scope
from apps.ocr.pipeline import OcrPipelineError, execute_document_ocr

from .models import ProcessingJob, SourceDocument
from .retry import is_retryable_error
from .services import JobHandler, NonRetryableJobError, RetryableJobError, register_handler
from .sources import (
    SourceUnavailableError,
    decrypted_source,
    discard_source,
    encrypt_leftover_file,
)
from .state import transition_document
from .validation import UploadValidationError, decode_stored_image


class DocumentPipelineError(RetryableJobError):
    def __init__(self, message: str, *, code: str = "DOCUMENT_PROCESSING_FAILED") -> None:
        super().__init__(message)
        self.code = code


def _document_for_job(job: ProcessingJob) -> SourceDocument:
    document = SourceDocument.objects.filter(pk=job.document_id, user=job.user).first()
    if document is None:
        raise DocumentPipelineError(
            "The processing document was not found.", code="DOCUMENT_NOT_FOUND"
        )
    return document


@register_handler("process_document")
def process_document_job(job: ProcessingJob) -> None:
    document = _document_for_job(job)
    if document.processing_status == SourceDocument.Status.DELETED:
        return
    # One scope for the whole job, opened from the document rather than from
    # the job's user field. The two agree — ``_document_for_job`` filters on
    # both — but only one of them is the thing whose data is about to be
    # decrypted, and that is the one that should decide whose key is opened.
    with worker_data_key_scope(document=document):
        _process_document(job, document)


def _recognise(job: ProcessingJob, document: SourceDocument, *, data_key: bytes) -> None:
    """Read one decrypted copy of the original, which is gone when this returns."""

    with decrypted_source(document, data_key=data_key) as path:
        transition_document(document.pk, user=job.user, status=SourceDocument.Status.PREPROCESSING)
        try:
            decode_stored_image(path)
        except UploadValidationError as exc:
            raise DocumentPipelineError(str(exc), code=exc.code) from exc
        transition_document(document.pk, user=job.user, status=SourceDocument.Status.OCR_RUNNING)
        try:
            execute_document_ocr(document=document, source_path=path, user=job.user)
        except OcrPipelineError as exc:
            error_type = DocumentPipelineError if exc.retryable else NonRetryableJobError
            raise error_type(str(exc), code=exc.code) from exc


def _process_document(job: ProcessingJob, document: SourceDocument) -> None:
    failed = retrying = False
    try:
        if document.processing_status != SourceDocument.Status.VALIDATING:
            transition_document(document.pk, user=job.user, status=SourceDocument.Status.VALIDATING)
        data_key = require_data_key(user=job.user)
        try:
            encrypt_leftover_file(
                document, data_key=data_key, key_version=job.user.encryption_key_version
            )
        except ValueError as exc:
            raise DocumentPipelineError(
                "The temporary screenshot path is invalid.", code="TEMP_PATH_INVALID"
            ) from exc
        try:
            _recognise(job, document, data_key=data_key)
        except SourceUnavailableError as exc:
            raise DocumentPipelineError(
                "The original screenshot is missing.", code="TEMP_FILE_MISSING"
            ) from exc
        transition_document(document.pk, user=job.user, status=SourceDocument.Status.PARSING)
        transition_document(
            document.pk, user=job.user, status=SourceDocument.Status.READY_FOR_REVIEW
        )
    except (DocumentPipelineError, NonRetryableJobError) as exc:
        failed = True
        retrying = is_retryable_error(exc.code) and job.attempt_count < job.max_attempts
        current = SourceDocument.objects.get(pk=document.pk)
        if current.processing_status == SourceDocument.Status.DELETED:
            return
        if current.processing_status != SourceDocument.Status.FAILED:
            transition_document(
                document.pk,
                user=job.user,
                status=SourceDocument.Status.FAILED,
                error_code=exc.code,
                error_message=str(exc),
            )
        raise
    except Exception as exc:
        failed = True
        current = SourceDocument.objects.get(pk=document.pk)
        if current.processing_status == SourceDocument.Status.DELETED:
            return
        if current.processing_status != SourceDocument.Status.FAILED:
            transition_document(
                document.pk,
                user=job.user,
                status=SourceDocument.Status.FAILED,
                error_code="UNHANDLED_ERROR",
                error_message=str(exc),
            )
        raise
    finally:
        # A readable document keeps its original until it is reviewed. One that
        # failed for good has no review to wait for, so the default policy lets
        # it go; a retention period the person chose still holds.
        expired = document.retention_deadline and document.retention_deadline <= timezone.now()
        abandoned = failed and (
            document.retention_policy == SourceDocument.RetentionPolicy.IMMEDIATE
        )
        if not retrying and (abandoned or expired):
            discard_source(document)


# Keep a named handler type available to integration checks that inspect the registry.
PROCESS_DOCUMENT_HANDLER: JobHandler = process_document_job
