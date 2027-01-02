from __future__ import annotations

import os
import shutil
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from PIL import Image

from apps.core.errors import InvalidRequestError
from apps.processing.forms import ScreenshotUploadForm
from apps.processing.models import ProcessingJob, SourceDocument
from apps.processing.sources import (
    decrypted_source,
    discard_source,
    read_source,
    source_available,
)
from apps.processing.storage import document_directory, safe_document_path
from apps.processing.upload_services import DuplicateUploadError, create_uploaded_document
from apps.processing.validation import ImageDimensionsTooLargeError, decode_stored_image


@pytest.fixture
def user(db: Any) -> Any:
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create_user("uploader@example.com", password="password")


@pytest.fixture
def unlocked(user: Any, settings: Any, tmp_path: Path) -> Any:
    """A user whose pages can decrypt, which the upload pages now have to."""

    import base64

    from apps.core.key_management import provision_user_data_key

    master_key = os.urandom(32)
    path = tmp_path / "master.key"
    path.write_text(base64.urlsafe_b64encode(master_key).decode(), encoding="ascii")
    path.chmod(0o600)
    settings.FIELD_ENCRYPTION_MASTER_KEY_FILE = str(path)
    provision_user_data_key(user=user, actor=user, master_key=master_key)
    return user


@pytest.fixture(autouse=True)
def clean_upload_tmp() -> Any:
    yield
    shutil.rmtree("/tmp/finance-ocr-tests", ignore_errors=True)


def screenshot(
    *, name: str = "statement.png", content_type: str = "image/png", size: tuple[int, int] = (2, 2)
) -> Any:
    output = BytesIO()
    image = Image.new("RGB", size, "white")
    image.save(output, format="PNG")
    return SimpleUploadedFile(name, output.getvalue(), content_type=content_type)


@pytest.mark.django_db
def test_upload_creates_document_and_queued_job(user: Any) -> None:
    document = create_uploaded_document(user=user, uploaded_file=screenshot())

    assert document.processing_status == SourceDocument.Status.QUEUED
    assert document.file_size > 0
    assert document.temporary_path == ""
    assert not document_directory(document.pk).exists()
    assert read_source(document, data_key=None) == screenshot().read()
    assert ProcessingJob.objects.get(document_id=document.pk).task_name == "process_document"
    assert user.audit_events.filter(event_type="screenshot_uploaded").exists()


@pytest.mark.django_db
def test_upload_request_id_is_propagated_to_the_queued_job(
    unlocked: Any, user: Any, client: Any
) -> None:
    client.force_login(user)

    response = client.post(
        reverse("upload-new"),
        {"screenshot": screenshot(), "retention_policy": SourceDocument.RetentionPolicy.IMMEDIATE},
        HTTP_X_REQUEST_ID="upload-request-123",
    )

    assert response.status_code == 302
    job = ProcessingJob.objects.get()
    assert job.payload["request_id"] == "upload-request-123"


@pytest.mark.django_db
def test_upload_form_rejects_unsupported_type() -> None:
    form = ScreenshotUploadForm(
        files=MultiValueDict({"screenshot": [screenshot(content_type="text/plain")]})
    )

    assert form.is_valid() is False
    assert "declared content type" in form.errors["screenshot"][0]


@pytest.mark.django_db
def test_upload_routes_are_authenticated_and_owner_scoped(user: Any, client: Any) -> None:
    client.force_login(user)
    assert client.get(reverse("upload-new")).status_code == 200
    document = create_uploaded_document(user=user, uploaded_file=screenshot())
    other = type(user).objects.create_user("other-uploader@example.com", password="password")
    client.force_login(other)

    assert client.get(reverse("upload-detail", args=[document.pk])).status_code == 404


@pytest.mark.django_db
def test_upload_detail_shows_processing_attempt_and_next_retry(
    unlocked: Any, user: Any, client: Any
) -> None:
    client.force_login(user)
    document = SourceDocument.objects.create(
        user=user,
        file_sha256=os.urandom(32).hex(),
        original_filename_encrypted="retry.png",
        mime_type="image/png",
        file_size=4,
        processing_status=SourceDocument.Status.QUEUED,
        processing_attempt_count=2,
        next_processing_attempt_at=timezone.now() + timedelta(seconds=30),
    )

    response = client.get(reverse("upload-detail", args=[document.pk]))

    assert response.status_code == 200
    content = response.content.decode()
    assert "Processing attempts: 2" in content
    assert "Next attempt:" in content


