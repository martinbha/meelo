"""Reviewing proposed relationships between observations.

Duplicates are compared side by side and merged only when a person picks the
winning row. Settlements, debit-card purchases, transfers and refunds are
recorded as one transaction that both rows point at.

Every proposal arrives with its reasons attached. A score alone would leave a
reviewer nothing to check but the number, and deferring to the number is the
one thing this queue exists to prevent.
"""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import View

from apps.core.errors import ApplicationError
from apps.core.key_scope import request_data_key, request_search_key
from apps.core.ownership import get_owned_object_or_404
from apps.core.selection_labels import payment_instrument_label
from apps.observations.review import decrypt_observation

from .explanations import describe_features, proposed_transaction_type_label
from .forms import ManualLinkForm
from .models import ReconciliationMatch
from .refunds import confirm_refund_match
from .services import (
    confirm_duplicate_match,
    confirm_match,
    decrypt_match_features,
    link_observations,
    open_matches,
    reject_match,
    unlink_match,
)
from .shared_events import EVENT_TYPES, confirm_shared_event
from .statements import summarize_statements
from .transfers import confirm_internal_transfer

#: Candidates shown per page. Matches the review queue so the two feel alike.
MATCH_PAGE_SIZE = 25


def _key_version(request: HttpRequest) -> int:
    """The version new envelopes are labelled with: the active key's."""

    return int(getattr(request.user, "encryption_key_version", 1))


class MatchQueueView(LoginRequiredMixin, View):
    """Everything reconciliation has proposed and nobody has decided yet."""

    def get(self, request: HttpRequest) -> HttpResponse:
        requested = request.GET.get("type") or None
        if requested is not None and requested not in ReconciliationMatch.MatchType.values:
            requested = None
        matches = open_matches(request.user, match_type=requested).select_related(
            "left_observation", "right_observation"
        )
        # Paginated before anything is decrypted: reading the evidence costs one
        # decryption per candidate, and a user with a backlog would otherwise
        # pay for the whole queue to render a screen they can only read a page
        # of.
        page = Paginator(matches, MATCH_PAGE_SIZE).get_page(request.GET.get("page"))
        data_key = request_data_key(request)
        rows = [
            {
                "match": match,
                "reasons": describe_features(decrypt_match_features(match, data_key=data_key)),
                "proposed_type": proposed_transaction_type_label(match.match_type),
            }
            for match in page.object_list
        ]
        return render(
            request,
            "reconciliation/match_queue.html",
            {
                "rows": rows,
                "page": page,
                "selected_type": requested,
                "match_types": list(ReconciliationMatch.MatchType),
            },
        )


class MatchDetailView(LoginRequiredMixin, View):
    """One candidate, with both rows shown side by side for comparison."""

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        match = get_owned_object_or_404(ReconciliationMatch, request.user, pk=pk)
        data_key = request_data_key(request)
        candidates = [
            {
                "label": label,
                "observation": observation,
                "values": decrypt_observation(observation, user=request.user, data_key=data_key),
            }
            for label, observation in (
                ("Row A", match.left_observation),
                ("Row B", match.right_observation),
            )
        ]
        return render(
            request,
            "reconciliation/match_detail.html",
            {
                "match": match,
                "candidates": candidates,
                "reasons": describe_features(decrypt_match_features(match, data_key=data_key)),
                "proposed_type": proposed_transaction_type_label(match.match_type),
                "is_duplicate": (
                    match.match_type == ReconciliationMatch.MatchType.DUPLICATE_OBSERVATION
                ),
            },
        )


class MatchLinkView(LoginRequiredMixin, View):
    """Record a relationship the matcher missed but the user can see."""

    def get(self, request: HttpRequest) -> HttpResponse:
        return render(
            request,
            "reconciliation/match_link.html",
            {"form": ManualLinkForm(user=request.user, data_key=request_data_key(request))},
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        form = ManualLinkForm(request.POST, user=request.user, data_key=request_data_key(request))
        if not form.is_valid():
            return render(request, "reconciliation/match_link.html", {"form": form}, status=400)
        try:
            match = link_observations(
                user=request.user,
                left_observation_id=form.cleaned_data["left_observation"].pk,
                right_observation_id=form.cleaned_data["right_observation"].pk,
                match_type=form.cleaned_data["match_type"],
                data_key=request_data_key(request),
                key_version=_key_version(request),
            )
        except ApplicationError as error:
            messages.error(request, error.public_message)
            return render(request, "reconciliation/match_link.html", {"form": form}, status=400)
        messages.success(request, "The rows were linked. Confirm to apply the relationship.")
        return redirect("match-detail", pk=match.pk)


class MatchActionView(LoginRequiredMixin, View):
    """Confirm or dismiss one candidate."""

    def post(self, request: HttpRequest, pk: Any, action: str) -> HttpResponse:
        match = get_owned_object_or_404(ReconciliationMatch, request.user, pk=pk)
        if action not in {"confirm", "reject", "unlink"}:
            raise Http404
        try:
            if action == "unlink":
                unlink_match(
                    match.pk,
                    user=request.user,
                    data_key=request_data_key(request),
                    key_version=_key_version(request),
                )
                messages.success(request, "The match was unlinked and both rows can be reviewed.")
            elif action == "reject":
                reject_match(match.pk, user=request.user)
                messages.success(request, "The candidate was dismissed.")
            elif match.match_type == ReconciliationMatch.MatchType.DUPLICATE_OBSERVATION:
                winner_id = request.POST.get("winner")
                if not winner_id:
                    messages.error(request, "Choose which row to keep before merging.")
                    return redirect("match-detail", pk=match.pk)
                confirm_duplicate_match(match.pk, user=request.user, winner_id=winner_id)
                messages.success(request, "The duplicate was merged.")
            elif match.match_type == ReconciliationMatch.MatchType.INTERNAL_TRANSFER:
                confirm_internal_transfer(
                    match.pk,
                    user=request.user,
                    data_key=request_data_key(request),
                    key_version=_key_version(request),
                    post=True,
                )
                messages.success(request, "The transfer was recorded as one event.")
            elif match.match_type == ReconciliationMatch.MatchType.REFUND_MATCH:
                confirm_refund_match(
                    match.pk,
                    user=request.user,
                    data_key=request_data_key(request),
                    key_version=_key_version(request),
                    post=True,
                )
                messages.success(request, "The refund was applied to its purchase category.")
            elif match.match_type in EVENT_TYPES:
                confirm_shared_event(
                    match.pk,
                    user=request.user,
                    data_key=request_data_key(request),
                    key_version=_key_version(request),
                    search_key=request_search_key(request),
                )
                messages.success(request, "Both rows were recorded as one transaction.")
            else:
                confirm_match(match.pk, user=request.user)
                messages.success(request, "The match was confirmed.")
        except ApplicationError as error:
            messages.error(request, error.public_message)
            return redirect("match-detail", pk=match.pk)
        return redirect("match-queue")


@method_decorator(never_cache, name="dispatch")
class StatementListView(LoginRequiredMixin, View):
    """Each card statement against the purchases and payments recorded for it."""

    def get(self, request: HttpRequest) -> HttpResponse:
        data_key = request_data_key(request)
        rows = [
            {
                "summary": summary,
                "card": (
                    payment_instrument_label(
                        summary.statement.payment_instrument,
                        user=request.user,
                        data_key=data_key,
                    )
                    if summary.statement.payment_instrument
                    else ""
                ),
                "line_count": summary.statement.lines.count(),
            }
            for summary in summarize_statements(request.user, data_key=data_key)
        ]
        return render(request, "reconciliation/statement_list.html", {"rows": rows})
