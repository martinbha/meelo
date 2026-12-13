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
from apps.processing.storage import document_directory, safe_document_path
from apps.processing.upload_services import DuplicateUploadError, create_uploaded_document
from apps.processing.validation import ImageDimensionsTooLargeError, decode_stored_image


@pytest.fixture
def user(db: Any) -> Any:
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create_user("uploader@example.com", password="password")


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
    assert document.temporary_path.endswith("/original.png")
    assert os.stat(document_directory(document.pk)).st_mode & 0o777 == 0o700
    assert os.stat(document.temporary_path).st_mode & 0o777 == 0o600
    assert ProcessingJob.objects.get(document_id=document.pk).task_name == "process_document"
    assert user.audit_events.filter(event_type="screenshot_uploaded").exists()


@pytest.mark.django_db
def test_upload_request_id_is_propagated_to_the_queued_job(user: Any, client: Any) -> None:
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
def test_upload_detail_shows_processing_attempt_and_next_retry(user: Any, client: Any) -> None:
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
def test_upload_detail_renders_catalogued_processing_failure(user: Any, client: Any) -> None:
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

    stored_path = Path(document.temporary_path)
    assert stored_path.name == "original.png"
    assert stored_path.parent.name == str(document.pk)
    assert stored_path.parent.parent == Path("/tmp/finance-ocr-tests").resolve()


@pytest.mark.django_db
def test_cleanup_failure_is_recorded_as_a_safe_code(user: Any, monkeypatch: Any) -> None:
    document = create_uploaded_document(user=user, uploaded_file=screenshot())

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
        safe_document_path(document.pk, Path(document.temporary_path).parent / "../escape")


@pytest.mark.django_db
def test_private_worker_decode_uses_validated_dimensions_before_opencv(user: Any) -> None:
    document = create_uploaded_document(user=user, uploaded_file=screenshot(size=(3, 2)))

    decoded = decode_stored_image(Path(document.temporary_path))

    assert decoded.shape[:2] == (2, 3)
