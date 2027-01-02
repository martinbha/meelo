from django.contrib import admin

from apps.core.admin import EncryptedRecordAdminMixin

from .models import ChartOfAccounts, LedgerAccount, LedgerEntry


@admin.register(ChartOfAccounts)
class ChartOfAccountsAdmin(EncryptedRecordAdminMixin, admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("name_blind_index", "user", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name_blind_index",)


@admin.register(LedgerAccount)
class LedgerAccountAdmin(EncryptedRecordAdminMixin, admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("code", "name_blind_index", "account_type", "normal_balance", "is_active")
    list_filter = ("account_type", "normal_balance", "is_active", "is_system")
    search_fields = ("code", "name_blind_index")


@admin.register(LedgerEntry)
class LedgerEntryAdmin(admin.ModelAdmin):  # type: ignore[type-arg]
    list_display = ("transaction", "account", "entry_type", "currency", "created_at")
    list_filter = ("entry_type", "currency")
    readonly_fields = ("amount_encrypted",)

    def has_add_permission(self, request):  # type: ignore[no-untyped-def]
        # One entry on its own is an unbalanced posting.
        return False
