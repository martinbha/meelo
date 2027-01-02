"""Where a month's spending went, by category and by merchant.

Every amount in this system is encrypted per user, so the database cannot add
them up. `SUM()` over a column of ciphertext is not a number. The arithmetic
therefore happens in the application process, over rows decrypted one at a time
and discarded — which is also why nothing here is ever written to a cache. A
cached category total is a plaintext copy of the user's finances sitting outside
the encrypted store, and an external cache is the one place it must never be
(specification 22.5, 25.3-25.4).

Only spending and refunds land on a line. Income and pure movement belong to the
income-versus-spending view (#87), and mixing them in would break the
reconciliation this module promises.

Grouping by merchant has the same shape of problem: the name is encrypted, so
rows are grouped by their **blind index**, which is queryable, and exactly one
representative name per group is decrypted for the label.

The invariant worth holding on to: **the lines add up to the total.** A
breakdown whose parts do not reconcile with the month it came from is worse than
no breakdown, because it looks like an answer.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from apps.categorization.models import Category, MerchantAlias
from apps.categorization.tree import with_descendants
from apps.transactions.classification import bucket_of
from apps.transactions.models import CanonicalTransaction

from .grouping import group_rows, sorted_lines
from .predicates import REFUNDS, SPENDING
from .spending import SpendingTotals, reportable_transactions

#: Shown for transactions nobody has categorised. Named rather than omitted:
#: money that fell out of every category is the first thing a user should see.
UNCATEGORIZED_LABEL = "Uncategorized"
#: Shown for rows whose merchant never parsed.
UNKNOWN_MERCHANT_LABEL = "Unknown merchant"


@dataclass(frozen=True, slots=True)
class BreakdownLine:
    """One category or merchant's share of the period."""

    key: str
    label: str
    gross_spending_minor: int = 0
    refunds_minor: int = 0
    transaction_count: int = 0

    @property
    def net_spending_minor(self) -> int:
        return self.gross_spending_minor - self.refunds_minor

    @property
    def has_refunds(self) -> bool:
        return self.refunds_minor > 0


@dataclass(frozen=True, slots=True)
class Breakdown:
    """Lines that add up to the period's net spending.

    Deliberately does not carry a :class:`~apps.reports.spending.SpendingTotals`.
    Only two of its five buckets apply here, and handing back one with
    ``income_minor`` sitting at zero would invite a caller to conclude there was
    no income — when in fact income was never in scope.
    """

    currency: str
    start: date
    end: date
    lines: tuple[BreakdownLine, ...]

    @property
    def gross_spending_minor(self) -> int:
        return sum(line.gross_spending_minor for line in self.lines)

    @property
    def refunds_minor(self) -> int:
        return sum(line.refunds_minor for line in self.lines)

    @property
    def net_spending_minor(self) -> int:
        return self.gross_spending_minor - self.refunds_minor

    @property
    def transaction_count(self) -> int:
        return sum(line.transaction_count for line in self.lines)

    @property
    def unassigned(self) -> BreakdownLine | None:
        """The line for rows with no category — or, by merchant, no merchant."""

        return next((line for line in self.lines if line.key == ""), None)


def _spending_rows(queryset: Any) -> list[CanonicalTransaction]:
    """Narrow to the rows that can land on a line, in the database.

    Filtered in SQL rather than in Python: the alternative fetches a whole
    month's transfers and card payments only to discard them, and fetching is
    the part a report pays for.
    """

    return list(queryset.filter(SPENDING | REFUNDS))


_FIELDS = ("gross_spending_minor", "refunds_minor", "transaction_count")


def _column_for(transaction: CanonicalTransaction) -> str:
    return (
        "refunds_minor"
        if bucket_of(transaction.transaction_type) == "refund"
        else "gross_spending_minor"
    )


def _lines(grouped: dict[str, dict[str, Any]]) -> tuple[BreakdownLine, ...]:
    return sorted_lines(
        BreakdownLine(key=key, **{name: values[name] for name in ("label", *_FIELDS)})
        for key, values in grouped.items()
    )


def _build(
    transactions: Sequence[CanonicalTransaction],
    *,
    data_key: bytes | None,
    key_of: Any,
    label_of: Any,
    currency: str,
    start: date,
    end: date,
) -> Breakdown:
    grouped = group_rows(
        transactions,
        data_key=data_key,
        currency=currency,
        key_of=key_of,
        label_of=label_of,
        column_for=_column_for,
        fields=_FIELDS,
    )
    return Breakdown(currency=currency, start=start, end=end, lines=_lines(grouped))


def reconciles(breakdown: Breakdown, totals: SpendingTotals) -> bool:
    """Whether a breakdown's lines add up to the month it claims to describe.

    Compared against a total computed independently by
    :func:`apps.reports.spending.monthly_spending`, because a breakdown checked
    only against its own sums checks nothing. Returned rather than raised: a
    disagreement has to be visible on the page, not an error in front of
    someone who only wanted to look at their month.
    """

    return breakdown.net_spending_minor == totals.net_spending_minor


