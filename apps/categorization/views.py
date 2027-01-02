"""Correcting a category from review, and choosing how far the correction goes.

The page shows what each scope would reach *before* anything is written, because
the difference between "this coffee" and "every coffee I have ever bought" is not
something a person should discover afterwards.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.generic import View

from apps.core.errors import ApplicationError, ConflictError, InvalidRequestError
from apps.core.key_scope import request_data_key, request_search_key
from apps.core.ownership import get_owned_object_or_404, owned_queryset
from apps.transactions.models import CanonicalTransaction

from .forms import CategoryCorrectionForm, MerchantAliasForm
from .models import Category, CategoryRule, MerchantAlias
from .rule_creation import SCOPE_LABELS, RuleScope, create_rule_from_correction, preview_rule
from .services import (
    create_merchant_alias,
    delete_merchant_alias,
    set_category_active,
    set_rule_active,
)


def _merchant(transaction: CanonicalTransaction, *, data_key: bytes) -> str:
    """The merchant this rule will be keyed on.

    Rows written before field encryption reached this model hold the name in
    clear. Those are recognised by the absence of an envelope prefix rather than
    by catching a decryption failure: a real failure has to stay loud, because
    indexing a ciphertext would produce a rule that can never fire and nothing
    would say so (#163).
    """

    return transaction.read_field("merchant_encrypted", key=data_key)


class CategoryCorrectionView(LoginRequiredMixin, View):
    """Re-file one transaction, optionally writing a rule for the next one."""

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = get_owned_object_or_404(CanonicalTransaction, request.user, pk=pk)
        return render(
            request,
            "categorization/category_correction.html",
            self._context(
                request,
                transaction,
                CategoryCorrectionForm(user=request.user, data_key=request_data_key(request)),
            ),
        )

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = get_owned_object_or_404(CanonicalTransaction, request.user, pk=pk)
        form = CategoryCorrectionForm(
            request.POST, user=request.user, data_key=request_data_key(request)
        )
        if not form.is_valid():
            return render(
                request,
                "categorization/category_correction.html",
                self._context(request, transaction, form),
                status=400,
            )
        data_key = request_data_key(request)
        try:
            result = create_rule_from_correction(
                user=request.user,
                transaction=transaction,
                category=form.cleaned_data["category"],
                scope=form.cleaned_data["scope"],
                merchant=_merchant(transaction, data_key=data_key),
                encryption_key=data_key,
                key_version=int(getattr(request.user, "encryption_key_version", 1)),
                # The same derivation import used, so the rule's index
                # matches the one on the transaction it was written from.
                blind_index_key=request_search_key(request),
                apply_to_existing=form.cleaned_data["apply_to_existing"],
            )
        except ApplicationError as error:
            messages.error(request, error.public_message)
            return render(
                request,
                "categorization/category_correction.html",
                self._context(request, transaction, form),
                status=400,
            )
        if result.rule is None:
            messages.success(request, "The category was changed for this transaction.")
        else:
            messages.success(
                request,
                f"The category was changed and a rule was saved. "
                f"{result.reclassified} unconfirmed transactions were updated.",
            )
        return redirect("transaction-list")

    def _context(
        self, request: HttpRequest, transaction: CanonicalTransaction, form: Any
    ) -> dict[str, Any]:
        previews = []
        for scope in RuleScope:
            try:
                previews.append(
                    (
                        SCOPE_LABELS[scope],
                        preview_rule(user=request.user, transaction=transaction, scope=scope),
                    )
                )
            except ApplicationError:
                # A scope this transaction cannot support — a card rule with no
                # card — is simply not offered a preview.
                continue
        return {
            "transaction": transaction,
            "form": form,
            "previews": previews,
        }


class CategoryListView(LoginRequiredMixin, View):
    """The category tree, each child under its parent."""

    template_name = "categorization/category_list.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        data_key = request_data_key(request)
        names = {}
        children: dict[Any, list[Category]] = {}
        for category in owned_queryset(Category, request.user):
            names[category.pk] = category.read_field("name_encrypted", key=data_key)
            children.setdefault(category.parent_id, []).append(category)

        rows: list[dict[str, Any]] = []

        def add(parent_id: Any, depth: int) -> None:
            for category in sorted(
                children.get(parent_id, []), key=lambda item: names[item.pk].casefold()
            ):
                rows.append(
                    {
                        "category": category,
                        "name": names[category.pk],
                        "parent_name": names.get(parent_id),
                        # The stylesheet indents four levels; deeper ones still
                        # name their parent in the next column.
                        "depth": min(depth, 4),
                    }
                )
                add(category.pk, depth + 1)

        add(None, 0)
        return render(request, self.template_name, {"rows": rows})


class CategoryArchiveView(LoginRequiredMixin, View):
    """Hide a category from new choices, or bring it back."""

    def post(self, request: HttpRequest, pk: Any, is_active: bool) -> HttpResponse:
        category = get_owned_object_or_404(Category, request.user, pk=pk)
        try:
            set_category_active(user=request.user, category_id=category.pk, is_active=is_active)
        except ConflictError:
            # The general conflict message says "reload and try again", which
            # would not help: another category has to be changed first.
            messages.error(
                request,
                "Restore its parent category first."
                if is_active
                else "Archive its subcategories first.",
            )
        else:
            messages.success(
                request,
                "Category restored."
                if is_active
                else "Category archived. Its transactions keep it.",
            )
        return redirect("category-list")


class CategoryRuleListView(LoginRequiredMixin, View):
    """What decides a category: rules in the order they are tried, then aliases."""

    template_name = "categorization/rule_list.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        data_key = request_data_key(request)
        rows = [
            {
                "rule": rule,
                "pattern": rule.read_field("merchant_pattern_encrypted", key=data_key),
                "category": rule.category.read_field("name_encrypted", key=data_key),
            }
            for rule in owned_queryset(CategoryRule, request.user).select_related(
                "category", "payment_instrument", "financial_account"
            )
        ]
        aliases = [
            {
                "alias": alias,
                "name": alias.read_field("alias_encrypted", key=data_key),
                "merchant": alias.read_field("normalized_merchant_encrypted", key=data_key),
                "category": (
                    alias.default_category.read_field("name_encrypted", key=data_key)
                    if alias.default_category
                    else ""
                ),
            }
            for alias in owned_queryset(MerchantAlias, request.user).select_related(
                "default_category"
            )
        ]
        aliases.sort(key=lambda row: (row["merchant"], row["name"]))
        return render(request, self.template_name, {"rows": rows, "aliases": aliases})


class CategoryRuleActiveView(LoginRequiredMixin, View):
    """Stop a rule from deciding anything new, or let it again."""

    def post(self, request: HttpRequest, pk: Any, is_active: bool) -> HttpResponse:
        rule = get_owned_object_or_404(CategoryRule, request.user, pk=pk)
        set_rule_active(user=request.user, rule_id=rule.pk, is_active=is_active)
        messages.success(
            request,
            "The rule is on."
            if is_active
            else "The rule is off. Transactions it already filed keep their category.",
        )
        return redirect("category-rule-list")


class MerchantAliasCreateView(LoginRequiredMixin, View):
    """Say that two names are the same merchant.

    Reached from a transaction, the form starts with that transaction's merchant
    and the alias it resembles. Both are named by identifier, because a merchant
    in an address ends up in browser history and server logs.
    """

    template_name = "categorization/alias_form.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        data_key = request_data_key(request)
        initial: dict[str, Any] = {}
        if "transaction" in request.GET:
            transaction = self._named(request, CanonicalTransaction, "transaction")
            initial["alias"] = _merchant(transaction, data_key=data_key)
            initial["default_category"] = transaction.category_id
        if "like" in request.GET:
            similar = self._named(request, MerchantAlias, "like")
            initial["merchant"] = similar.read_field("normalized_merchant_encrypted", key=data_key)
            initial["default_category"] = similar.default_category_id
        form = MerchantAliasForm(user=request.user, data_key=data_key, initial=initial)
        return render(request, self.template_name, {"form": form})

    def post(self, request: HttpRequest) -> HttpResponse:
        data_key = request_data_key(request)
        form = MerchantAliasForm(request.POST, user=request.user, data_key=data_key)
        if form.is_valid():
            try:
                create_merchant_alias(
                    user=request.user,
                    alias=form.cleaned_data["alias"],
                    normalized_merchant=form.cleaned_data["merchant"],
                    default_category=form.cleaned_data["default_category"],
                    encryption_key=data_key,
                    blind_index_key=request_search_key(request),
                    key_version=int(getattr(request.user, "encryption_key_version", 1)),
                )
            except ValidationError:
                form.add_error("alias", "There is already an alias for this name.")
            except InvalidRequestError:
                form.add_error("alias", "Enter names that contain letters or digits.")
            else:
                messages.success(request, "The alias was saved.")
                return redirect("category-rule-list")
        return render(request, self.template_name, {"form": form}, status=400)

    def _named(self, request: HttpRequest, model: Any, parameter: str) -> Any:
        try:
            pk = UUID(request.GET[parameter])
        except ValueError as error:
            raise Http404 from error
        return get_owned_object_or_404(model, request.user, pk=pk)


class MerchantAliasDeleteView(LoginRequiredMixin, View):
    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        alias = get_owned_object_or_404(MerchantAlias, request.user, pk=pk)
        delete_merchant_alias(user=request.user, alias_id=alias.pk)
        messages.success(request, "The alias was removed.")
        return redirect("category-rule-list")
