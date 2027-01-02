from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID

from django.conf import settings

ALLOWED_UPLOAD_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


def document_directory(document_id: UUID) -> Path:
    raw_root = Path(settings.DOCUMENT_TMP_ROOT)
    if raw_root.is_symlink():
        raise ValueError("The document temporary root cannot be a symlink.")
    root = raw_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    directory = (root / str(document_id)).resolve()
    if directory.parent != root or directory.name != str(document_id):
        raise ValueError("Invalid document storage path.")
    return directory


def safe_document_path(document_id: UUID, path: str | Path) -> Path:
    directory = document_directory(document_id)
    raw_candidate = Path(path)
    if raw_candidate.is_symlink():
        raise ValueError("The temporary file cannot be a symlink.")
    candidate = raw_candidate.resolve()
    if not candidate.is_relative_to(directory):
        raise ValueError("The temporary file is outside the document directory.")
    return candidate
