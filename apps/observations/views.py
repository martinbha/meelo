"""The review interface: the screenshot on one side, the parsed rows on the other.

Every view here is owner-scoped. The screenshot itself is served through
:class:`DocumentImageView` rather than from a public media directory, because a
bank statement image must never be reachable by anyone who guesses a URL.
"""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.generic import View

from apps.core.encrypted_values import MalformedPayloadError, decode_json
from apps.core.errors import ApplicationError
from apps.core.key_scope import request_data_key, request_search_key
from apps.core.ownership import get_owned_object_or_404, owned_queryset
from apps.core.selection_labels import (
    category_label,
    financial_account_label,
    payment_instrument_label,
)
from apps.ledger.confirmation import posting_problem
from apps.processing.forms import DocumentOverrideForm
from apps.processing.models import SourceDocument
from apps.processing.overrides import set_document_overrides
from apps.processing.sources import (
    SourceUnavailableError,
    read_source,
    source_available,
)
from apps.processing.storage import ALLOWED_UPLOAD_TYPES

# The view layer is the only place the two apps meet. Reconciliation
# depends on observations' services, never on this module, so importing it
# here composes the two without creating a cycle.
from apps.reconciliation.near_duplicates import near_duplicates_of
from apps.reconciliation.services import queue_match_ids
from apps.transactions.models import CanonicalTransaction

from .forms import MergeForm, ObservationCorrectionForm, ReviewActionForm
from .models import ImportedObservation
from .overlap import possible_repeat
from .queue import QueueFilter, review_queue
from .reprocessing import latest_run, request_reprocess
from .review import (
    accept_observation,
    correct_observation,
    decrypt_observation,
    merge_observations,
    reject_observation,
)
from .risk import confidence_level


def _positive_int(value: str | None, *, default: int) -> int:
    """Read a query-string integer, falling back rather than erroring."""

    try:
        parsed = int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _key_version(request: HttpRequest) -> int:
    return int(getattr(request.user, "encryption_key_version", 1))


class ReviewQueueView(LoginRequiredMixin, View):
    """The prioritized list of everything still awaiting a decision."""

    def get(self, request: HttpRequest) -> HttpResponse:
        raw_filters = request.GET.getlist("filter")
        known = {name.value for name in QueueFilter}
        selected = [name for name in raw_filters if name in known]
        page = review_queue(
            request.user,
            filters=selected,
            # Reconciliation candidates are injected here rather than queried
            # inside the queue, so the observations app never has to import the
            # reconciliation app that already depends on it.
            match_ids=queue_match_ids(request.user),
            page_number=_positive_int(request.GET.get("page"), default=1),
            page_size=_positive_int(request.GET.get("page_size"), default=25),
        )
        # Templates cannot index a dict by a variable key, so the per-filter
        # counts are resolved here rather than in the page.
        options = [
            {
                "value": name.value,
                "label": name.value.replace("_", " "),
                "count": page.counts.get(name.value, 0),
                "selected": name.value in selected,
            }
            for name in QueueFilter
        ]
        return render(
            request,
            "observations/review_queue.html",
            {"page": page, "selected_filters": selected, "filter_options": options},
        )


