"""The parts of a first deployment that only fail on a first deployment."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from django.conf import settings as django_settings
from django.core.management import CommandError, call_command
from django.utils import timezone

from apps.core.models import WorkerHeartbeat
from apps.processing.models import ProcessingJob
from tests.factories import make_user

ROOT = Path(django_settings.BASE_DIR)


def run_in_production(*arguments: str, key: Path) -> subprocess.CompletedProcess[str]:
    environment = {
        "PATH": os.environ["PATH"],
        "DJANGO_SETTINGS_MODULE": "tests.production_settings",
        "DJANGO_SECRET_KEY": "only-for-this-test",
        "DJANGO_ALLOWED_HOSTS": "localhost",
        "FIELD_ENCRYPTION_MASTER_KEY_FILE": str(key),
    }
    return subprocess.run(
        [sys.executable, "manage.py", *arguments],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_first_key_can_be_written_under_production_settings(tmp_path: Path) -> None:
    key = tmp_path / "field-encryption-master-key"
    generate = ("master_key", "generate", "--path", str(key))

    first = run_in_production(*generate, key=key)
    assert first.returncode == 0, first.stderr
    assert key.stat().st_mode & 0o777 == 0o600
    written = key.read_text()
    assert written not in first.stdout + first.stderr

    again = run_in_production(*generate, key=key)
    assert again.returncode != 0
    assert key.read_text() == written


@pytest.mark.parametrize("command", [("check",), ("master_key", "verify"), ("migrate",)])
def test_nothing_else_starts_without_a_key(tmp_path: Path, command: tuple[str, ...]) -> None:
    result = run_in_production(*command, key=tmp_path / "missing")
    assert result.returncode != 0
    assert "master key" in result.stderr


def test_only_the_key_service_runs_without_the_secret() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    application = {
        name: service for name, service in compose["services"].items() if "build" in service
    }
    without = [name for name, service in application.items() if not service.get("secrets")]
    assert without == ["init-key"]
    service = application["init-key"]
    assert service["network_mode"] == "none"
    assert service["profiles"] == ["tools"]
    written = f"./secrets/{Path(service['command'][-1]).name}"
    assert written in compose["secrets"]["field_encryption_master_key"]["file"]


def check_worker() -> str:
    output = StringIO()
    call_command("check_worker", stdout=output)
    return output.getvalue()


@pytest.fixture
def worker(db: Any, monkeypatch: Any) -> Any:
    monkeypatch.setattr("socket.gethostname", lambda: "worker-1")

    def beat(age: int, host: str = "worker-1") -> None:
        WorkerHeartbeat.objects.create(
            worker_id=f"{host}:7", last_seen_at=timezone.now() - timedelta(seconds=age)
        )

    return beat


def test_a_worker_is_healthy_while_it_polls(worker: Any) -> None:
    with pytest.raises(CommandError, match="has not started"):
        check_worker()
    worker(5)
    assert "taking jobs" in check_worker()


def test_another_containers_heartbeat_does_not_count(worker: Any) -> None:
    worker(5, host="worker-2")
    with pytest.raises(CommandError):
        check_worker()


@pytest.mark.parametrize(("started", "healthy"), [(590, True), (610, False), (901, False)], ids=str)
def test_a_long_job_is_healthy_until_it_is_overdue(
    worker: Any, settings: Any, started: int, healthy: bool
) -> None:
    """The heartbeat is 600 seconds old; only a job claimed since explains that."""

    settings.PROCESSING_STUCK_AFTER_SECONDS = 900
    worker(600)
    with pytest.raises(CommandError, match="stopped"):
        check_worker()
    user = make_user()
    ProcessingJob.objects.create(
        user=user,
        document_id=uuid4(),
        task_name="process_document",
        status=ProcessingJob.Status.RUNNING,
        locked_at=timezone.now() - timedelta(seconds=started),
    )
    if healthy:
        assert "running a job" in check_worker()
    else:
        with pytest.raises(CommandError, match="stopped"):
            check_worker()
