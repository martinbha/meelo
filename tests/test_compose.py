import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import run_ocr_image_smoke

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_compose_has_required_redis_free_services() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text()

    assert "web:" in compose
    assert "worker:" in compose
    assert "postgres:" in compose
    assert "proxy:" in compose
    assert "redis" not in compose.lower()
    assert "celery" not in compose.lower()
    assert "DOCUMENT_TMP_ROOT: /run/finance-ocr" in compose
    assert compose.count("healthcheck:") == 4
    assert "http://127.0.0.1:8000/health/" in compose
    assert "connection.ensure_connection()" in compose
    assert "finance_ocr_tmp:/run/finance-ocr" in compose


def test_the_database_is_not_reachable_from_the_host() -> None:
    """A published database port is one firewall mistake away from the internet."""

    import yaml

    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())

    assert "ports" not in compose["services"]["postgres"]
    assert compose["services"]["postgres"]["networks"] == ["internal"]
    assert compose["networks"]["internal"]["internal"] is True
    # Only the proxy faces outward.
    assert compose["services"]["proxy"]["networks"] == ["edge"]
    assert "ports" not in compose["services"]["worker"]


def test_production_compose_exposes_only_proxy_ports() -> None:
    """The production file publishes the proxy and no application service."""

    import yaml

    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    published = {
        name: service["ports"]
        for name, service in compose["services"].items()
        if "ports" in service
    }

    assert published == {"proxy": ["80:80", "443:443"]}


def test_development_compose_binds_postgres_to_loopback() -> None:
    import yaml

    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.dev.yml").read_text())

    assert compose["services"]["postgres"]["ports"] == ["127.0.0.1:${POSTGRES_DEV_PORT:-5432}:5432"]


def test_services_are_bounded_and_restartable() -> None:
    import yaml

    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    for name in ("web", "worker", "postgres", "proxy"):
        service = compose["services"][name]
        limits = service["deploy"]["resources"]["limits"]
        assert limits["cpus"]
        assert limits["memory"]
        assert service["restart"] == "unless-stopped"
        assert service["healthcheck"]["retries"] > 0

    tmp_volume = compose["volumes"]["finance_ocr_tmp"]
    assert tmp_volume["driver_opts"]["type"] == "tmpfs"
    assert "size=512m" in tmp_volume["driver_opts"]["o"]
    assert compose["services"]["worker"]["stop_grace_period"] == "2m"


def test_systemd_gives_the_worker_time_to_handle_sigterm() -> None:
    service = (PROJECT_ROOT / "deploy/systemd/finance-ocr-worker.service").read_text()

    assert "KillSignal=SIGTERM" in service
    assert "docker compose stop --timeout 120 worker" in service
    assert "TimeoutStopSec=130" in service


def test_the_web_process_does_not_connect_as_the_superuser() -> None:
    """The role that is exposed to the network is not the one that owns the schema."""

    import yaml

    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    postgres = compose["services"]["postgres"]["environment"]

    for service in ("web", "worker"):
        user = compose["services"][service]["environment"]["POSTGRES_USER"]
        assert "POSTGRES_APP_USER" in user
        assert "OWNER" not in user

    assert "POSTGRES_OWNER_USER" in postgres["POSTGRES_USER"]


def test_the_role_bootstrap_grants_least_privilege() -> None:
    script = (PROJECT_ROOT / "deploy" / "postgres" / "init" / "10-roles.sh").read_text()

    for role in ("finance_migrate", "finance_app", "finance_backup", "finance_readonly"):
        assert f"CREATE ROLE {role} LOGIN" in script
    # The application gets rows, not structure.
    assert (
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO finance_app"
        in script
    )
    assert "GRANT ALL ON SCHEMA public TO finance_migrate" in script
    # Backup reads and never writes.
    assert "GRANT SELECT ON ALL TABLES IN SCHEMA public TO finance_backup" in script
    assert "INSERT" not in script.split("finance_backup;")[-1]
    # Read-only access is explicit and cannot retain stale table or sequence grants.
    assert "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM finance_readonly" in script
    assert "GRANT SELECT ON ALL TABLES IN SCHEMA public TO finance_readonly" in script
    assert "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM finance_readonly" in script
    # Nothing is granted to everybody.
    assert "REVOKE ALL ON SCHEMA public FROM PUBLIC" in script
    assert "REVOKE ALL ON DATABASE" in script
    # And a table created by the next migration is covered too.
    assert script.count("ALTER DEFAULT PRIVILEGES") == 5
    # pg_dump needs sequence positions as well as rows.
    assert "GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO finance_backup" in script


