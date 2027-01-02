from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import FormView, View

from apps.categorization.services import (
    decrypt_normalized_merchant,
    find_merchant_alias,
    suggest_merchant_aliases,
)
from apps.categorization.tree import with_descendants
from apps.core.errors import ApplicationError
from apps.core.key_scope import request_data_key, request_search_key
from apps.core.ownership import get_owned_object_or_404, owned_queryset
from apps.core.selection_labels import (
    category_label,
    financial_account_label,
    payment_instrument_label,
)
from apps.ledger.confirmation import confirm_transaction, posting_problem
from apps.reports.spending import month_bounds, reportable_transactions
from apps.users.forms import PasswordConfirmationForm

from .classification import REFUND_TYPES, SPENDING_TYPES
from .deletion import delete_transaction
from .forms import ManualTransactionForm, TransactionCorrectionForm
from .history import CATEGORY_SOURCE_LABELS, category_history, ledger_legs
from .lifecycle import correct_confirmed_transaction
from .models import CanonicalTransaction
from .money import read_money

#: Transactions shown per page.
PAGE_SIZE = 50


def _key_version(request: HttpRequest) -> int:
    """The version new envelopes are labelled with: the active key's."""

    return int(getattr(request.user, "encryption_key_version", 1))


def _save(view: FormView, form: ManualTransactionForm) -> HttpResponse:  # type: ignore[type-arg]
    """Save a draft, and confirm it as well when that is the button pressed."""

    request = view.request
    data_key, key_version = request_data_key(request), _key_version(request)
    transaction = form.save(
        data_key=data_key,
        blind_index_key=request_search_key(request),
        key_version=key_version,
    )
    if "confirm" not in request.POST:
        messages.success(request, "Draft saved. Confirm it to include it in account balances.")
    elif problem := posting_problem(transaction):
        messages.warning(request, f"Saved as a draft, so no balance includes it yet. {problem}")
    else:
        confirm_transaction(
            transaction.pk, user=request.user, data_key=data_key, key_version=key_version
        )
        messages.success(request, "Transaction confirmed.")
    return redirect("transaction-detail", pk=transaction.pk)


class ManualTransactionCreateView(LoginRequiredMixin, FormView):  # type: ignore[type-arg]
    template_name = "transactions/transaction_form.html"
    form_class = ManualTransactionForm

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs.update(user=self.request.user, data_key=request_data_key(self.request))
        return kwargs

    def form_valid(self, form: ManualTransactionForm) -> HttpResponse:
        return _save(self, form)


class ManualTransactionUpdateView(LoginRequiredMixin, FormView):  # type: ignore[type-arg]
    template_name = "transactions/transaction_form.html"
    form_class = ManualTransactionForm
    instance: CanonicalTransaction | None = None

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        # The authentication check has to come first. ``LoginRequiredMixin`` does
        # it inside its own ``dispatch``, which this override precedes in the
        # MRO — so looking the row up here would run a database query for an
        # anonymous request and fail on the assertion rather than redirecting.
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.instance = get_owned_object_or_404(CanonicalTransaction, request.user, pk=kwargs["pk"])
        if request.method == "GET" and self.instance.status != CanonicalTransaction.Status.DRAFT:
            # Confirmed and voided rows are history. Offering a form whose every
            # submission is refused would only waste the person's typing.
            messages.info(
                request,
                "Only drafts can be edited. Correct the dates or the category here, or delete "
                "this transaction and enter it again.",
            )
            return redirect("transaction-detail", pk=self.instance.pk)
        return super().dispatch(request, *args, **kwargs)  # type: ignore[return-value]

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        assert self.instance is not None
        kwargs.update(
            user=self.request.user,
            instance=self.instance,
            data_key=request_data_key(self.request),
        )
        return kwargs

    def form_valid(self, form: ManualTransactionForm) -> HttpResponse:
        return _save(self, form)


