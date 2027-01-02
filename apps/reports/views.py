"""Report pages.

Nothing here is cached. Every figure on these pages is derived from amounts
encrypted per user, and a cached total is a plaintext copy of somebody's
finances living outside the encrypted store. The pages are cheap to rebuild and
expensive to leak, which settles the trade (specification 22.5).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import MINYEAR, date
from typing import Any
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import View

from apps.categorization.models import Category
from apps.core.currencies import is_supported, normalize_code
from apps.core.error_views import render_error_page
from apps.core.errors import ApplicationError
from apps.core.key_scope import request_data_key
from apps.core.ownership import owned_queryset
from apps.core.selection_labels import (
    category_label,
    financial_account_label,
    payment_instrument_label,
)
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.observations.selection_labels import observation_label
from apps.reconciliation.refunds import unmatched_refunds
from apps.reconciliation.services import queue_match_ids

from .activity import account_activity, instrument_activity
from .breakdown import category_breakdown, category_tree, merchant_breakdown, reconciles
from .forms import ExportRequestForm
from .models import TransactionExport
from .monthly import monthly_context
from .overview import period_overview
from .services import available_exports, create_export, delete_export, read_export
from .spending import month_bounds, monthly_spending, monthly_trend
from .workload import outstanding_work

DEFAULT_CURRENCY = "KRW"


def _month(request: HttpRequest) -> tuple[int, int]:
    """The month being reported, defaulting to the current one."""

    today = timezone.localdate()
    try:
        year = int(request.GET.get("year") or today.year)
        month = int(request.GET.get("month") or today.month)
        month_bounds(year, month)
    except (TypeError, ValueError):
        return today.year, today.month
    return year, month


def _range(request: HttpRequest, year: int, month: int) -> tuple[date, date]:
    """An explicit date range if one was given, otherwise the whole month."""

    start, end = month_bounds(year, month)
    try:
        if request.GET.get("start"):
            start = date.fromisoformat(request.GET["start"])
        if request.GET.get("end"):
            end = date.fromisoformat(request.GET["end"])
    except ValueError:
        return month_bounds(year, month)
    if end < start:
        return month_bounds(year, month)
    return start, end


def _owned_id(request: HttpRequest, model: Any, parameter: str) -> Any:
    """An identifier from the query string, only ever one the user owns.

    An identifier the user does not own is dropped rather than applied. Applying
    it would render an empty page implying they had spent nothing.
    """

    try:
        requested = UUID(request.GET.get(parameter, ""))
    except ValueError:
        return None
    return (
        owned_queryset(model, request.user)
        .filter(pk=requested)
        .values_list("pk", flat=True)
        .first()
    )


@method_decorator(never_cache, name="dispatch")
class PrivateView(LoginRequiredMixin, View):
    """A page of decrypted figures: signed-in only, and never cached."""


@dataclass(frozen=True, slots=True)
class Period:
    """What the page was asked to report on."""

    year: int
    month: int
    start: date
    end: date
    currency: str

    @property
    def is_whole_month(self) -> bool:
        return (self.start, self.end) == month_bounds(self.year, self.month)


class PeriodReportView(PrivateView):
    """One report over one month or date range, in one currency."""

    template_name = ""

    def get(self, request: HttpRequest) -> HttpResponse:
        year, month = _month(request)
        start, end = _range(request, year, month)
        currency = normalize_code(request.GET.get("currency") or DEFAULT_CURRENCY)
        if not is_supported(currency):
            return render_error_page(request, status=400)
        period = Period(year, month, start, end, currency)
        context = self.report(request, period, request_data_key(request))
        return render(request, self.template_name, {**asdict(period), **context})

    def report(self, request: HttpRequest, period: Period, data_key: bytes) -> dict[str, Any]:
        raise NotImplementedError


class SpendingReportView(PeriodReportView):
    """Spending by category and by merchant, for one period."""

    grouping = "category"
    template_name = "reports/spending_report.html"

    def report(self, request: HttpRequest, period: Period, data_key: bytes) -> dict[str, Any]:
        category_id = _owned_id(request, Category, "category")
        build = category_breakdown if self.grouping == "category" else merchant_breakdown
        breakdown = build(
            request.user,
            start=period.start,
            end=period.end,
            currency=period.currency,
            data_key=data_key,
            category_id=category_id,
        )
        month_totals = monthly_spending(
            request.user, year=period.year, month=period.month, data_key=data_key
        ).totals(period.currency)
        whole_month = period.is_whole_month and category_id is None
        category_options = [
            {
                "id": category.pk,
                "label": category_label(category, user=request.user, data_key=data_key),
            }
            for category in owned_queryset(Category, request.user).select_related("parent")
        ]
        return {
            "grouping": self.grouping,
            "breakdown": breakdown,
            "month_totals": month_totals,
            # Only meaningful when the page shows the whole month unfiltered;
            # a narrowed range is *expected* to differ from the month.
            "reconciles": reconciles(breakdown, month_totals) if whole_month else None,
            "selected_category": category_id,
            "category_options": category_options,
            "tree": (
                category_tree(request.user, breakdown, data_key=data_key)
                if self.grouping == "category"
                else ()
            ),
        }


class MerchantReportView(SpendingReportView):
    """The same period, grouped by merchant instead."""

    grouping = "merchant"


class AccountReportView(PeriodReportView):
    """Activity by account, with card payments shown apart from spending."""

    grouping = "account"
    template_name = "reports/activity_report.html"

    def report(self, request: HttpRequest, period: Period, data_key: bytes) -> dict[str, Any]:
        account_id = _owned_id(request, FinancialAccount, "account")
        instrument_id = _owned_id(request, PaymentInstrument, "instrument")
        build = account_activity if self.grouping == "account" else instrument_activity
        report = build(
            request.user,
            start=period.start,
            end=period.end,
            currency=period.currency,
            data_key=data_key,
            account_id=account_id,
            instrument_id=instrument_id,
        )
        account_options = [
            {
                "id": account.pk,
                "label": financial_account_label(account, user=request.user, data_key=data_key),
            }
            for account in owned_queryset(FinancialAccount, request.user)
        ]
        instrument_options = [
            {
                "id": instrument.pk,
                "label": payment_instrument_label(instrument, user=request.user, data_key=data_key),
            }
            for instrument in owned_queryset(PaymentInstrument, request.user).select_related(
                "financial_account"
            )
        ]
        return {
            "report": report,
            "grouping": self.grouping,
            "selected_account": account_id,
            "selected_instrument": instrument_id,
            "account_options": account_options,
            "instrument_options": instrument_options,
        }


class CardReportView(AccountReportView):
    """The same period, grouped by card instead."""

    grouping = "instrument"


class OverviewReportView(PeriodReportView):
    """Income against spending, with every exclusion named."""

    template_name = "reports/overview_report.html"

    def report(self, request: HttpRequest, period: Period, data_key: bytes) -> dict[str, Any]:
        overview = period_overview(
            request.user,
            start=period.start,
            end=period.end,
            currency=period.currency,
            data_key=data_key,
        )
        return {
            **monthly_context(
                request.user,
                period.start,
                period.end,
                period.currency,
                data_key,
                overview.net_spending_minor,
            ),
            "overview": overview,
            "figures": overview.figures(),
        }


#: Period lengths the trend offers. Bounded because every month is decrypted.
TREND_MONTHS = (3, 6, 12, 24)


class TrendReportView(PrivateView):
    """Income, spending and the difference, month by month."""

    template_name = "reports/trend_report.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        year, month = _month(request)
        currency = normalize_code(request.GET.get("currency") or DEFAULT_CURRENCY)
        requested = request.GET.get("months") or "6"
        if (
            not is_supported(currency)
            or requested not in {str(length) for length in TREND_MONTHS}
            # Too close to the first year to have two years before it.
            or year <= MINYEAR + 2
        ):
            return render_error_page(request, status=400)
        rows = monthly_trend(
            request.user,
            year=year,
            month=month,
            months=int(requested),
            currency=currency,
            data_key=request_data_key(request),
        )
        return render(
            request,
            self.template_name,
            {
                "rows": rows,
                "months": int(requested),
                "month_options": TREND_MONTHS,
                "income_minor": sum(totals.income_minor for _, totals in rows),
                "spending_minor": sum(totals.net_spending_minor for _, totals in rows),
                "net_minor": sum(totals.net_position_minor for _, totals in rows),
                "neutral_minor": sum(totals.neutral_minor for _, totals in rows),
                "year": year,
                "month": month,
                "currency": currency,
            },
        )


#: Unmatched refunds listed on the page; the count covers the rest.
UNMATCHED_REFUNDS_SHOWN = 25


class WorkloadReportView(PrivateView):
    """What is still waiting for a decision, and where to make it."""

    template_name = "reports/workload_report.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        # Reconciliation candidates reach the queue counts as identifiers, which
        # is how the observations app stays unaware of this one.
        workload = outstanding_work(request.user, match_ids=queue_match_ids(request.user))
        data_key = request_data_key(request)
        refunds = unmatched_refunds(request.user)
        return render(
            request,
            self.template_name,
            {
                "workload": workload,
                "unmatched_refund_count": refunds.count(),
                "unmatched_refunds": [
                    (row, observation_label(row, user=request.user, data_key=data_key))
                    for row in refunds[:UNMATCHED_REFUNDS_SHOWN]
                ],
            },
        )


class ExportView(PrivateView):
    """Generate an export, and list the ones still downloadable."""

    template_name = "reports/exports.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        return render(request, self.template_name, self._context(request, ExportRequestForm()))

    def post(self, request: HttpRequest) -> HttpResponse:
        form = ExportRequestForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, self._context(request, form), status=400)
        try:
            record = create_export(
                user=request.user,
                export_format=form.cleaned_data["export_format"],
                start=form.cleaned_data.get("start"),
                end=form.cleaned_data.get("end"),
                data_key=request_data_key(request),
                passphrase=form.cleaned_data.get("passphrase") or "",
            )
        except ApplicationError as error:
            messages.error(request, error.public_message)
            return render(request, self.template_name, self._context(request, form), status=400)
        messages.success(
            request,
            f"{record.row_count} transaction(s) exported. The file is deleted "
            f"automatically at {record.expires_at:%H:%M}.",
        )
        return redirect("report-exports")

    def _context(self, request: HttpRequest, form: Any) -> dict[str, Any]:
        return {"form": form, "exports": available_exports(request.user)}


class ExportDownloadView(PrivateView):
    """Stream one export to its owner."""

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        try:
            record, payload = read_export(pk, user=request.user)
        except ApplicationError as error:
            messages.error(request, error.public_message)
            return redirect("report-exports")
        content_type = {
            TransactionExport.Format.CSV: "text/csv",
            TransactionExport.Format.JSON: "application/json",
            TransactionExport.Format.ENCRYPTED: "application/octet-stream",
        }[TransactionExport.Format(record.export_format)]
        response = HttpResponse(payload, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{record.filename}"'
        # Never cached anywhere: this body is the user's financial history in
        # readable form.
        response["Cache-Control"] = "private, no-store"
        return response


class ExportDeleteView(PrivateView):
    """Delete one export's file now rather than waiting for its expiry."""

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        try:
            delete_export(pk, user=request.user)
            messages.success(request, "The export file was deleted.")
        except ApplicationError as error:
            messages.error(request, error.public_message)
        return redirect("report-exports")
