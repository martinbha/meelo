from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from django.db import transaction as db_transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from apps.core.audit import record_audit_event
from apps.core.blind_index import SearchKey
from apps.core.crypto import InvalidCiphertextError
from apps.core.errors import ConflictError, InvalidRequestError
from apps.core.searchable import counterparty_index
from apps.transactions.models import CanonicalTransaction

from .engine import CategoryDecision, CategorySource, classify
from .models import Category, CategoryRule, MerchantAlias
from .normalization import (
    MerchantSimilarity,
    display_merchant,
    merchant_blind_index,
    normalize_merchant,
    rank_candidates,
)

#: Rule types whose pattern is a counterparty rather than a merchant.
COUNTERPARTY_RULE_TYPES = frozenset(
    {CategoryRule.RuleType.COUNTERPARTY_EXACT, CategoryRule.RuleType.COUNTERPARTY_CONTAINS}
)


def _check_owned(user: Any, **objects: Any) -> None:
    for name, obj in objects.items():
        if obj is not None and obj.user_id != user.pk:
            raise InvalidRequestError(f"The {name.replace('_', ' ')} does not belong to this user.")


@db_transaction.atomic
def create_merchant_alias(
    *,
    user: Any,
    alias: str,
    normalized_merchant: str,
    encryption_key: bytes,
    blind_index_key: SearchKey | bytes,
    key_version: int,
    default_category: Category | None = None,
    payment_instrument: Any | None = None,
) -> MerchantAlias:
    _check_owned(
        user,
        default_category=default_category,
        payment_instrument=payment_instrument,
    )
    alias_record = MerchantAlias(
        id=uuid.uuid4(),
        user=user,
        alias_blind_index=merchant_blind_index(alias, user_id=user.pk, key=blind_index_key),
        normalized_merchant_blind_index=merchant_blind_index(
            normalized_merchant, user_id=user.pk, key=blind_index_key
        ),
        default_category=default_category,
        payment_instrument=payment_instrument,
    )
    alias_record.encrypt_fields(
        {
            # Kept as typed, because these are shown. The indexes above normalize.
            "alias_encrypted": display_merchant(alias),
            "normalized_merchant_encrypted": display_merchant(normalized_merchant),
        },
        key=encryption_key,
        key_version=key_version,
    )
    alias_record.full_clean()
    alias_record.save()
    record_audit_event(
        user=user,
        event_type="merchant_alias_created",
        obj=alias_record,
        metadata={
            "has_default_category": default_category is not None,
            "card_scoped": payment_instrument is not None,
        },
    )
    return alias_record


@db_transaction.atomic
def delete_merchant_alias(*, user: Any, alias_id: Any) -> None:
    """Forget an alias. Transactions keep the category it already gave them."""

    alias = MerchantAlias.objects.select_for_update().filter(user=user, pk=alias_id).first()
    if alias is None:
        raise InvalidRequestError("Merchant alias not found.")
    record_audit_event(user=user, event_type="merchant_alias_deleted", obj=alias)
    alias.delete()