@method_decorator(never_cache, name="dispatch")
class TransactionListView(LoginRequiredMixin, FormView):  # type: ignore[type-arg]
    template_name = "transactions/transaction_list.html"
    form_class = ManualTransactionForm

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        assert request.user.pk is not None
        owned = owned_queryset(CanonicalTransaction, request.user)
        rows = owned.select_related("category", "payment_instrument")
        if "category" in request.GET:
            rows = self._drill_down(request, rows)
        if request.GET.get("status") in CanonicalTransaction.Status.values:
            rows = rows.filter(status=request.GET["status"])
        # Paged before anything is decrypted: every row shown costs up to four
        # decryptions, and a few years of history would cost thousands.
        ordered = rows.order_by(*CanonicalTransaction._meta.ordering, "pk")
        page = Paginator(ordered, PAGE_SIZE).get_page(request.GET.get("page"))
        transactions: list[Any] = list(page.object_list)
        if transactions:
            key = request_data_key(request)
            for item in transactions:
                item.display_merchant = item.read_field("merchant_encrypted", key=key)
                item.display_amount = read_money(item, "amount_encrypted", data_key=key)
                item.display_category = (
                    item.category.read_field("name_encrypted", key=key)
                    if item.category
                    else "Uncategorized"
                )
                item.display_card = (
                    item.payment_instrument.read_field("name_encrypted", key=key)
                    if item.payment_instrument
                    else ""
                )
        query = request.GET.copy()
        query.pop("page", None)
        return render(
            request,
            self.template_name,
            {
                "transactions": transactions,
                "page": page,
                "query": query.urlencode(),
                "draft_count": owned.filter(status=CanonicalTransaction.Status.DRAFT).count(),
            },
        )

    def _drill_down(self, request: HttpRequest, rows: Any) -> Any:
        """The transactions behind one line of a spending report.

        Selects exactly what the report added up: the same types, currency and
        dates, and for a parent category everything beneath it. ``direct=1``
        asks for the category's own transactions only.
        """

        query = request.GET
        try:
            if "month" in query:
                month = datetime.strptime(query["month"], "%Y-%m")
                start, end = month_bounds(month.year, month.month)
            else:
                start = date.fromisoformat(query.get("start", ""))
                end = date.fromisoformat(query.get("end", ""))
            category = None if query["category"] == "none" else UUID(query["category"])
        except ValueError as error:
            raise Http404 from error
        rows = reportable_transactions(request.user, start=start, end=end).filter(
            pk__in=rows,
            currency=query.get("currency", "KRW"),
            transaction_type__in=SPENDING_TYPES | REFUND_TYPES,
        )
        if category is None or query.get("direct") == "1":
            rows = rows.filter(category_id=category)
        else:
            rows = rows.filter(category_id__in=with_descendants(request.user, category))
        return rows.select_related("category", "payment_instrument")


class TransactionConfirmView(LoginRequiredMixin, View):
    """Confirm one draft, so it reaches the ledger and the account balances."""

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = get_owned_object_or_404(CanonicalTransaction, request.user, pk=pk)
        try:
            confirm_transaction(
                transaction.pk,
                user=request.user,
                data_key=request_data_key(request),
                key_version=_key_version(request),
            )
        except ApplicationError as error:
            messages.error(request, error.public_message)
        else:
            messages.success(request, "Transaction confirmed.")
        return redirect("transaction-detail", pk=transaction.pk)