class ObservationReviewView(LoginRequiredMixin, View):
    """One document side by side with the rows parsed from it."""

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        document = get_owned_object_or_404(SourceDocument, request.user, pk=pk)
        data_key = request_data_key(request)
        rows = []
        for observation in (
            owned_queryset(ImportedObservation, request.user)
            .filter(source_document=document)
            .select_related("financial_account_guess", "payment_instrument_guess", "category_guess")
            .order_by("row_index", "created_at")
        ):
            decrypted = decrypt_observation(observation, user=request.user, data_key=data_key)
            rows.append(
                {
                    "observation": observation,
                    "values": decrypted,
                    "confidence_level": confidence_level(observation.overall_confidence),
                    "repeat": possible_repeat(observation, decrypted.amount, data_key),
                    "region": _region(decrypted.source_region),
                    "financial_account_label": (
                        financial_account_label(
                            observation.financial_account_guess,
                            user=request.user,
                            data_key=data_key,
                        )
                        if observation.financial_account_guess_id
                        else None
                    ),
                    "payment_instrument_label": (
                        payment_instrument_label(
                            observation.payment_instrument_guess,
                            user=request.user,
                            data_key=data_key,
                        )
                        if observation.payment_instrument_guess_id
                        else None
                    ),
                    "category_label": (
                        category_label(
                            observation.category_guess,
                            user=request.user,
                            data_key=data_key,
                        )
                        if observation.category_guess_id
                        else None
                    ),
                    "form": ObservationCorrectionForm(
                        user=request.user,
                        data_key=data_key,
                        initial={
                            "occurred_at": observation.occurred_at,
                            "posted_at": observation.posted_at,
                            "merchant": decrypted.merchant,
                            "amount_minor": decrypted.amount_minor,
                            "currency": observation.currency,
                            "direction": observation.direction,
                            "transaction_type_guess": observation.transaction_type_guess,
                            "installment_months": observation.installment_months,
                            "financial_account_guess": observation.financial_account_guess_id,
                            "payment_instrument_guess": observation.payment_instrument_guess_id,
                            "category_guess": observation.category_guess_id,
                        },
                    ),
                }
            )
        return render(
            request,
            "observations/review_detail.html",
            {
                "document": document,
                "rows": rows,
                "latest_run": latest_run(document),
                "action_form": ReviewActionForm(user=request.user, data_key=data_key),
                "override_form": DocumentOverrideForm(
                    initial={
                        "source_type": document.source_type_override,
                        "institution": document.institution_override,
                    }
                ),
                "has_image": source_available(document),
                "near_duplicates": near_duplicates_of(document),
            },
        )


def _region(payload: str) -> dict[str, int] | None:
    """Decode a stored source region into the box the template highlights.

    A malformed region is not an error worth showing anybody. The row is still
    reviewable — it just cannot be pointed at on the screenshot — so this
    returns nothing rather than raising and taking the page with it.
    """

    if not payload:
        return None
    try:
        region = decode_json(payload, expected=dict)
        box = {key: int(region[key]) for key in ("left", "top", "right", "bottom")}
        return {
            **box,
            "width": max(box["right"] - box["left"], 0),
            "height": max(box["bottom"] - box["top"], 0),
        }
    except (MalformedPayloadError, KeyError, TypeError, ValueError):
        return None