def test_role_passwords_are_never_interpolated_into_sql() -> None:
    """An apostrophe in a password would otherwise be accepted as SQL."""

    script = (PROJECT_ROOT / "deploy" / "postgres" / "init" / "10-roles.sh").read_text()

    for name in (
        "POSTGRES_APP_PASSWORD",
        "POSTGRES_MIGRATION_PASSWORD",
        "POSTGRES_BACKUP_PASSWORD",
        "POSTGRES_READONLY_PASSWORD",
    ):
        # Passed as a psql variable, never pasted into the statement text.
        assert f"${{{name}}}" not in script
        assert f'--set {name.split("_")[1].lower()}_password="${name}"' in script
    # And quoted by psql with %L rather than by hand.
    assert script.count("PASSWORD %L") == 4


def test_django_reads_the_application_role_outside_compose() -> None:
    """Running without Docker still has to connect as something."""

    env = (PROJECT_ROOT / ".env.example").read_text()

    assert "POSTGRES_USER=finance_app" in env
    assert "POSTGRES_PASSWORD=" in env


def test_the_bootstrap_is_idempotent() -> None:
    """A container restart over an existing volume must not fail."""

    script = (PROJECT_ROOT / "deploy" / "postgres" / "init" / "10-roles.sh").read_text()

    assert script.count("WHERE NOT EXISTS (SELECT FROM pg_roles") == 4


def test_every_role_password_is_required_rather_than_defaulted() -> None:
    """A default password is a password somebody keeps."""

    compose = (PROJECT_ROOT / "docker-compose.yml").read_text()

    for name in (
        "POSTGRES_OWNER_PASSWORD",
        "POSTGRES_APP_PASSWORD",
        "POSTGRES_MIGRATION_PASSWORD",
        "POSTGRES_BACKUP_PASSWORD",
        "POSTGRES_READONLY_PASSWORD",
    ):
        assert f"${{{name}:?" in compose


def test_the_migration_alias_uses_its_own_role() -> None:
    """Production reaches one database through two roles."""

    from config.settings import base

    source = (PROJECT_ROOT / "config" / "settings" / "base.py").read_text()

    assert set(base.DATABASES) >= {"default", "migration"}
    # A deploy is short; the privileged role must not stay connected after it.
    assert base.DATABASES["migration"]["CONN_MAX_AGE"] == 0
    # One database, so Django must not try to build a second for tests.
    assert base.DATABASES["migration"]["TEST"] == {"MIRROR": "default"}
    # The alias reads its own credentials, falling back only so a single-role
    # development database still works.
    assert 'os.getenv("POSTGRES_MIGRATION_USER"' in source
    assert "POSTGRES_MIGRATION_PASSWORD" in source


def test_postgres_ci_runs_migrations_and_the_full_suite() -> None:
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "checks.yml").read_text()
    postgres = workflow.split("  postgres:", 1)[1]
    assert "uv run python manage.py migrate" in postgres
    assert "uv run python manage.py makemigrations --check --dry-run" in postgres
    assert "uv run pytest" in postgres
    assert "DJANGO_SETTINGS_MODULE: config.settings.ci" in postgres


def test_backup_restore_ci_uses_a_disposable_postgres_runner() -> None:
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "checks.yml").read_text()
    backup_restore = workflow.split("  backup_restore:", 1)[1]

    assert "Backup and restore integration" in backup_restore
    assert "./scripts/run_postgres_backup_tests.sh" in backup_restore


