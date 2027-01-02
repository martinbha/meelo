"""The encrypted original: kept until review, then gone, and never readable at rest.

Driven through upload, the worker, and the review page, because each of them
used to have its own idea of when a screenshot was deleted.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.core.crypto import is_encrypted_value
from apps.core.key_management import get_user_data_key, load_master_key
from apps.core.rotation import encrypted_models, rotate_user
from apps.observations.models import ImportedObservation
from apps.observations.review import accept_observation, merge_observations, reject_observation
from apps.ocr.pipeline import OcrPipelineError
from apps.processing.models import ProcessingJob, RetainedSource, SourceDocument
from apps.processing.retention import expire_documents
from apps.processing.services import process_one_job
from apps.processing.sources import read_source, source_available
from tests.factories import make_account, make_user
from tests.test_pipeline_failure_modes import worker_user as worker_user
from tests.test_uploads import screenshot

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(worker_user: Any, client: Any, settings: Any) -> Any:
    settings.FIELD_ENCRYPTION_REQUIRED = True
    client.force_login(worker_user)
    return worker_user


def key_of(user: Any) -> bytes:
    return get_user_data_key(user=user, actor=user, master_key=load_master_key())


def upload(client: Any, policy: str = "immediate") -> SourceDocument:
    response = client.post(
        reverse("upload-new"), {"screenshot": screenshot(), "retention_policy": policy}
    )
    assert response.status_code == 302, response.context["form"].errors
    return SourceDocument.objects.get()


def stored_files(settings: Any) -> list[Path]:
    return [path for path in Path(settings.DOCUMENT_TMP_ROOT).rglob("*") if path.is_file()]


def process(monkeypatch: Any, settings: Any, *, rows: int = 2, error: Any = None) -> list[Path]:
    """Run the worker with recognition replaced by rows; returns files it saw."""

    seen: list[Path] = []

    def recognise(*, document: SourceDocument, source_path: Path, user: Any) -> None:
        assert source_path.read_bytes() == screenshot().read()
        seen.append(source_path)
        if error:
            raise error
        account = make_account(user, name_blind_index=f"account-{ProcessingJob.objects.count()}")
        for index in range(rows):
            row = ImportedObservation(
                user=user,
                source_document=document,
                row_index=index,
                import_key=f"{document.pk}-{index}-{document.processing_attempt_count}",
                occurred_at="2026-08-15",
                currency="KRW",
                direction="debit",
                transaction_type_guess="purchase",
                overall_confidence=0.99,
                financial_account_guess=account,
            )
            row.encrypt_fields({"amount_encrypted": f"{index + 1}00:KRW"}, key=key_of(user))
            row.save()

    monkeypatch.setattr("apps.processing.pipeline.execute_document_ocr", recognise)
    assert process_one_job()
    assert stored_files(settings) == []
    return seen


def rows_of(document: SourceDocument) -> list[ImportedObservation]:
    return list(ImportedObservation.objects.filter(source_document=document).order_by("row_index"))


def test_the_original_is_never_stored_readable(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    document = upload(client)

    source = RetainedSource.objects.get()
    assert is_encrypted_value(source.image_encrypted)
    assert stored_files(settings) == []

    seen = process(monkeypatch, settings)
    assert len(seen) == 1 and not seen[0].exists()
    assert read_source(document, data_key=key_of(owner)) == screenshot().read()
    image = client.get(reverse("document-image", args=[document.pk]))
    assert image.content == screenshot().read()
    assert client.get(reverse("observation-review", args=[document.pk])).context["has_image"]


def test_the_default_policy_keeps_the_original_until_the_last_decision(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    document = upload(client)
    process(monkeypatch, settings, rows=3)
    first, second, third = rows_of(document)

    accept_observation(first.pk, user=owner, data_key=key_of(owner))
    reject_observation(second.pk, user=owner)
    document.refresh_from_db()
    assert source_available(document)
    assert document.processing_status == SourceDocument.Status.READY_FOR_REVIEW

    merge_observations(user=owner, winner_id=first.pk, duplicate_ids=[third.pk])
    document.refresh_from_db()
    assert document.processing_status == SourceDocument.Status.CONFIRMED
    assert document.original_deleted_at is not None
    assert not source_available(document)
    assert owner.canonical_transactions.count() == 1
    event = owner.audit_events.get(event_type="screenshot_deleted")
    assert event.metadata["reason"] == "reviewed"


def test_a_corrected_row_is_still_waiting(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    document = upload(client)
    process(monkeypatch, settings)
    first, second = rows_of(document)
    ImportedObservation.objects.filter(pk=first.pk).update(review_status="corrected")

    reject_observation(second.pk, user=owner)

    document.refresh_from_db()
    assert document.processing_status == SourceDocument.Status.READY_FOR_REVIEW
    assert source_available(document)


def test_a_chosen_period_outlives_the_review_and_then_expires(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    document = upload(client, "seven_days")
    process(monkeypatch, settings, rows=1)
    accept_observation(rows_of(document)[0].pk, user=owner, data_key=key_of(owner))
    document.refresh_from_db()
    assert document.processing_status == SourceDocument.Status.CONFIRMED

    assert expire_documents(now=timezone.now() + timedelta(days=6)) == 0
    assert source_available(document)
    assert expire_documents(now=timezone.now() + timedelta(days=8)) == 1

    document.refresh_from_db()
    assert not source_available(document)
    assert document.processing_status == SourceDocument.Status.CONFIRMED
    assert client.get(reverse("document-image", args=[document.pk])).status_code == 404
    assert owner.canonical_transactions.count() == 1


def test_an_abandoned_review_loses_its_original_after_thirty_days(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    document = upload(client)
    process(monkeypatch, settings)
    assert expire_documents(now=timezone.now() + timedelta(days=29)) == 0
    assert expire_documents(now=timezone.now() + timedelta(days=31)) == 1
    assert len(rows_of(document)) == 2


@pytest.mark.parametrize(("policy", "kept"), [("immediate", False), ("one_day", True)])
def test_a_permanent_failure_keeps_only_a_chosen_period(
    owner: Any, client: Any, monkeypatch: Any, settings: Any, policy: str, kept: bool
) -> None:
    document = upload(client, policy)
    process(
        monkeypatch,
        settings,
        error=OcrPipelineError("unreadable", code="OCR_PARSE_HANDOFF_FAILED", retryable=False),
    )
    document.refresh_from_db()
    assert document.processing_status == SourceDocument.Status.FAILED
    assert source_available(document) is kept


def test_an_unexpected_failure_keeps_the_original_for_its_retry(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    document = upload(client)

    process(monkeypatch, settings, error=RuntimeError("engine fell over"))

    job = ProcessingJob.objects.get()
    assert (job.status, job.last_error_code) == (ProcessingJob.Status.QUEUED, "UNHANDLED_ERROR")
    assert source_available(document)

    ProcessingJob.objects.update(available_at=timezone.now())
    process(monkeypatch, settings)
    document.refresh_from_db()
    assert document.processing_status == SourceDocument.Status.READY_FOR_REVIEW


def test_a_missing_original_is_refused_then_restored_without_new_rows(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    document = upload(client)
    process(monkeypatch, settings)
    expire_documents(now=timezone.now() + timedelta(days=31))
    jobs = ProcessingJob.objects.count()

    client.post(reverse("document-reprocess", args=[document.pk]))
    assert ProcessingJob.objects.count() == jobs

    upload(client, "one_day")
    document.refresh_from_db()
    assert source_available(document)
    assert document.original_deleted_at is None
    assert document.processing_status == SourceDocument.Status.READY_FOR_REVIEW
    assert len(rows_of(document)) == 2
    assert ProcessingJob.objects.count() == jobs

    client.post(reverse("document-reprocess", args=[document.pk]))
    assert ProcessingJob.objects.count() == jobs + 1


def test_an_original_that_cannot_be_opened_is_not_queued(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    document = upload(client)
    process(monkeypatch, settings)
    RetainedSource.objects.update(image_encrypted="v1.1.AAAA.AAAA.AAAA")

    client.post(reverse("document-reprocess", args=[document.pk]))

    document.refresh_from_db()
    assert document.processing_status == SourceDocument.Status.READY_FOR_REVIEW


def test_another_user_cannot_reach_the_original(owner: Any, client: Any) -> None:
    document = upload(client)
    client.force_login(make_user())
    assert client.get(reverse("document-image", args=[document.pk])).status_code == 404


def test_deleting_the_upload_deletes_the_original(owner: Any, client: Any) -> None:
    document = upload(client)
    client.post(reverse("upload-delete", args=[document.pk]))
    assert not RetainedSource.objects.exists()
    document.refresh_from_db()
    assert document.processing_status == SourceDocument.Status.DELETED


def test_key_rotation_moves_the_original(owner: Any, client: Any) -> None:
    document = upload(client)
    new_key = b"n" * 32
    spec = next(item for item in encrypted_models() if item.label == "processing.RetainedSource")
    report = rotate_user(
        user=owner,
        old_key=key_of(owner),
        new_key=new_key,
        new_version=2,
        models=[spec],
    )
    assert report.rows_rewritten == 1
    assert read_source(document, data_key=new_key) == screenshot().read()
