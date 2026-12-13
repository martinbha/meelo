"""Monthly comparison, category limits and estimates outside the spending totals."""

from collections import defaultdict
from datetime import date
from typing import Any

from apps.categorization.models import Category
from apps.core.value_objects import Money
from apps.observations.models import ImportedObservation

from .activity import instrument_activity
from .breakdown import category_breakdown
from .grouping import amount_in
from .spending import month_bounds, monthly_spending, reportable_transactions


def shift_month(first: date, offset: int) -> date:
    year, month = divmod(first.year * 12 + first.month - 1 + offset, 12)
    return date(year, month + 1, 1)


def monthly_context(
    user: Any, start: date, end: date, currency: str, key: bytes, net: int
) -> dict[str, Any]:
    if (start, end) != month_bounds(start.year, start.month) or not 2 <= start.year <= 9990:
        return {}
    previous = shift_month(start, -1)
    prior = monthly_spending(user, year=previous.year, month=previous.month, data_key=key).totals(
        currency
    )
    categories = category_breakdown(user, start=start, end=end, currency=currency, data_key=key)
    cards = instrument_activity(user, start=start, end=end, currency=currency, data_key=key)
    totals = {line.key: line.net_spending_minor for line in categories.lines}
    budgets = []
    for category in Category.objects.filter(user=user).exclude(monthly_budget_encrypted=""):
        limit = category.read_money_field("monthly_budget_encrypted", key=key)
        if limit.resolved_currency.code == currency:
            spent = Money(totals.get(str(category.pk), 0), currency)
            budgets.append(
                (category.read_field("name_encrypted", key=key), spent, limit, limit - spent)
            )

    # Only one matching charge in each of three consecutive months is a candidate.
    charges: dict[tuple[Any, ...], list[date]] = defaultdict(list)
    merchants = {}
    purchases = (
        reportable_transactions(user, start=shift_month(start, -2), end=end)
        .filter(currency=currency, transaction_type="purchase")
        .exclude(merchant_blind_index="")
    )
    for item in purchases:
        amount = amount_in(item, data_key=key, currency=currency)
        group = (
            item.merchant_blind_index,
            item.financial_account_id,
            item.payment_instrument_id,
            amount.amount_minor,
        )
        charges[group].append(item.occurred_at)
        merchants[group] = item
    recurring = []
    for group, dates in charges.items():
        if (
            len(dates) == 3
            and len({day.month for day in dates}) == 3
            and max(day.day for day in dates) - min(day.day for day in dates) <= 4
        ):
            recurring.append(
                (
                    merchants[group].read_field("merchant_encrypted", key=key),
                    Money(group[-1], currency),
                )
            )

    schedules = []
    seen = set()
    plans = ImportedObservation.objects.filter(
        user=user,
        installment_months__gt=1,
        canonical_transaction__in=reportable_transactions(user, end=end).filter(
            currency=currency, transaction_type="purchase"
        ),
    ).select_related("canonical_transaction")
    for row in plans:
        purchase = row.canonical_transaction
        if purchase is None or purchase.pk in seen or not row.installment_months:
            continue
        seen.add(purchase.pk)
        elapsed = (
            (start.year - purchase.occurred_at.year) * 12 + start.month - purchase.occurred_at.month
        )
        if elapsed >= row.installment_months - 1:
            continue
        total = amount_in(purchase, data_key=key, currency=currency)
        base, extra = divmod(total.amount_minor, row.installment_months)
        payments = [
            (shift_month(start, i - elapsed), Money(base + int(i < extra), currency))
            for i in range(elapsed + 1, min(elapsed + 13, row.installment_months))
        ]
        schedules.append((purchase.read_field("merchant_encrypted", key=key), payments))
    return {
        "previous_month": previous,
        "previous_net": Money(prior.net_spending_minor, currency),
        "change": Money(net - prior.net_spending_minor, currency),
        "category_totals": [
            (line, Money(line.net_spending_minor, currency)) for line in categories.lines
        ],
        "card_totals": [(line, Money(line.net_spending_minor, currency)) for line in cards.lines],
        "budgets": budgets,
        "recurring": recurring,
        "schedules": schedules,
    }
