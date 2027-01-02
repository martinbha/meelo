"""Deciding a transaction's category, and saying what decided it.

Categorization is a stack of increasingly general guesses, and the order they
are tried in is the whole design (specification 18). A rule the user wrote
themselves beats a name the system learned; anything the user has already
corrected beats every guess; and when nothing applies, the transaction is
*uncategorized* rather than quietly filed somewhere plausible. A wrong category
that looks confident is worse than an empty one, because only the empty one
gets fixed.

Two properties follow from that and are worth stating plainly:

- **Every decision names its source.** A category with no explanation cannot be
  argued with, and the user is the one who has to argue with it.
- **A manual correction is never overwritten.** Re-running classification over a
  row the user has already answered would undo their work on a schedule.

Matching happens on blind indexes, so a rule is found without decrypting every
merchant in the database. An index supports equality and nothing else, so the
substring rules are different: when the caller holds the owner's key, those few
patterns are opened and compared in memory. Without a key they are skipped.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast

from django.db.models import Case, IntegerField, Q, Value, When

from apps.core.errors import InvalidRequestError
from apps.core.searchable import normalize_name
from apps.transactions.models import CanonicalTransaction

from .models import Category, CategoryRule, MerchantAlias
from .normalization import normalize_merchant


class CategorySource(StrEnum):
    """Where a category came from, named in the order the sources are tried."""

    #: The user said so on this transaction. Nothing overrides it.
    MANUAL_OVERRIDE = "manual_override"
    #: A refund carries the category of the purchase it reverses. Filing it
    #: anywhere else would leave the purchase's category overstated. Not a tier
    #: in :data:`PRECEDENCE`: nothing guesses it, the refund match decides it.
    REFUND_PURCHASE = "refund_purchase"
    #: An exact merchant rule the user wrote.
    USER_RULE = "user_rule"
    #: A rule covering everything on one card.
    CARD_RULE = "card_rule"
    #: A learned name for a merchant, carrying a default category.
    MERCHANT_ALIAS = "merchant_alias"
    #: A rule keyed on who was paid rather than what was bought.
    COUNTERPARTY_RULE = "counterparty_rule"
    #: The category the user chose last time this merchant appeared.
    PRIOR_CONFIRMATION = "prior_confirmation"
    #: Whatever the parser guessed when the row was imported.
    PARSER = "parser"
    #: Nothing applied, and saying so is the honest answer.
    UNCATEGORIZED = "uncategorized"


#: The order sources are consulted in. First hit wins, and the order never
#: varies with the data — two runs over the same transaction agree.
PRECEDENCE: tuple[CategorySource, ...] = (
    CategorySource.MANUAL_OVERRIDE,
    CategorySource.USER_RULE,
    CategorySource.CARD_RULE,
    CategorySource.MERCHANT_ALIAS,
    CategorySource.COUNTERPARTY_RULE,
    CategorySource.PRIOR_CONFIRMATION,
    CategorySource.PARSER,
    CategorySource.UNCATEGORIZED,
)

#: Sources that represent a decision the user made rather than one the system
#: guessed. Re-classification leaves these alone.
USER_DECIDED: frozenset[str] = frozenset({CategorySource.MANUAL_OVERRIDE})

#: Everything re-classification leaves alone.
SETTLED: frozenset[str] = USER_DECIDED | {CategorySource.REFUND_PURCHASE}


@dataclass(frozen=True, slots=True)
class CategoryDecision:
    """A category and the reason it was chosen.

    ``source_id`` identifies whatever produced the answer, which is not always a
    rule: a prior confirmation points at the transaction the user categorised,
    and a manual override points at this one.
    """

    category: Category | None
    source: CategorySource
    source_id: Any = None

    @property
    def is_categorized(self) -> bool:
        return self.category is not None

    @property
    def is_user_decided(self) -> bool:
        return self.source in USER_DECIDED


def _scoped_to(transaction: CanonicalTransaction) -> Q:
    """Rules that either apply everywhere or apply to this transaction's card."""

    return (
        Q(payment_instrument__isnull=True)
        | Q(payment_instrument_id=transaction.payment_instrument_id)
    ) & (
        Q(financial_account__isnull=True) | Q(financial_account_id=transaction.financial_account_id)
    )


