"""Correcting a category from review, and choosing how far the correction goes.

The page shows what each scope would reach *before* anything is written, because
the difference between "this coffee" and "every coffee I have ever bought" is not
something a person should discover afterwards.
"""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.generic import View

from apps.core.errors import ApplicationError, ConflictError
from apps.core.key_scope import request_data_key, request_search_key
from apps.core.ownership import get_owned_object_or_404, owned_queryset
from apps.transactions.models import CanonicalTransaction

from .forms import CategoryCorrectionForm
from .models import Category, CategoryRule
from .rule_creation import SCOPE_LABELS, RuleScope, create_rule_from_correction, preview_rule
from .services import set_category_active


def _keys(request: HttpRequest) -> bytes:
    return request_data_key(request)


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
                CategoryCorrectionForm(user=request.user, data_key=_keys(request)),
            ),
        )

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = get_owned_object_or_404(CanonicalTransaction, request.user, pk=pk)
        form = CategoryCorrectionForm(request.POST, user=request.user, data_key=_keys(request))
        if not form.is_valid():
            return render(
                request,
                "categorization/category_correction.html",
                self._context(request, transaction, form),
                status=400,
            )
        data_key = _keys(request)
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
        data_key = _keys(request)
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
    """The rules that decide a category, in the order they are tried.

    Editing priorities, previewing conflicts, and enabling or disabling rules is
    #193. The ordering shown here is the one the engine actually applies, so a
    rule that never fires is at least visible.
    """

    template_name = "categorization/rule_list.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        data_key = _keys(request)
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
        return render(request, self.template_name, {"rows": rows})
