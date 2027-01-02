import sys

from django.apps import AppConfig
from django.conf import settings


def _creating_master_key() -> bool:
    """Whether this process exists only to write the first master key.

    Production refuses to start without a key. The one command that makes one has
    to be the exception, or a fresh installation can never have one.
    """

    return sys.argv[1:3] == ["master_key", "generate"]


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.core"
    label = "core"

    def ready(self) -> None:
        from .sentry import configure_sentry

        configure_sentry()
        if settings.FIELD_ENCRYPTION_MASTER_KEY_REQUIRED and not _creating_master_key():
            from .key_management import load_master_key

            load_master_key()