def find_merchant_alias(
    *,
    user: Any,
    merchant: str,
    blind_index_key: SearchKey | bytes,
    payment_instrument_id: Any | None = None,
    additional_keys: Sequence[SearchKey | bytes] = (),
) -> MerchantAlias | None:
    """The alias for one merchant, matched against every live search key.

    ``additional_keys`` carries the retired search key during a rotation. A
    lookup that knew about only the current one would find the rows already
    reindexed and miss the rest — and report that as "no alias", which is a
    perfectly ordinary answer and therefore invisible (#168).
    """

    from apps.core.management.commands.rotate_search_key import any_version

    tokens = [merchant_blind_index(merchant, user_id=user.pk, key=blind_index_key)]
    tokens.extend(
        merchant_blind_index(merchant, user_id=user.pk, key=key) for key in additional_keys
    )
    return (
        MerchantAlias.objects.filter(user=user)
        .filter(any_version("alias_blind_index", tokens))
        .filter(Q(payment_instrument_id=payment_instrument_id) | Q(payment_instrument__isnull=True))
        .annotate(
            scope_rank=Case(
                When(payment_instrument_id=payment_instrument_id, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("scope_rank", "created_at")
        .first()
    )


def decrypt_normalized_merchant(alias: MerchantAlias, *, encryption_key: bytes) -> str:
    return alias.decrypt_field("normalized_merchant_encrypted", key=encryption_key)


def suggest_merchant_aliases(
    *,
    user: Any,
    merchant: str,
    encryption_key: bytes,
    payment_instrument_id: Any | None = None,
    limit: int = 5,
) -> tuple[tuple[MerchantSimilarity, MerchantAlias], ...]:
    """Aliases that resemble this merchant without matching it exactly.

    The exact path is a blind-index lookup and costs one query. This is the
    fallback for when that finds nothing: the user's own aliases are decrypted
    and scored in memory, because a similarity score cannot be computed in the
    database without putting merchant plaintext there.

    Uncertain matches are included rather than filtered out. A weak suggestion
    a reviewer can see is a suggestion they can correct; one that was silently
    discarded is a merchant that stays unlinked forever.
    """

    aliases = list(
        MerchantAlias.objects.filter(user_id=user.pk).filter(
            Q(payment_instrument_id=payment_instrument_id) | Q(payment_instrument__isnull=True)
        )
    )
    by_name: dict[str, MerchantAlias] = {}
    for alias in aliases:
        try:
            by_name[decrypt_normalized_merchant(alias, encryption_key=encryption_key)] = alias
        except InvalidCiphertextError:
            # A row this key cannot read is not this user's to suggest.
            continue
    # A name that normalizes the same is that merchant already, not a lookalike.
    same = normalize_merchant(merchant)
    ranked = [item for item in rank_candidates(merchant, by_name) if item.normalized != same]
    return tuple((item, by_name[item.candidate]) for item in ranked[:limit])


def rule_pattern_index(rule_type: str, value: str, *, user_id: Any, key: SearchKey | bytes) -> str:
    """The token a rule of this type must store to ever match anything.

    Blind indexes are domain-separated on purpose: a merchant named ``4200`` and
    a counterparty named ``4200`` must not produce the same token. That
    separation cuts both ways — a counterparty rule whose pattern was indexed in
    the merchant domain is compared against a counterparty-domain token and can
    never fire, at all, for any input. Nothing raises and no row is wrong; the
    rule simply does nothing forever.

    So the domain follows the rule type rather than the column name. The column
    is called ``merchant_pattern_blind_index`` for historical reasons; what it
    holds depends on what the rule is about.
    """

    if rule_type in COUNTERPARTY_RULE_TYPES:
        return counterparty_index(value, user_id=user_id, key=key)
    return merchant_blind_index(value, user_id=user_id, key=key)


@db_transaction.atomic
def create_exact_merchant_rule(
    *,
    user: Any,
    merchant: str,
    category: Category,
    encryption_key: bytes,
    blind_index_key: SearchKey | bytes,
    key_version: int,
    payment_instrument: Any | None = None,
    financial_account: Any | None = None,
    priority: int = 0,
) -> CategoryRule:
    _check_owned(
        user,
        category=category,
        payment_instrument=payment_instrument,
        financial_account=financial_account,
    )
    rule = CategoryRule(
        id=uuid.uuid4(),
        user=user,
        category=category,
        merchant_pattern_blind_index=rule_pattern_index(
            CategoryRule.RuleType.MERCHANT_EXACT, merchant, user_id=user.pk, key=blind_index_key
        ),
        payment_instrument=payment_instrument,
        financial_account=financial_account,
        priority=priority,
    )
    rule.encrypt_fields(
        {"merchant_pattern_encrypted": normalize_merchant(merchant)},
        key=encryption_key,
        key_version=key_version,
    )
    rule.full_clean()
    rule.save()
    record_audit_event(
        user=user,
        event_type="category_rule_created",
        obj=rule,
        metadata={"rule_type": rule.rule_type, "priority": priority},
    )
    return rule


@db_transaction.atomic
def set_rule_active(*, user: Any, rule_id: Any, is_active: bool) -> CategoryRule:
    rule = CategoryRule.objects.select_for_update().filter(user=user, pk=rule_id).first()
    if rule is None:
        raise InvalidRequestError("Category rule not found.")
    if rule.is_active == is_active:
        return rule
    rule.is_active = is_active
    rule.disabled_at = None if is_active else timezone.now()
    rule.save(update_fields=("is_active", "disabled_at", "updated_at"))
    record_audit_event(
        user=user,
        event_type="category_rule_enabled" if is_active else "category_rule_disabled",
        obj=rule,
    )
    return rule


def store_decision(transaction: CanonicalTransaction, decision: CategoryDecision) -> bool:
    """Write a decision onto a transaction, or leave it alone if it agrees.

    Returns whether anything was written, so a bulk re-run can report how much
    it changed without churning every row's ``updated_at`` to find out.
    """

    target = decision.category.pk if decision.category is not None else None
    if transaction.category_id == target and transaction.category_source == decision.source:
        return False
    transaction.category = decision.category
    transaction.category_source = decision.source
    transaction.save(update_fields=("category", "category_source", "updated_at"))
    return True


@db_transaction.atomic
def set_category_active(*, user: Any, category_id: Any, is_active: bool) -> Category:
    """Archive a category, or bring it back.

    Nothing is re-filed: transactions keep the category they were given. The
    tree stays consistent instead — a visible child under an archived parent
    could not be picked with its path intact, so each has to follow the other.
    """

    category = Category.objects.select_for_update().filter(user=user, pk=category_id).first()
    if category is None:
        raise InvalidRequestError("Category not found.")
    if category.is_active == is_active:
        return category
    if not is_active and category.children.filter(is_active=True).exists():
        raise ConflictError("Archive its subcategories first.")
    if is_active and category.parent is not None and not category.parent.is_active:
        raise ConflictError("Restore its parent category first.")
    category.is_active = is_active
    category.save(update_fields=("is_active", "updated_at"))
    record_audit_event(
        user=user,
        event_type="category_restored" if is_active else "category_archived",
        obj=category,
    )
    return category


@db_transaction.atomic
def categorize_transaction(
    *, transaction_id: Any, user: Any, data_key: bytes | None = None
) -> CategoryDecision:
    """Apply the priority engine to one transaction and record what decided it.

    Repeating the call is safe and cheap: a decision that matches what is
    already stored writes nothing, so a bulk re-run does not churn every row's
    ``updated_at``.
    """

    transaction = (
        CanonicalTransaction.objects.select_for_update()
        .filter(user=user, pk=transaction_id)
        .first()
    )
    if transaction is None:
        raise InvalidRequestError("Transaction not found.")
    if transaction.status == CanonicalTransaction.Status.CONFIRMED:
        raise ConflictError("Confirmed transactions require explicit category correction.")

    decision = classify(transaction, user=user, data_key=data_key)
    if not store_decision(transaction, decision):
        return decision
    if decision.is_categorized:
        record_audit_event(
            user=user,
            event_type="category_rule_applied",
            obj=transaction,
            metadata={
                "source": str(decision.source),
                "category_id": str(transaction.category_id),
                "source_id": str(decision.source_id) if decision.source_id else "",
            },
        )
    return decision


@db_transaction.atomic
def set_category_manually(
    *, transaction_id: Any, user: Any, category: Category | None
) -> CategoryDecision:
    """Record the category the user chose, and stop guessing at this row.

    This is the explicit correction path a confirmed transaction is allowed to
    take: the category is the one part of a confirmed row a person is expected
    to keep refining, and refusing it would leave them with a total they know is
    wrong and cannot fix.
    """

    transaction = (
        CanonicalTransaction.objects.select_for_update()
        .filter(user=user, pk=transaction_id)
        .first()
    )
    if transaction is None:
        raise InvalidRequestError("Transaction not found.")
    _check_owned(user, category=category)

    transaction.category = category
    # Recorded as the user's own decision even when they cleared it: "none of
    # these" is an answer, and re-filing the row on the next run would undo it.
    transaction.category_source = CategorySource.MANUAL_OVERRIDE
    transaction.save(update_fields=("category", "category_source", "updated_at"))
    record_audit_event(
        user=user,
        event_type="category_changed",
        obj=transaction,
        metadata={
            "source": transaction.category_source,
            # The identifier, never the name: a category name is the user's own
            # words about their spending.
            "category_id": str(category.pk) if category is not None else "",
        },
    )
    return CategoryDecision(category, CategorySource(transaction.category_source), transaction.pk)
