from __future__ import annotations

from typing import Any

import pytest
from django.contrib import admin
from django.core.management import call_command
from django.test import RequestFactory
from django.urls import reverse

from apps.categorization.models import Category, CategoryRule, MerchantAlias
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.ledger.models import LedgerAccount, LedgerEntry
from apps.processing.models import ProcessingJob
from apps.transactions.models import CanonicalTransaction
from tests.factories import make_account
from tests.test_pipeline_failure_modes import worker_user as worker_user


@pytest.fixture
def user(db: Any) -> Any:
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create_user("admin-fixture@example.com", password="password")


@pytest.mark.django_db
def test_domain_fixture_command_is_idempotent(user: Any) -> None:
    call_command("load_domain_fixtures", email=user.email)
    call_command("load_domain_fixtures", email=user.email)

    assert Category.objects.filter(user=user).count() == 3
    assert FinancialAccount.objects.filter(user=user).count() == 1


@pytest.mark.django_db
def test_domain_models_are_registered_with_safe_admin_lists() -> None:
    for model in (Category, FinancialAccount, ProcessingJob, CanonicalTransaction):
        assert model in admin.site._registry

    assert "amount_encrypted" not in admin.site._registry[CanonicalTransaction].list_display
    assert "name_encrypted" not in admin.site._registry[FinancialAccount].list_display


@pytest.mark.django_db
def test_non_superuser_admin_queries_are_owner_scoped(user: Any) -> None:
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    other = type(user).objects.create_user("other-admin@example.com", password="password")
    own = FinancialAccount.objects.create(
        user=user,
        name_encrypted="own",
        name_blind_index="own-admin-account",
        institution_encrypted="bank",
        institution_blind_index="own-admin-bank",
        account_type=FinancialAccount.AccountType.CHECKING,
    )
    FinancialAccount.objects.create(
        user=other,
        name_encrypted="other",
        name_blind_index="other-admin-account",
        institution_encrypted="bank",
        institution_blind_index="other-admin-bank",
        account_type=FinancialAccount.AccountType.CHECKING,
    )
    request = RequestFactory().get("/admin/financial_accounts/financialaccount/")
    request.user = user

    model_admin = admin.site._registry[FinancialAccount]
    assert list(model_admin.get_queryset(request)) == [own]


@pytest.mark.parametrize(
    "model",
    [
        Category,
        CategoryRule,
        MerchantAlias,
        FinancialAccount,
        PaymentInstrument,
        CanonicalTransaction,
        LedgerAccount,
        LedgerEntry,
    ],
)
def test_encrypted_records_cannot_be_added_in_the_admin(admin_client: Any, model: Any) -> None:
    options = model._meta
    url = reverse(f"admin:{options.app_label}_{options.model_name}_add")
    assert admin_client.get(url).status_code == 403


def test_admin_settings_edits_cannot_touch_ciphertext_or_indexes(
    admin_client: Any, user: Any
) -> None:
    account = make_account(user)
    url = reverse("admin:financial_accounts_financialaccount_change", args=[account.pk])
    fields = admin_client.get(url).context["adminform"].form.fields
    assert not [name for name in fields if name.endswith(("_encrypted", "_blind_index"))]
    assert "user" not in fields

    response = admin_client.post(
        url,
        {
            "account_type": "savings",
            "currency": "KRW",
            "name_blind_index": "forged",
            "name_encrypted": "forged",
        },
    )
    assert response.status_code == 302
    account.refresh_from_db()
    assert account.account_type == "savings"
    assert account.name_blind_index == "factory-checking"
    assert account.name_encrypted == "checking"


@pytest.mark.django_db
def test_fixtures_are_encrypted_when_encryption_is_required(
    worker_user: Any, settings: Any
) -> None:
    settings.FIELD_ENCRYPTION_REQUIRED = True
    call_command("load_domain_fixtures", email=worker_user.email)
    call_command("load_domain_fixtures", email=worker_user.email)

    rows = [*Category.objects.all(), *FinancialAccount.objects.all()]
    assert len(rows) == 4
    assert all(row.is_fully_encrypted for row in rows)
