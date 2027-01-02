"""Rules decide the category of every new transaction, typed in or accepted."""

from __future__ import annotations

from typing import Any

import pytest
from django.urls import reverse

from apps.categorization.models import Category, CategoryRule
from apps.categorization.services import rule_pattern_index, set_rule_active
from apps.core.crypto import is_encrypted_value
from apps.core.key_management import get_user_data_key, get_user_search_key, load_master_key
from apps.observations.models import ImportedObservation
from apps.transactions.models import CanonicalTransaction
from tests.factories import make_account, make_document, make_user
from tests.plaintext import stored_text
from tests.test_pipeline_failure_modes import worker_user as worker_user

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(worker_user: Any, client: Any, settings: Any) -> Any:
    settings.FIELD_ENCRYPTION_REQUIRED = True
    client.force_login(worker_user)
    return worker_user


def keys(user: Any) -> tuple[bytes, Any]:
    master = load_master_key()
    return (
        get_user_data_key(user=user, actor=user, master_key=master),
        get_user_search_key(user=user, actor=user, master_key=master),
    )


def make_category(user: Any, name: str) -> Category:
    return Category.objects.create(
        user=user, name_encrypted=name, name_blind_index=name, category_type="expense"
    )


def make_rule(user: Any, category: Category, pattern: str, rule_type: str) -> CategoryRule:
    data_key, search_key = keys(user)
    rule = CategoryRule(
        user=user,
        category=category,
        rule_type=rule_type,
        merchant_pattern_blind_index=rule_pattern_index(
            rule_type, pattern, user_id=user.pk, key=search_key
        ),
    )
    rule.encrypt_fields({"merchant_pattern_encrypted": pattern}, key=data_key)
    rule.save()
    return rule


def enter(client: Any, account: Any, **values: Any) -> CanonicalTransaction:
    response = client.post(
        reverse("transaction-new"),
        {
            "occurred_at": "2026-08-15",
            "amount": "4200",
            "currency": "KRW",
            "transaction_type": "purchase",
            "financial_account": str(account.pk),
            "merchant": "Cafe Seoul",
            **values,
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    return CanonicalTransaction.objects.latest("created_at")


def accept(client: Any, user: Any, account: Any, *, index: int = 0, **text: str) -> Any:
    data_key, _ = keys(user)
    document = make_document(user, file_sha256=f"{index}" * 64)
    row = ImportedObservation(
        user=user,
        source_document=document,
        row_index=0,
        import_key=f"row-{index}",
        occurred_at="2026-08-15",
        currency="KRW",
        direction="debit",
        transaction_type_guess="bank_transfer",
        overall_confidence=0.99,
        financial_account_guess=account,
    )
    row.encrypt_fields(
        {"amount_encrypted": "4200:KRW", **{f"{k}_raw_encrypted": v for k, v in text.items()}},
        key=data_key,
    )
    row.save()
    client.post(reverse("observation-action", args=[row.pk, "accept"]), {"confirmed": "1"})
    row.refresh_from_db()
    return row.canonical_transaction


def test_a_manual_entry_follows_rules_unless_a_category_is_chosen(owner: Any, client: Any) -> None:
    account = make_account(owner)
    coffee, gifts = make_category(owner, "Coffee"), make_category(owner, "Gifts")
    rule = make_rule(owner, coffee, "cafe seoul", "merchant_exact")

    filed = enter(client, account)
    assert (filed.category, filed.category_source) == (coffee, "user_rule")
    chosen = enter(client, account, category=str(gifts.pk))
    assert (chosen.category, chosen.category_source) == (gifts, "manual_override")

    set_rule_active(user=owner, rule_id=rule.pk, is_active=False)
    CanonicalTransaction.objects.all().delete()
    assert enter(client, account).category_source == "uncategorized"
    set_rule_active(user=owner, rule_id=rule.pk, is_active=True)
    assert enter(client, account).category == coffee


@pytest.mark.parametrize(
    ("rule_type", "pattern", "matches"),
    [
        ("counterparty_exact", "김철수", True),
        ("counterparty_exact", "철수", False),
        ("counterparty_contains", "철수", True),
        ("counterparty_contains", "영희", False),
    ],
)
def test_an_accepted_row_keeps_its_counterparty_and_follows_its_rules(
    owner: Any, client: Any, rule_type: str, pattern: str, matches: bool
) -> None:
    family = make_category(owner, "Family")
    make_rule(owner, family, pattern, rule_type)

    row = accept(client, owner, make_account(owner), counterparty="김철수")

    assert row.read_field("counterparty_encrypted", key=keys(owner)[0]) == "김철수"
    assert is_encrypted_value(row.counterparty_encrypted)
    assert row.counterparty_blind_index
    assert "김철수" not in stored_text(row)
    assert row.category == (family if matches else None)
    assert row.category_source == ("counterparty_rule" if matches else "uncategorized")


def test_a_merchant_fragment_rule_yields_to_an_exact_one(owner: Any, client: Any) -> None:
    account = make_account(owner)
    coffee, dining = make_category(owner, "Coffee"), make_category(owner, "Dining")
    make_rule(owner, dining, "cafe", "merchant_contains")
    assert enter(client, account, merchant="Cafe Busan").category == dining
    make_rule(owner, coffee, "cafe seoul", "merchant_exact")
    assert enter(client, account).category == coffee


def test_a_new_rule_leaves_confirmed_history_alone(owner: Any, client: Any) -> None:
    account = make_account(owner)
    earlier = enter(client, account)
    CanonicalTransaction.objects.filter(pk=earlier.pk).update(status="confirmed")
    make_rule(owner, make_category(owner, "Coffee"), "cafe seoul", "merchant_exact")
    enter(client, account)
    earlier.refresh_from_db()
    assert earlier.category is None


def test_another_users_rule_never_applies(owner: Any, client: Any) -> None:
    other = make_user()
    CategoryRule.objects.create(
        user=other,
        category=make_category(other, "Coffee"),
        rule_type="merchant_contains",
        merchant_pattern_encrypted="cafe",
        merchant_pattern_blind_index="x",
    )
    assert enter(client, make_account(owner)).category is None
