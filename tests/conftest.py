"""Fixtures shared across the suite. A module's own fixture of the same name wins."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

import pytest

from apps.core.blind_index import SearchKey
from apps.core.key_management import get_user_data_key, get_user_search_key


@pytest.fixture
def master_key(tmp_path: Path, settings: Any) -> bytes:
    """A real key file, with everything written to disk kept under ``tmp_path``."""

    key = os.urandom(32)
    path = tmp_path / "master.key"
    path.write_text(base64.urlsafe_b64encode(key).decode(), encoding="ascii")
    path.chmod(0o600)
    settings.FIELD_ENCRYPTION_MASTER_KEY_FILE = str(path)
    settings.DOCUMENT_TMP_ROOT = str(tmp_path / "documents")
    settings.EXPORT_TMP_ROOT = str(tmp_path / "exports")
    return key


@pytest.fixture
def data_key(owner: Any, master_key: bytes) -> bytes:
    return get_user_data_key(user=owner, actor=owner, master_key=master_key)


@pytest.fixture
def search_key(owner: Any, master_key: bytes) -> SearchKey:
    return get_user_search_key(user=owner, actor=owner, master_key=master_key)