class DocumentImageView(LoginRequiredMixin, View):
    """Serve a retained screenshot to its owner and to nobody else."""

    def get(self, request: HttpRequest, pk: Any) -> HttpResponse:
        document = get_owned_object_or_404(SourceDocument, request.user, pk=pk)
        if document.mime_type not in ALLOWED_UPLOAD_TYPES:
            raise Http404
        try:
            image = read_source(document, data_key=request_data_key(request))
        except SourceUnavailableError as exc:
            raise Http404 from exc
        response = HttpResponse(image, content_type=document.mime_type)
        # The original is private user data: never cached by a shared proxy.
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class ObservationActionView(LoginRequiredMixin, View):
    """Apply one reviewer decision to one observation."""

    def post(self, request: HttpRequest, pk: Any, action: str) -> HttpResponse:
        observation = get_owned_object_or_404(ImportedObservation, request.user, pk=pk)
        handler = {
            "correct": self._correct,
            "accept": self._accept,
            "reject": self._reject,
            "merge": self._merge,
        }.get(action)
        if handler is None:
            raise Http404
        try:
            handler(request, observation)
        except ApplicationError as error:
            messages.error(request, error.public_message)
        return redirect("observation-review", pk=observation.source_document_id)

    def _correct(self, request: HttpRequest, observation: ImportedObservation) -> None:
        form = ObservationCorrectionForm(
            request.POST,
            user=request.user,
            # The row's current mapping stays valid even if it was deactivated since.
            initial={
                "financial_account_guess": observation.financial_account_guess_id,
                "payment_instrument_guess": observation.payment_instrument_guess_id,
                "category_guess": observation.category_guess_id,
            },
        )
        if not form.is_valid():
            messages.error(request, "The correction could not be saved; check the fields.")
            return
        corrections = form.corrections()
        if not corrections:
            messages.info(request, "Nothing was changed.")
            return
        correct_observation(
            observation.pk,
            user=request.user,
            data_key=request_data_key(request),
            key_version=_key_version(request),
            corrections=corrections,
            search_key=request_search_key(request) if "merchant" in corrections else None,
        )
        messages.success(request, "The correction was saved.")

    def _accept(self, request: HttpRequest, observation: ImportedObservation) -> None:
        form = ReviewActionForm(request.POST, user=request.user)
        if not form.is_valid():
            messages.error(request, "The acceptance could not be processed.")
            return
        canonical = accept_observation(
            observation.pk,
            user=request.user,
            data_key=request_data_key(request),
            key_version=_key_version(request),
            financial_account=form.cleaned_data.get("financial_account"),
            transaction_type=form.cleaned_data.get("transaction_type") or None,
            confirmed=bool(form.cleaned_data.get("confirmed")),
            allow_repeat=request.POST.get("allow_repeat") == "1",
            search_key=request_search_key(request),
            post=True,
        )
        problem = posting_problem(canonical)
        if canonical.status == CanonicalTransaction.Status.DRAFT and problem:
            messages.warning(request, f"Saved as a draft, so no balance includes it yet. {problem}")
        else:
            messages.success(request, "The transaction was recorded.")

    def _reject(self, request: HttpRequest, observation: ImportedObservation) -> None:
        reject_observation(observation.pk, user=request.user, reason=request.POST.get("reason", ""))
        messages.success(request, "The row was rejected and will not be reported.")

    def _merge(self, request: HttpRequest, observation: ImportedObservation) -> None:
        form = MergeForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Select at least one duplicate to merge.")
            return
        merge_observations(
            user=request.user,
            winner_id=observation.pk,
            duplicate_ids=form.cleaned_data["duplicate_ids"],
        )
        messages.success(request, "The duplicates were merged.")


class DocumentOverrideView(LoginRequiredMixin, View):
    """Record what a reviewer says this screenshot is.

    Saving an override does not itself re-run anything. The reviewer is told to
    ask for another pass, because reprocessing costs a minute of OCR and a
    reviewer correcting the type and the institution in turn should not pay for
    it twice.
    """

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        document = get_owned_object_or_404(SourceDocument, request.user, pk=pk)
        form = DocumentOverrideForm(request.POST)
        if not form.is_valid():
            messages.error(request, "That is not a screenshot type this system recognises.")
            return redirect("observation-review", pk=document.pk)
        try:
            change = set_document_overrides(
                document.pk,
                user=request.user,
                source_type=form.cleaned_data["source_type"],
                institution=form.cleaned_data["institution"],
            )
        except ApplicationError as error:
            messages.error(request, error.public_message)
            return redirect("observation-review", pk=document.pk)
        if not change.changed:
            messages.info(request, "That is already how this screenshot is being read.")
        elif change.cleared:
            messages.success(
                request, "Detection restored. Re-run OCR to read the screenshot again."
            )
        else:
            messages.success(request, "Saved. Re-run OCR to read the screenshot again.")
        return redirect("observation-review", pk=document.pk)


class DocumentReprocessView(LoginRequiredMixin, View):
    """Ask for another OCR pass over a badly read screenshot."""

    def post(self, request: HttpRequest, pk: Any) -> HttpResponse:
        document = get_owned_object_or_404(SourceDocument, request.user, pk=pk)
        try:
            request_reprocess(document.pk, user=request.user, data_key=request_data_key(request))
        except ApplicationError as error:
            messages.error(request, error.public_message)
        else:
            messages.success(request, "The screenshot was queued for another pass.")
        return redirect("observation-review", pk=document.pk)
