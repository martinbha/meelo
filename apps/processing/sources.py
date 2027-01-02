"""The retained original: encrypted at rest, readable only through its owner's key.

An upload is encrypted before its request ends and stored with the document's
other encrypted values. That gives it what they already have — key rotation,
backups, and deletion in the same transaction as the decision that caused it —
and means a restart or a lost temporary volume cannot lose a screenshot that is
still waiting for review.

Recognition needs a file, so each attempt decrypts its own short-lived copy
under ``DOCUMENT_TMP_ROOT`` and removes it however the attempt ends.

Documents uploaded before this existed have a plaintext file there instead. It
stays readable here, and is encrypted the next time the document is processed.
"""

from __future__ import annotations

import base64
import binascii
import os
import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from django.utils import timezone

from apps.core.crypto import EncryptionError
from apps.core.encrypted_fields import require_encryption_key
from apps.core.errors import InvalidRequestError

from .cleanup import cleanup_document_storage
from .models import RetainedSource, SourceDocument
from .storage import ALLOWED_UPLOAD_TYPES, document_directory, safe_document_path


class SourceUnavailableError(InvalidRequestError):
    """The original was deleted, expired, or can no longer be opened."""

    code = "SOURCE_UNAVAILABLE"


def retain_source(
    document: SourceDocument, image: bytes, *, data_key: bytes | None, key_version: int = 1
) -> None:
    """Store the original for this document, replacing any earlier copy."""

    require_encryption_key(data_key, field="processing.RetainedSource.image_encrypted")
    source = RetainedSource(user_id=document.user_id, document=document)
    encoded = base64.b64encode(image).decode("ascii")
    if data_key is not None:
        source.encrypt_fields({"image_encrypted": encoded}, key=data_key, key_version=key_version)
    else:
        source.image_encrypted = encoded
    RetainedSource.objects.filter(document=document).delete()
    source.save(force_insert=True)


def _unencrypted_file(document: SourceDocument) -> Path | None:
    """The plaintext original an upload made before encrypted retention left."""

    if not document.temporary_path:
        return None
    path = safe_document_path(document.pk, document.temporary_path)
    return path if path.is_file() else None


def source_available(document: SourceDocument) -> bool:
    """Whether there is an original to show or read again."""

    if RetainedSource.objects.filter(document=document).exists():
        return True
    try:
        return _unencrypted_file(document) is not None
    except ValueError:
        return False


def read_source(document: SourceDocument, *, data_key: bytes | None) -> bytes:
    """The original image's bytes, for the document's owner."""

    source = RetainedSource.objects.filter(document=document).first()
    try:
        if source is not None:
            encoded = source.read_field("image_encrypted", key=data_key)
            return base64.b64decode(encoded, validate=True)
        path = _unencrypted_file(document)
        if path is not None:
            return path.read_bytes()
    except (EncryptionError, binascii.Error, OSError, ValueError) as exc:
        raise SourceUnavailableError("The original screenshot could not be opened.") from exc
    raise SourceUnavailableError("The original screenshot is no longer stored.")


def encrypt_leftover_file(document: SourceDocument, *, data_key: bytes, key_version: int) -> None:
    """Move a pre-upgrade plaintext original into encrypted storage."""

    path = _unencrypted_file(document)
    if path is None:
        return
    if not RetainedSource.objects.filter(document=document).exists():
        retain_source(document, path.read_bytes(), data_key=data_key, key_version=key_version)
    cleanup_document_storage(document.pk, document.temporary_path)


@contextmanager
def decrypted_source(document: SourceDocument, *, data_key: bytes | None) -> Iterator[Path]:
    """A private plaintext copy for one attempt, gone when the attempt ends.

    Each attempt gets its own directory. An attempt that outlived its lease can
    then only ever remove its own files, not those of the one that replaced it.
    """

    image = read_source(document, data_key=data_key)
    parent = document_directory(document.pk)
    parent.mkdir(mode=0o700, exist_ok=True)
    attempt = parent / uuid.uuid4().hex
    attempt.mkdir(mode=0o700)
    try:
        path = attempt / f"original{ALLOWED_UPLOAD_TYPES.get(document.mime_type, '.png')}"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as destination:
            destination.write(image)
        yield path
    finally:
        shutil.rmtree(attempt, ignore_errors=True)
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()


def discard_source(document: SourceDocument) -> bool:
    """Delete the original and say so on the document. Safe to repeat.

    Returns ``False`` when a leftover plaintext file could not be removed. The
    document is then not marked as deleted, so the next cleanup tries again.
    """

    RetainedSource.objects.filter(document=document).delete()
    if not cleanup_document_storage(document.pk, document.temporary_path):
        return False
    SourceDocument.objects.filter(pk=document.pk, original_deleted_at=None).update(
        original_deleted_at=timezone.now()
    )
    return True