def _by_specificity(transaction: CanonicalTransaction, queryset: Any) -> Any:
    """Order rules so the narrowest scope wins a tie on priority.

    A rule written for one card is a more deliberate statement than one written
    for everything, so it goes first when both match. Between two rules that say
    equally much, the newer one is the user's current answer.
    """

    return queryset.annotate(
        scope_rank=Case(
            When(payment_instrument_id=transaction.payment_instrument_id, then=Value(0)),
            When(financial_account_id=transaction.financial_account_id, then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    ).order_by("-priority", "scope_rank", "-created_at")


def _contains_rule(
    transaction: CanonicalTransaction,
    user: Any,
    *,
    rule_type: str,
    field: str,
    normalize: Callable[[str], str],
    data_key: bytes | None,
) -> CategoryRule | None:
    """The first rule whose pattern appears inside this transaction's name."""

    if data_key is None or not getattr(transaction, field):
        return None
    rules = _by_specificity(
        transaction,
        CategoryRule.objects.filter(
            user_id=user.pk, is_active=True, category__is_active=True, rule_type=rule_type
        ).filter(_scoped_to(transaction)),
    )
    name: str | None = None
    for rule in rules:
        if name is None:
            name = _normalized(transaction.read_field(field, key=data_key), normalize)
        pattern = _normalized(
            rule.read_field("merchant_pattern_encrypted", key=data_key), normalize
        )
        if pattern and pattern in name:
            return cast(CategoryRule, rule)
    return None


def _normalized(value: str, normalize: Callable[[str], str]) -> str:
    try:
        return normalize(value)
    except InvalidRequestError:
        # Nothing comparable survives, so nothing can match it.
        return ""


def _merchant_rule(
    transaction: CanonicalTransaction, user: Any, data_key: bytes | None
) -> CategoryDecision | None:
    """A rule on the merchant: an exact name first, then a fragment of one."""

    exact = _user_rule(transaction, user)
    if exact is not None:
        return exact
    rule = _contains_rule(
        transaction,
        user,
        rule_type=CategoryRule.RuleType.MERCHANT_CONTAINS,
        field="merchant_encrypted",
        normalize=normalize_merchant,
        data_key=data_key,
    )
    return CategoryDecision(rule.category, CategorySource.USER_RULE, rule.pk) if rule else None


def _any_counterparty_rule(
    transaction: CanonicalTransaction, user: Any, data_key: bytes | None
) -> CategoryDecision | None:
    exact = _counterparty_rule(transaction, user)
    if exact is not None:
        return exact
    rule = _contains_rule(
        transaction,
        user,
        rule_type=CategoryRule.RuleType.COUNTERPARTY_CONTAINS,
        field="counterparty_encrypted",
        normalize=normalize_name,
        data_key=data_key,
    )
    if rule is None:
        return None
    return CategoryDecision(rule.category, CategorySource.COUNTERPARTY_RULE, rule.pk)


def _user_rule(transaction: CanonicalTransaction, user: Any) -> CategoryDecision | None:
    if not transaction.merchant_blind_index:
        return None
    rule = _by_specificity(
        transaction,
        CategoryRule.objects.filter(
            user_id=user.pk,
            is_active=True,
            # An archived category is history. Rules keep pointing at it so that
            # restoring it brings them back, but they stop filing anything new.
            category__is_active=True,
            rule_type=CategoryRule.RuleType.MERCHANT_EXACT,
            merchant_pattern_blind_index=transaction.merchant_blind_index,
        ).filter(_scoped_to(transaction)),
    ).first()
    if rule is None:
        return None
    return CategoryDecision(rule.category, CategorySource.USER_RULE, rule.pk)


def _card_rule(transaction: CanonicalTransaction, user: Any) -> CategoryDecision | None:
    if transaction.payment_instrument_id is None:
        return None
    rule = (
        CategoryRule.objects.filter(
            user_id=user.pk,
            is_active=True,
            category__is_active=True,
            rule_type=CategoryRule.RuleType.PAYMENT_INSTRUMENT,
            payment_instrument_id=transaction.payment_instrument_id,
        )
        .order_by("-priority", "-created_at")
        .first()
    )
    if rule is None:
        return None
    return CategoryDecision(rule.category, CategorySource.CARD_RULE, rule.pk)


def _merchant_alias(transaction: CanonicalTransaction, user: Any) -> CategoryDecision | None:
    if not transaction.merchant_blind_index:
        return None
    alias = (
        MerchantAlias.objects.filter(
            user_id=user.pk,
            alias_blind_index=transaction.merchant_blind_index,
            default_category__isnull=False,
            default_category__is_active=True,
        )
        .filter(
            Q(payment_instrument_id=transaction.payment_instrument_id)
            | Q(payment_instrument__isnull=True)
        )
        .annotate(
            scope_rank=Case(
                When(payment_instrument_id=transaction.payment_instrument_id, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("scope_rank", "created_at")
        .first()
    )
    if alias is None:
        return None
    return CategoryDecision(alias.default_category, CategorySource.MERCHANT_ALIAS, alias.pk)


def _counterparty_rule(transaction: CanonicalTransaction, user: Any) -> CategoryDecision | None:
    if not transaction.counterparty_blind_index:
        return None
    rule = _by_specificity(
        transaction,
        CategoryRule.objects.filter(
            user_id=user.pk,
            is_active=True,
            category__is_active=True,
            rule_type=CategoryRule.RuleType.COUNTERPARTY_EXACT,
            merchant_pattern_blind_index=transaction.counterparty_blind_index,
        ).filter(_scoped_to(transaction)),
    ).first()
    if rule is None:
        return None
    return CategoryDecision(rule.category, CategorySource.COUNTERPARTY_RULE, rule.pk)


def _prior_confirmation(transaction: CanonicalTransaction, user: Any) -> CategoryDecision | None:
    """The category the user chose the last time this merchant appeared.

    Weaker than any written rule — the user filed one transaction, they did not
    state a policy — but stronger than a parser guess, because it is still a
    decision they made rather than one the system made for them.
    """

    if not transaction.merchant_blind_index:
        return None
    previous = (
        CanonicalTransaction.objects.filter(
            user_id=user.pk,
            merchant_blind_index=transaction.merchant_blind_index,
            category_source=CategorySource.MANUAL_OVERRIDE,
            category__isnull=False,
            category__is_active=True,
        )
        .exclude(pk=transaction.pk)
        .order_by("-occurred_at", "-created_at")
        .first()
    )
    if previous is None:
        return None
    return CategoryDecision(previous.category, CategorySource.PRIOR_CONFIRMATION, previous.pk)


def classify(
    transaction: CanonicalTransaction, *, user: Any, data_key: bytes | None = None
) -> CategoryDecision:
    """Decide this transaction's category and say what decided it.

    Pure with respect to the database: nothing is written here, so a caller can
    preview the answer before applying it.
    """

    if transaction.category_source in SETTLED:
        # The user has already answered. Re-running classification over their
        # answer would undo their work on a schedule — and that holds when the
        # answer was "none of these": clearing a category is a decision too, and
        # re-filing the row afterwards would be the same mistake.
        return CategoryDecision(
            transaction.category, CategorySource(transaction.category_source), transaction.pk
        )

    resolvers: tuple[Callable[[], CategoryDecision | None], ...] = (
        lambda: _merchant_rule(transaction, user, data_key),
        lambda: _card_rule(transaction, user),
        lambda: _merchant_alias(transaction, user),
        lambda: _any_counterparty_rule(transaction, user, data_key),
        lambda: _prior_confirmation(transaction, user),
    )
    for resolve in resolvers:
        decision = resolve()
        if decision is not None and decision.category is not None:
            return decision

    if transaction.category_id is not None:
        # Whatever the parser guessed at import survives when no rule speaks.
        return CategoryDecision(transaction.category, CategorySource.PARSER)
    return CategoryDecision(None, CategorySource.UNCATEGORIZED)
