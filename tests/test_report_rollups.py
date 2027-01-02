"""Parent totals, drill-through, and the month-by-month trend."""

from __future__ import annotations

from datetime import date
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse

from apps.reports.spending import monthly_spending
from apps.transactions.models import CanonicalTransaction
from tests.factories import make_account, make_transaction, make_user
from tests.test_category_archive import make_category
from tests.test_pipeline_failure_modes import worker_user as worker_user

pytestmark = pytest.mark.django_db

AUGUST = {"year": 2026, "month": 8}


@pytest.fixture
def owner(worker_user: Any, client: Any) -> Any:
    client.force_login(worker_user)
    return worker_user


@pytest.fixture
def spending(owner: Any) -> dict[str, Any]:
    """Food (direct 100) > Coffee (200, refund 50) > Beans (400); Bills 30; none 7."""

    account = make_account(owner)
    food = make_category(owner, "Food")
    coffee = make_category(owner, "Coffee", parent=food)
    beans = make_category(owner, "Beans", parent=coffee)
    bills = make_category(owner, "Bills")
    for category, amount, kind in (
        (food, 100, "purchase"),
        (coffee, 200, "purchase"),
        (coffee, 50, "refund"),
        (beans, 400, "purchase"),
        (bills, 30, "purchase"),
        (None, 7, "purchase"),
    ):
        make_transaction(
            owner,
            account,
            category=category,
            amount_encrypted=f"{amount}:KRW",
            transaction_type=kind,
        )
    # Outside the month, and a transfer: neither belongs in any line.
    make_transaction(owner, account, category=food, occurred_at=date(2026, 7, 31))
    make_transaction(owner, account, category=food, transaction_type="internal_transfer")
    return {"food": food, "coffee": coffee, "beans": beans, "bills": bills}


def test_children_add_up_to_their_parent(owner: Any, client: Any, spending: Any) -> None:
    response = client.get(reverse("report-categories"), AUGUST)
    tree = response.context["tree"]

    assert [(node.line.label, node.depth, node.line.net_spending_minor) for node in tree] == [
        ("Food", 0, 650),
        ("Coffee", 1, 550),
        ("Beans", 2, 400),
        ("Coffee (not in a subcategory)", 2, 150),
        ("Food (not in a subcategory)", 1, 100),
        ("Bills", 0, 30),
        ("Uncategorized", 0, 7),
    ]
    top = sum(node.line.net_spending_minor for node in tree if node.depth == 0)
    month = monthly_spending(owner, year=2026, month=8).totals("KRW").net_spending_minor
    assert top == response.context["breakdown"].net_spending_minor == month == 687
    assert response.context["reconciles"] is True


def test_every_line_opens_exactly_the_transactions_behind_it(
    owner: Any, client: Any, spending: Any
) -> None:
    response = client.get(reverse("report-categories"), AUGUST)
    body = response.content.decode().replace("&amp;", "&")
    links = [
        part.split('"')[0]
        for part in body.split('href="')[1:]
        if part.startswith("/transactions/?category=")
    ]
    tree = response.context["tree"]
    assert len(links) == len(tree)

    for link, node in zip(links, tree, strict=True):
        query = {key: values[0] for key, values in parse_qs(urlsplit(link).query).items()}
        rows = client.get(reverse("transaction-list"), query).context["transactions"]
        net = sum(
            row.display_amount.amount_minor * (-1 if row.transaction_type == "refund" else 1)
            for row in rows
        )
        assert (len(rows), net) == (node.line.transaction_count, node.line.net_spending_minor)


def test_drill_through_never_reaches_another_user(owner: Any, client: Any, spending: Any) -> None:
    client.force_login(make_user())
    query = {"category": str(spending["food"].pk), "start": "2026-08-01", "end": "2026-08-31"}
    response = client.get(reverse("transaction-list"), query)
    assert list(response.context["transactions"]) == []


@pytest.mark.parametrize(
    "query",
    [
        {"category": "nonsense", "month": "2026-08"},
        {"category": "none"},
        {"category": "none", "start": "2026-08-01", "end": "never"},
    ],
)
def test_a_malformed_drill_through_is_not_found(owner: Any, client: Any, query: Any) -> None:
    assert client.get(reverse("transaction-list"), query).status_code == 404


def test_the_trend_matches_each_months_own_report(owner: Any, client: Any) -> None:
    account = make_account(owner)
    for month, kind, amount in (
        (12, "income", 3_000_000),
        (12, "purchase", 500),
        (1, "purchase", 800),
        (1, "internal_transfer", 9_999),
        (1, "credit_card_payment", 1_300),
        (2, "refund", 50),
    ):
        make_transaction(
            owner,
            account,
            occurred_at=date(2025 if month == 12 else 2026, month, 15),
            transaction_type=kind,
            amount_encrypted=f"{amount}:KRW",
        )
    CanonicalTransaction.objects.filter(amount_encrypted="800:KRW").update(status="confirmed")

    response = client.get(reverse("report-trend"), {"year": 2026, "month": 2, "months": 6})
    rows = response.context["rows"]

    assert [first for first, _ in rows] == [
        date(2025, 9, 1),
        date(2025, 10, 1),
        date(2025, 11, 1),
        date(2025, 12, 1),
        date(2026, 1, 1),
        date(2026, 2, 1),
    ]
    for first, totals in rows:
        assert totals == monthly_spending(owner, year=first.year, month=first.month).totals("KRW")
    assert response.context["income_minor"] == 3_000_000
    assert response.context["spending_minor"] == 1_250
    assert response.context["neutral_minor"] == 11_299


@pytest.mark.parametrize("query", [{"months": "5"}, {"months": "x"}, {"currency": "ZZZ"}])
def test_the_trend_refuses_what_it_cannot_show(owner: Any, client: Any, query: Any) -> None:
    assert client.get(reverse("report-trend"), query).status_code == 400
