"""Archiving a category hides it from new choices without touching history."""

from __future__ import annotations

from typing import Any

import pytest
from django.urls import reverse

from apps.categorization.engine import CategorySource, classify
from apps.categorization.forms import CategoryCorrectionForm
from apps.categorization.models import Category, CategoryRule
from apps.observations.forms import ObservationCorrectionForm
from apps.transactions.forms import ManualTransactionForm
from tests.factories import make_account, make_transaction, make_user
from tests.test_pipeline_failure_modes import worker_user as worker_user


def choices(form: Any, field: str) -> Any:
    return form.fields[field].queryset


pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(worker_user: Any, client: Any) -> Any:
    client.force_login(worker_user)
    return worker_user


def make_category(user: Any, name: str, **values: Any) -> Category:
    return Category.objects.create(
        user=user,
        name_encrypted=name,
        name_blind_index=name,
        category_type="expense",
        **values,
    )


def archive(client: Any, category: Category, action: str = "archive") -> None:
    response = client.post(reverse(f"category-{action}", args=[category.pk]))
    assert response.status_code == 302
    category.refresh_from_db()


def test_archiving_hides_a_category_but_keeps_history_readable(owner: Any, client: Any) -> None:
    category = make_category(owner, "Travel")
    row = make_transaction(owner, make_account(owner), category=category)
    archive(client, category)

    assert not category.is_active
    for form in (
        CategoryCorrectionForm(user=owner),
        ManualTransactionForm(user=owner),
    ):
        assert category not in choices(form, "category")
    review = ObservationCorrectionForm(user=owner)
    assert category not in choices(review, "category_guess")
    assert "Travel" in client.get(reverse("transaction-list")).content.decode()
    row.refresh_from_db()
    assert row.category == category

    archive(client, category, "restore")
    assert category.is_active


def test_an_archived_category_is_no_longer_applied_by_a_rule(owner: Any, client: Any) -> None:
    category = make_category(owner, "Travel")
    CategoryRule.objects.create(
        user=owner,
        category=category,
        merchant_pattern_encrypted="merchant",
        merchant_pattern_blind_index="factory-merchant",
    )
    row = make_transaction(owner, make_account(owner))
    assert classify(row, user=owner).source == CategorySource.USER_RULE

    archive(client, category)
    assert classify(row, user=owner).source == CategorySource.UNCATEGORIZED


def test_the_tree_is_archived_from_the_bottom_and_restored_from_the_top(
    owner: Any, client: Any
) -> None:
    parent = make_category(owner, "Food")
    child = make_category(owner, "Coffee", parent=parent)

    archive(client, parent)
    assert parent.is_active
    assert "Archive its subcategories first." in (
        client.get(reverse("category-list")).content.decode()
    )
    archive(client, child)
    archive(client, parent)
    assert not parent.is_active
    archive(client, child, "restore")
    assert not child.is_active


def test_categories_are_listed_under_their_parent(owner: Any, client: Any) -> None:
    food = make_category(owner, "Food")
    make_category(owner, "Coffee", parent=food)
    make_category(owner, "Bills")

    rows = client.get(reverse("category-list")).context["rows"]
    assert [(row["name"], row["depth"]) for row in rows] == [
        ("Bills", 0),
        ("Food", 0),
        ("Coffee", 1),
    ]


def test_another_users_category_cannot_be_archived(owner: Any, client: Any) -> None:
    category = make_category(make_user(), "Travel")
    response = client.post(reverse("category-archive", args=[category.pk]))
    assert response.status_code == 404
    category.refresh_from_db()
    assert category.is_active


def test_a_cycle_is_reported_on_the_parent_field(owner: Any, client: Any) -> None:
    food = make_category(owner, "Food")
    coffee = make_category(owner, "Coffee", parent=food)
    response = client.post(
        reverse("category-edit", args=[food.pk]),
        {"name": "Food", "category_type": "expense", "parent": coffee.pk},
    )
    assert list(response.context["form"].errors) == ["parent"]