class TransactionCorrectView(LoginRequiredMixin, View):
    """Change a confirmed transaction's dates, and keep the reason."""

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = self._confirmed(request, pk)
        initial = {"occurred_at": transaction.occurred_at, "posted_at": transaction.posted_at}
        return self._page(request, transaction, TransactionCorrectionForm(initial=initial))

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = self._confirmed(request, pk)
        form = TransactionCorrectionForm(request.POST)
        if not form.is_valid():
            return self._page(request, transaction, form, status=400)
        _, changed = correct_confirmed_transaction(
            transaction.pk,
            user=request.user,
            data_key=request_data_key(request),
            key_version=_key_version(request),
            **form.cleaned_data,
        )
        if changed:
            messages.success(request, "The correction was saved.")
        else:
            messages.info(request, "Nothing was changed.")
        return redirect("transaction-detail", pk=transaction.pk)

    def _confirmed(self, request: HttpRequest, pk: Any) -> CanonicalTransaction:
        found: CanonicalTransaction = get_owned_object_or_404(
            CanonicalTransaction,
            request.user,
            pk=pk,
            status=CanonicalTransaction.Status.CONFIRMED,
        )
        return found

    def _page(
        self, request: HttpRequest, transaction: CanonicalTransaction, form: Any, status: int = 200
    ) -> HttpResponse:
        return render(
            request,
            "transactions/transaction_correct.html",
            {"transaction": transaction, "form": form},
            status=status,
        )


class DraftsConfirmView(LoginRequiredMixin, View):
    """Confirm every draft that says enough, because its owner asked for all of them."""

    def post(self, request: HttpRequest) -> HttpResponse:
        data_key, key_version = request_data_key(request), _key_version(request)
        confirmed = left = 0
        for draft in owned_queryset(CanonicalTransaction, request.user).filter(
            status=CanonicalTransaction.Status.DRAFT
        ):
            try:
                confirm_transaction(
                    draft.pk, user=request.user, data_key=data_key, key_version=key_version
                )
                confirmed += 1
            except (ApplicationError, ValidationError):
                left += 1
        messages.success(request, f"{confirmed} transaction(s) confirmed.")
        if left:
            messages.warning(
                request, f"{left} draft(s) need more detail. Open each one to see what is missing."
            )
        return redirect(f"{reverse('transaction-list')}?status=draft")


class TransactionDeleteView(LoginRequiredMixin, View):
    """Withdraw a transaction, behind a page that says what that means.

    The confirmation is a separate GET rather than a browser dialog because the
    consequences are not obvious from the button: the ledger is reversed, the
    observations that fed the transaction go back into the review queue, and
    none of it is undone by clicking again. A person is owed the chance to read
    that before it happens.
    """

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = get_owned_object_or_404(CanonicalTransaction, request.user, pk=pk)
        return self._page(request, transaction, PasswordConfirmationForm(request=request))

    def _page(
        self,
        request: HttpRequest,
        transaction: CanonicalTransaction,
        form: PasswordConfirmationForm,
        *,
        status: int = 200,
    ) -> HttpResponse:
        return render(
            request,
            "transactions/transaction_confirm_delete.html",
            {
                "transaction": transaction,
                "form": form,
                "posted_entry_count": transaction.ledger_entries.count(),
                "linked_observation_count": transaction.observations.count(),
            },
            status=status,
        )

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = get_owned_object_or_404(CanonicalTransaction, request.user, pk=pk)
        # Asked for even on a fresh session: an unlocked browser is enough to
        # read a transaction, and should not be enough to rewrite the books.
        form = PasswordConfirmationForm(request.POST, request=request)
        if not form.is_valid():
            return self._page(request, transaction, form, status=400)
        try:
            result = delete_transaction(
                transaction.pk,
                user=request.user,
                reason=request.POST.get("reason", ""),
                confirmed=request.POST.get("confirm") == "yes",
                data_key=request_data_key(request),
                key_version=_key_version(request),
            )
        except ApplicationError as error:
            messages.error(request, error.public_message)
            return redirect("transaction-delete", pk=transaction.pk)
        released = result.released_observation_count
        messages.success(
            request,
            "Transaction deleted and its ledger entries reversed."
            + (f" {released} observation(s) returned to review." if released else ""),
        )
        return redirect("transaction-list")