@pytest.mark.django_db
def test_upload_detail_renders_catalogued_processing_failure(
    unlocked: Any, user: Any, client: Any
) -> None:
    client.force_login(user)
    document = SourceDocument.objects.create(
        user=user,
        file_sha256=os.urandom(32).hex(),
        original_filename_encrypted="failed.png",
        mime_type="image/png",
        file_size=4,
        processing_status=SourceDocument.Status.FAILED,
        error_code="IMAGE_DECODE_FAILED",
    )

    response = client.get(reverse("upload-detail", args=[document.pk]))

    assert response.status_code == 200
    content = response.content.decode()
    assert "The screenshot could not be read." in content
    assert "Export the screenshot again and upload the new copy." in content


@pytest.mark.django_db
def test_service_rejects_malformed_image_before_persistence(user: Any) -> None:
    with pytest.raises(InvalidRequestError, match="decoded"):
        create_uploaded_document(
            user=user,
            uploaded_file=SimpleUploadedFile(
                "spoof.png", b"not-an-image", content_type="image/png"
            ),
        )

    assert SourceDocument.objects.filter(user=user).count() == 0
    assert ProcessingJob.objects.filter(user=user).count() == 0


@pytest.mark.django_db
@override_settings(MAX_UPLOAD_SIZE=10)
def test_service_rejects_oversized_payload_before_persistence(user: Any) -> None:
    with pytest.raises(InvalidRequestError, match="size limit"):
        create_uploaded_document(user=user, uploaded_file=screenshot())

    assert SourceDocument.objects.filter(user=user).count() == 0


@pytest.mark.django_db
@override_settings(MAX_UPLOAD_SIZE=10)
def test_streaming_limit_stops_underreported_payload_before_excess_bytes_are_written(
    user: Any,
) -> None:
    uploaded = screenshot()
    uploaded.size = 1

    with pytest.raises(InvalidRequestError, match="size limit"):
        create_uploaded_document(user=user, uploaded_file=uploaded)

    assert SourceDocument.objects.filter(user=user).count() == 0
    assert not list(Path("/tmp/finance-ocr-tests").glob("*/original.*"))


def test_upload_form_accepts_multiple_files() -> None:
    form = ScreenshotUploadForm(
        data={"retention_policy": "one_day"},
        files=MultiValueDict({"screenshot": [screenshot(), screenshot(name="second.png")]}),
    )

    assert form.is_valid()
    assert len(form.cleaned_data["screenshot"]) == 2


@pytest.mark.django_db
@override_settings(MAX_IMAGE_PIXELS=4)
def test_service_rejects_excessive_image_dimensions_before_persistence(user: Any) -> None:
    with pytest.raises(ImageDimensionsTooLargeError) as raised:
        create_uploaded_document(user=user, uploaded_file=screenshot(size=(3, 2)))

    assert raised.value.code == "IMAGE_DIMENSIONS_TOO_LARGE"
    assert SourceDocument.objects.filter(user=user).count() == 0


@pytest.mark.django_db
def test_duplicate_fingerprint_is_scoped_to_one_user(user: Any) -> None:
    first = create_uploaded_document(user=user, uploaded_file=screenshot())

    with pytest.raises(DuplicateUploadError) as raised:
        create_uploaded_document(user=user, uploaded_file=screenshot())
    assert raised.value.document.pk == first.pk

    other = type(user).objects.create_user("other-fingerprint@example.com", password="password")
    second = create_uploaded_document(user=other, uploaded_file=screenshot())
    assert second.pk != first.pk


