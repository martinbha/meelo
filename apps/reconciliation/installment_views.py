"""Pages for purchases paid in installments."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import View

from apps.core.errors import ApplicationError
from apps.core.key_scope import request_data_key
from apps.core.ownership import get_owned_object_or_404
from apps.transactions.models import CanonicalTransaction

from .forms import InstallmentCancelForm, InstallmentPaymentForm, InstallmentPlanForm
from .installments import (
    InstallmentError,
    apply_payment,
    available_payments,
    available_refunds,
    cancel_plan,
    create_plan,
    live_plans,
    plan_state,
    remove_payment,
)
from .models import InstallmentPlan


def _explain(request: HttpRequest, error: ApplicationError) -> None:
    """An installment error names a rule, not a value, so it can be shown as is."""

    messages.error(
        request, str(error) if isinstance(error, InstallmentError) else error.public_message
    )


@method_decorator(never_cache, name="dispatch")
class InstallmentListView(LoginRequiredMixin, View):
    def get(self, request: HttpRequest) -> HttpResponse:
        data_key = request_data_key(request)
        rows = [
            {
                "state": plan_state(plan, data_key=data_key),
                "merchant": plan.purchase.read_field("merchant_encrypted", key=data_key),
            }
            for plan in live_plans(request.user)
        ]
        return render(request, "reconciliation/installment_list.html", {"rows": rows})


class InstallmentCreateView(LoginRequiredMixin, View):
    """Start tracking a purchase, from its own page."""

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        purchase = get_owned_object_or_404(CanonicalTransaction, request.user, pk=pk)
        form = InstallmentPlanForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Enter a number of months from 2 to 60.")
            return redirect("transaction-detail", pk=purchase.pk)
        try:
            plan = create_plan(purchase.pk, user=request.user, months=form.cleaned_data["months"])
        except ApplicationError as error:
            _explain(request, error)
            return redirect("transaction-detail", pk=purchase.pk)
        return redirect("installment-detail", pk=plan.pk)


@method_decorator(never_cache, name="dispatch")
class InstallmentDetailView(LoginRequiredMixin, View):
    """One plan: what was paid, what is left, and the two ways it can end."""

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        return self._page(request, self._plan(request, pk))

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        plan = self._plan(request, pk)
        action = request.POST.get("action")
        if action not in {"pay", "remove", "cancel"}:
            raise Http404
        data_key = request_data_key(request)
        version = request.user.encryption_key_version  # type: ignore[union-attr]
        state = plan_state(plan, data_key=data_key)
        try:
            if action == "pay":
                form = InstallmentPaymentForm(
                    request.POST,
                    payments=available_payments(plan, data_key=data_key),
                    currency=state.currency,
                )
                if not form.is_valid():
                    return self._page(request, plan, payment_form=form, status=400)
                apply_payment(
                    plan.pk,
                    user=request.user,
                    payment_id=UUID(form.cleaned_data["payment"]),
                    amount=form.cleaned_data["amount"],
                    data_key=data_key,
                    key_version=version,
                )
                messages.success(request, "The payment was applied.")
            elif action == "remove":
                chosen = request.POST.get("record")
                record = next(
                    (item for item in plan.payments.all() if str(item.pk) == chosen), None
                )
                if record is None:
                    raise InstallmentError("That payment is not part of this plan.")
                remove_payment(plan.pk, user=request.user, record_id=record.pk)
                messages.success(request, "The payment was removed from this plan.")
            else:
                cancel_form = InstallmentCancelForm(
                    request.POST, refunds=available_refunds(plan, state, data_key=data_key)
                )
                if not cancel_form.is_valid():
                    return self._page(request, plan, cancel_form=cancel_form, status=400)
                refund = cancel_form.cleaned_data["refund"]
                cancel_plan(
                    plan.pk,
                    user=request.user,
                    occurred_at=cancel_form.cleaned_data["occurred_at"],
                    refund_id=UUID(refund) if refund else None,
                    data_key=data_key,
                    key_version=version,
                )
                messages.success(request, "The rest of the plan was cancelled.")
        except ApplicationError as error:
            _explain(request, error)
        return redirect("installment-detail", pk=plan.pk)

    def _plan(self, request: HttpRequest, pk: Any) -> InstallmentPlan:
        plan = live_plans(request.user).filter(pk=pk).first()
        if plan is None:
            raise Http404
        return plan

    def _page(
        self,
        request: HttpRequest,
        plan: InstallmentPlan,
        *,
        payment_form: InstallmentPaymentForm | None = None,
        cancel_form: InstallmentCancelForm | None = None,
        status: int = 200,
    ) -> HttpResponse:
        data_key = request_data_key(request)
        state = plan_state(plan, data_key=data_key)
        payments = available_payments(plan, data_key=data_key) if state.is_open else []
        if state.is_open:
            payment_form = payment_form or InstallmentPaymentForm(
                payments=payments,
                currency=state.currency,
                initial={"amount": state.next_amount.decimal_amount},
            )
            cancel_form = cancel_form or InstallmentCancelForm(
                refunds=available_refunds(plan, state, data_key=data_key),
                initial={"occurred_at": timezone.localdate()},
            )
        return render(
            request,
            "reconciliation/installment_detail.html",
            {
                "plan": plan,
                "state": state,
                "merchant": plan.purchase.read_field("merchant_encrypted", key=data_key),
                "upcoming": state.upcoming(timezone.localdate()),
                "has_payments": bool(payments),
                "payment_form": payment_form,
                "cancel_form": cancel_form,
            },
            status=status,
        )