def category_breakdown(
    user: Any,
    *,
    start: date,
    end: date,
    currency: str = "KRW",
    data_key: bytes | None = None,
    category_id: Any = None,
) -> Breakdown:
    """Spending grouped by category over a date range."""

    queryset = reportable_transactions(user, start=start, end=end).select_related("category")
    # Filtered in the database: the currency column is queryable, so rows in
    # another currency are never fetched, let alone decrypted.
    queryset = queryset.filter(currency=currency.upper())
    if category_id is not None:
        queryset = queryset.filter(category_id__in=with_descendants(user, category_id))
    rows = _spending_rows(queryset)
    return _build(
        rows,
        data_key=data_key,
        key_of=lambda item: str(item.category_id) if item.category_id else "",
        label_of=lambda item, key: (
            item.category.read_field("name_encrypted", key=key)
            if item.category is not None
            else UNCATEGORIZED_LABEL
        ),
        currency=currency.upper(),
        start=start,
        end=end,
    )


@dataclass(frozen=True, slots=True)
class CategoryNode:
    """One row of the category tree: a total, or a category's own part of it."""

    line: BreakdownLine
    depth: int
    #: True for the row holding what was filed under a parent itself, which is
    #: listed among its children so that they add up to it.
    is_direct: bool = False


def category_tree(
    user: Any, breakdown: Breakdown, *, data_key: bytes | None = None
) -> tuple[CategoryNode, ...]:
    """Roll a category breakdown up its hierarchy, parents before children.

    Built from the breakdown's lines rather than from the transactions again, so
    the top level adds up to the same total by construction. A parent appears
    when anything beneath it does, even if nothing was filed under it directly.
    """

    own = {line.key: line for line in breakdown.lines if line.key}
    categories = {str(item.pk): item for item in Category.objects.filter(user_id=user.pk)}
    children: dict[str, list[str]] = {}
    for key, category in categories.items():
        children.setdefault(str(category.parent_id or ""), []).append(key)

    def build(key: str, depth: int) -> list[CategoryNode]:
        direct = own.get(key)
        branches = (build(child, depth + 1) for child in children.get(key, ()))
        below = sorted(filter(None, branches), key=_branch_order)
        if direct is None and not below:
            return []
        label = (
            direct.label
            if direct is not None
            else categories[key].read_field("name_encrypted", key=data_key)
        )
        if not below:
            assert direct is not None
            return [CategoryNode(direct, depth)]
        parts = [rows[0].line for rows in below] + ([direct] if direct else [])
        total = BreakdownLine(
            key=key,
            label=label,
            **{name: sum(getattr(part, name) for part in parts) for name in _FIELDS},
        )
        nodes = [CategoryNode(total, depth)]
        for rows in below:
            nodes.extend(rows)
        if direct is not None:
            own_line = replace(direct, label=f"{label} (not in a subcategory)")
            nodes.append(CategoryNode(own_line, depth + 1, is_direct=True))
        return nodes

    branches = [build(key, 0) for key in children.get("", ())]
    nodes = [node for rows in sorted(filter(None, branches), key=_branch_order) for node in rows]
    if breakdown.unassigned is not None:
        nodes.append(CategoryNode(breakdown.unassigned, 0))
    return tuple(nodes)


def _branch_order(rows: list[CategoryNode]) -> tuple[int, str]:
    return -rows[0].line.net_spending_minor, rows[0].line.label


def merchant_breakdown(
    user: Any,
    *,
    start: date,
    end: date,
    currency: str = "KRW",
    data_key: bytes | None = None,
    category_id: Any = None,
) -> Breakdown:
    """Spending grouped by merchant over a date range.

    Grouped on the blind index, which is queryable and reveals nothing; the
    label comes from decrypting one representative row per group rather than
    every row in it.
    """

    queryset = reportable_transactions(user, start=start, end=end).filter(currency=currency.upper())
    if category_id is not None:
        queryset = queryset.filter(category_id__in=with_descendants(user, category_id))
    rows = _spending_rows(queryset)
    # Names the user has said are one merchant share a line.
    aliases = {
        alias.alias_blind_index: alias
        for alias in MerchantAlias.objects.filter(user_id=user.pk, payment_instrument=None)
    }

    def key_of(item: CanonicalTransaction) -> str:
        alias = aliases.get(item.merchant_blind_index)
        return alias.normalized_merchant_blind_index if alias else item.merchant_blind_index

    def label_of(item: CanonicalTransaction, key: bytes | None) -> str:
        alias = aliases.get(item.merchant_blind_index)
        return (
            alias.read_field("normalized_merchant_encrypted", key=key)
            if alias
            else item.read_field("merchant_encrypted", key=key) or UNKNOWN_MERCHANT_LABEL
        )

    return _build(
        rows,
        data_key=data_key,
        key_of=key_of,
        label_of=label_of,
        currency=currency.upper(),
        start=start,
        end=end,
    )
