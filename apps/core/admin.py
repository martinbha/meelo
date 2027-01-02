from django.contrib import admin
from django.db import models
from django.http import HttpRequest

from .models import AuditEvent


class OwnerScopedAdminMixin:
    """Keep non-superuser admin reads and relationship choices within one owner."""

    def get_queryset(self, request: HttpRequest) -> models.QuerySet:  # type: ignore[type-arg]
        queryset = super().get_queryset(request)  # type: ignore[misc]
        if request.user.is_superuser:
            return queryset
        return queryset.filter(user=request.user)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):  # type: ignore[no-untyped-def]
        related_model = db_field.remote_field.model
        if (
            not request.user.is_superuser
            and related_model is not None
            and any(field.name == "user" for field in related_model._meta.fields)
        ):
            kwargs["queryset"] = related_model.objects.filter(user=request.user)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)  # type: ignore[misc]

    def save_model(self, request, obj, form, change):  # type: ignore[no-untyped-def]
        if not request.user.is_superuser and hasattr(obj, "user_id"):
            obj.user = request.user
        super().save_model(request, obj, form, change)  # type: ignore[misc]


class EncryptedRecordAdminMixin(OwnerScopedAdminMixin):
    """Inspect records whose readable values are encrypted; never create them here.

    A usable account, card, category, rule or transaction needs its owner's key
    to encrypt its name and its search key to index it. The admin has neither,
    so a row added here would hold ciphertext somebody typed by hand. The setup
    pages (/accounts/new/, /instruments/new/, /categories/new/) and the
    transaction form do it properly. Non-sensitive settings stay editable.
    """

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def get_readonly_fields(
        self, request: HttpRequest, obj: models.Model | None = None
    ) -> tuple[str, ...]:
        # Encrypted columns and the indexes derived from them change together,
        # through the services that hold the keys.
        derived = (
            field.name
            for field in self.model._meta.fields  # type: ignore[attr-defined]
            if field.name.endswith(("_encrypted", "_blind_index"))
        )
        return tuple(
            dict.fromkeys(
                (
                    *super().get_readonly_fields(request, obj),  # type: ignore[misc]
                    *derived,
                    *(("user",) if obj is not None else ()),
                )
            )
        )


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("created_at", "event_type", "object_type", "request_id")
    list_filter = ("event_type", "created_at")
    search_fields = ("object_type", "request_id", "digest")
    readonly_fields = (
        "user",
        "event_type",
        "object_type",
        "object_id",
        "request_id",
        "ip_hash",
        "user_agent_hash",
        "metadata",
        "previous_digest",
        "digest",
        "created_at",
    )