@pytest.mark.django_db
def test_filename_traversal_cannot_change_private_storage_location(user: Any) -> None:
    document = create_uploaded_document(
        user=user,
        uploaded_file=screenshot(name="../../outside.png"),
    )

    with decrypted_source(document, data_key=None) as path:
        assert path.name == "original.png"
        assert path.parent.parent == document_directory(document.pk)
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.django_db
def test_cleanup_failure_is_recorded_as_a_safe_code(user: Any, monkeypatch: Any) -> None:
    document = create_uploaded_document(user=user, uploaded_file=screenshot())
    leftover = document_directory(document.pk) / "original.png"
    leftover.parent.mkdir()
    leftover.write_bytes(b"left by an older version")
    document.temporary_path = str(leftover)
    document.save(update_fields=["temporary_path"])

    def fail_cleanup(path: Any, *args: Any, **kwargs: Any) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr("apps.processing.cleanup.shutil.rmtree", fail_cleanup)
    from apps.processing.cleanup import cleanup_document_storage

    assert cleanup_document_storage(document.pk, document.temporary_path) is False
    document.refresh_from_db()
    assert document.cleanup_error_code == "CLEANUP_FAILED"
    monkeypatch.undo()


@pytest.mark.django_db
def test_storage_rejects_traversal_and_symlink_paths(user: Any) -> None:
    document = create_uploaded_document(user=user, uploaded_file=screenshot())
    with pytest.raises(ValueError, match="outside"):
        safe_document_path(document.pk, document_directory(document.pk) / "../escape")


@pytest.mark.django_db
def test_private_worker_decode_uses_validated_dimensions_before_opencv(user: Any) -> None:
    document = create_uploaded_document(user=user, uploaded_file=screenshot(size=(3, 2)))

    with decrypted_source(document, data_key=None) as path:
        decoded = decode_stored_image(path)

    assert decoded.shape[:2] == (2, 3)


def test_the_filename_is_sealed_and_shown_only_when_opened(
    unlocked: Any, client: Any, settings: Any
) -> None:
    settings.FIELD_ENCRYPTION_REQUIRED = True
    client.force_login(unlocked)

    client.post(
        reverse("upload-new"),
        {
            "screenshot": screenshot(name="salary-august.png"),
            "retention_policy": SourceDocument.RetentionPolicy.IMMEDIATE,
        },
    )

    document = SourceDocument.objects.get()
    assert document.original_filename_encrypted.startswith("v1.")
    assert "salary" not in str(document)
    for page in (reverse("upload-list"), reverse("upload-detail", args=[document.pk])):
        assert "salary-august.png" in client.get(page).content.decode()


@pytest.mark.django_db
def test_an_upload_without_a_key_is_refused_in_production(user: Any, settings: Any) -> None:
    from apps.core.encrypted_fields import PlaintextWriteError

    settings.FIELD_ENCRYPTION_REQUIRED = True

    with pytest.raises(PlaintextWriteError):
        create_uploaded_document(user=user, uploaded_file=screenshot())


@pytest.mark.django_db
@pytest.mark.parametrize("status", [SourceDocument.Status.FAILED, SourceDocument.Status.DELETED])
def test_a_lost_screenshot_can_be_uploaded_again(user: Any, status: str) -> None:
    """Both pages tell the person to upload it again, so that has to work."""

    first = create_uploaded_document(user=user, uploaded_file=screenshot())
    ProcessingJob.objects.update(status=ProcessingJob.Status.FAILED)
    discard_source(first)
    SourceDocument.objects.filter(pk=first.pk).update(
        processing_status=status,
        error_code="OCR_PARSE_HANDOFF_FAILED",
        original_deleted_at=timezone.now(),
    )

    again = create_uploaded_document(user=user, uploaded_file=screenshot())

    assert again.pk == first.pk
    again.refresh_from_db()
    assert again.processing_status == SourceDocument.Status.QUEUED
    assert again.original_deleted_at is None
    assert again.error_code == ""
    assert source_available(again)
    assert ProcessingJob.objects.filter(status=ProcessingJob.Status.QUEUED).count() == 1


@pytest.mark.django_db
def test_a_deleted_screenshot_already_in_the_books_is_still_a_duplicate(user: Any) -> None:
    from apps.observations.models import ImportedObservation
    from tests.factories import make_account, make_transaction

    document = create_uploaded_document(user=user, uploaded_file=screenshot())
    ProcessingJob.objects.all().delete()
    ImportedObservation.objects.create(
        user=user,
        source_document=document,
        canonical_transaction=make_transaction(user, make_account(user)),
        review_status=ImportedObservation.ReviewStatus.ACCEPTED,
    )
    SourceDocument.objects.update(processing_status=SourceDocument.Status.DELETED)

    with pytest.raises(DuplicateUploadError):
        create_uploaded_document(user=user, uploaded_file=screenshot())