class TransactionDetailView(LoginRequiredMixin, View):
    """One transaction, decrypted for its owner.

    Specification section 24 gives a transaction its own address, separate from
    the edit form. A link to a transaction should show it, not open it for
    editing — and a confirmed transaction has no edit form to open.
    """

    template_name = "transactions/transaction_detail.html"

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        transaction = get_owned_object_or_404(CanonicalTransaction, request.user, pk=pk)
        data_key = request_data_key(request)
        return render(
            request,
            self.template_name,
            {
                "transaction": transaction,
                "merchant": transaction.read_field("merchant_encrypted", key=data_key),
                "counterparty": transaction.read_field("counterparty_encrypted", key=data_key),
                "notes": transaction.read_field("notes_encrypted", key=data_key),
                "amount": read_money(transaction, "amount_encrypted", data_key=data_key),
                "category": (
                    category_label(transaction.category, user=request.user, data_key=data_key)
                    if transaction.category
                    else "Uncategorized"
                ),
                "category_source": CATEGORY_SOURCE_LABELS.get(transaction.category_source, ""),
                "account": financial_account_label(
                    transaction.financial_account, user=request.user, data_key=data_key
                ),
                "card": (
                    payment_instrument_label(
                        transaction.payment_instrument, user=request.user, data_key=data_key
                    )
                    if transaction.payment_instrument
                    else ""
                ),
                "other_account": (
                    financial_account_label(
                        transaction.transfer_account, user=request.user, data_key=data_key
                    )
                    if transaction.transfer_account
                    else ""
                ),
                "posting_problem": (
                    posting_problem(transaction)
                    if transaction.status == CanonicalTransaction.Status.DRAFT
                    else ""
                ),
                "legs": ledger_legs(transaction, data_key=data_key),
                "history": category_history(transaction, user=request.user, data_key=data_key),
                **_sources(transaction, request.user, data_key),
                **_merchant_identity(request, transaction, data_key),
            },
        )


def _merchant_identity(
    request: HttpRequest, transaction: CanonicalTransaction, data_key: bytes
) -> dict[str, Any]:
    """The merchant this name is an alias of, or the ones it resembles."""

    merchant = transaction.read_field("merchant_encrypted", key=data_key)
    if not transaction.merchant_blind_index or not merchant:
        return {}
    card_id = transaction.payment_instrument_id
    alias = find_merchant_alias(
        user=request.user,
        merchant=merchant,
        blind_index_key=request_search_key(request),
        payment_instrument_id=card_id,
    )
    if alias is not None:
        return {"known_as": decrypt_normalized_merchant(alias, encryption_key=data_key)}
    return {
        "similar_merchants": suggest_merchant_aliases(
            user=request.user,
            merchant=merchant,
            encryption_key=data_key,
            payment_instrument_id=card_id,
            limit=3,
        )
    }


def _sources(transaction: CanonicalTransaction, user: Any, data_key: bytes) -> dict[str, Any]:
    """The screenshot rows behind a transaction, and how they were matched.

    Imported here because both apps depend on this one.
    """

    from apps.observations.selection_labels import observation_label
    from apps.reconciliation.forms import InstallmentPlanForm
    from apps.reconciliation.installments import can_have_plan
    from apps.reconciliation.models import InstallmentPlan, ReconciliationMatch

    observations = list(
        transaction.observations.filter(user_id=user.pk).order_by("created_at", "row_index")
    )
    matches = ReconciliationMatch.objects.filter(
        Q(left_observation__in=observations) | Q(right_observation__in=observations), user=user
    )
    plan = InstallmentPlan.objects.filter(purchase=transaction).first()
    return {
        "installment_plan": plan,
        "installment_form": (
            InstallmentPlanForm() if plan is None and can_have_plan(transaction) else None
        ),
        "sources": [
            {
                "observation": observation,
                "label": observation_label(observation, user=user, data_key=data_key),
            }
            for observation in observations
        ],
        "matches": matches,
    }