def test_security_ci_smoke_tests_the_built_application_image() -> None:
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "checks.yml").read_text()
    security = workflow.split("  security:", 1)[1]

    assert "docker build --tag finance-ocr:ci ." in security
    assert "./scripts/smoke_test_image.sh finance-ocr:ci" in security


@pytest.mark.parametrize(
    ("failure", "expected_returncode"),
    [("timeout", 124), ("docker_start", 1), ("container_exit", 125)],
)
def test_image_smoke_failure_removes_only_its_named_container(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    expected_returncode: int,
) -> None:
    container_name = "meelo-image-ocr-smoke-test"
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(command)
        if command[:2] == ["docker", "run"]:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, run_ocr_image_smoke.TIMEOUT_SECONDS)
            if failure == "docker_start":
                raise OSError("Docker could not start")
            return subprocess.CompletedProcess(command, 125)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(run_ocr_image_smoke.subprocess, "run", fake_run)

    result = run_ocr_image_smoke.main(["finance-ocr:ci", container_name])

    assert result == expected_returncode
    run_command, cleanup_command = calls
    assert run_command[:4] == ["docker", "run", "--rm", "--name"]
    assert run_command[4] == container_name
    assert cleanup_command == ["docker", "rm", "--force", container_name]


def test_image_smoke_does_not_remove_a_successful_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(run_ocr_image_smoke.subprocess, "run", fake_run)

    result = run_ocr_image_smoke.main(["finance-ocr:ci", "meelo-image-ocr-smoke-test"])

    assert result == 0
    assert len(calls) == 1
    assert calls[0][:2] == ["docker", "run"]


def _compose() -> dict[str, Any]:
    import yaml

    loaded: dict[str, Any] = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    return loaded


def test_the_temp_volume_belongs_to_the_image_user() -> None:
    """A root-owned mount refuses every upload the non-root process makes."""

    options = _compose()["volumes"]["finance_ocr_tmp"]["driver_opts"]["o"]
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text()

    assert "uid=10001,gid=10001" in options
    assert "--uid 10001" in dockerfile
    assert "--gid 10001" in dockerfile


@pytest.mark.django_db
def test_the_web_health_check_is_accepted_by_production_settings(
    client: Any, settings: Any
) -> None:
    """Run the real probe's headers against a real-domain, HTTPS-only deployment."""

    probe = _compose()["services"]["web"]["healthcheck"]["test"][-1]
    assert "'X-Forwarded-Proto': 'https'" in probe
    assert "DJANGO_ALLOWED_HOSTS" in probe

    settings.SECURE_SSL_REDIRECT = True
    settings.SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    settings.ALLOWED_HOSTS = ["finance.example.com"]
    response = client.get(
        "/health/", headers={"host": "finance.example.com", "x-forwarded-proto": "https"}
    )

    assert response.status_code == 200


def test_every_documented_setting_reaches_the_application() -> None:
    environment = _compose()["services"]["web"]["environment"]

    for name in (
        "DJANGO_SECURE_SSL_REDIRECT",
        "DJANGO_HSTS_SECONDS",
        "DJANGO_CSRF_TRUSTED_ORIGINS",
        "TRUSTED_PROXY_COUNT",
        "AUTOMATIC_RECONCILIATION_MERGE_ENABLED",
        "WORKER_HEARTBEAT_STALE_SECONDS",
        "PROCESSING_STUCK_AFTER_SECONDS",
        "SENTRY_DSN",
        "SENTRY_ENVIRONMENT",
    ):
        assert name in environment


def test_only_the_migrate_service_holds_the_migration_password() -> None:
    services = _compose()["services"]

    assert "--database=migration" in services["migrate"]["command"]
    for name in ("web", "worker", "backup"):
        assert "POSTGRES_MIGRATION_PASSWORD" not in services[name]["environment"]


def test_backups_use_the_read_only_role_and_a_writable_mount() -> None:
    backup = _compose()["services"]["backup"]

    assert "POSTGRES_BACKUP_USER" in backup["environment"]["POSTGRES_USER"]
    assert any(volume.endswith(":/backups") for volume in backup["volumes"])
