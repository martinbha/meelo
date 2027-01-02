"""Monthly comparison, category limits and estimates outside the spending totals."""

from collections import defaultdict
from datetime import date
from typing import Any

from apps.categorization.models import Category
from apps.categorization.tree import children_by_parent, descendants
from apps.core.value_objects import Money
from apps.reconciliation.installments import live_plans, plan_state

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
    children = children_by_parent(user)
    budgets = []
    for category in Category.objects.filter(user=user).exclude(monthly_budget_encrypted=""):
        limit = category.read_money_field("monthly_budget_encrypted", key=key)
        if limit.resolved_currency.code == currency:
            # A limit on a parent covers its subcategories, as its report line does.
            spent = Money(
                sum(totals.get(str(pk), 0) for pk in descendants(children, category.pk)), currency
            )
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
    for plan in live_plans(user).filter(
        purchase__currency=currency, purchase__occurred_at__lte=end
    ):
        upcoming = plan_state(plan, data_key=key).upcoming(start)[:12]
        if upcoming:
            schedules.append(
                (plan, plan.purchase.read_field("merchant_encrypted", key=key), upcoming)
            )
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
