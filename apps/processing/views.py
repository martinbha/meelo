from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.views.generic import FormView, View

from apps.core.errors import ApplicationError, definition_for
from apps.core.key_scope import request_data_key
from apps.core.ownership import get_owned_object_or_404, owned_queryset
from apps.reconciliation.near_duplicates import near_duplicates_of

from .forms import ScreenshotUploadForm
from .models import SourceDocument
from .retention import delete_document
from .upload_services import create_uploaded_document


def _filename(request: HttpRequest, document: SourceDocument) -> str:
    """The name the person gave this file, opened only for them."""

    return str(document.read_field("original_filename_encrypted", key=request_data_key(request)))


class UploadListView(LoginRequiredMixin, View):
    def get(self, request: HttpRequest) -> HttpResponse:
        rows = [
            {"document": document, "filename": _filename(request, document)}
            for document in owned_queryset(SourceDocument, request.user)
        ]
        return render(
            request,
            "processing/upload_list.html",
            {"rows": rows},
        )


class UploadCreateView(LoginRequiredMixin, FormView):  # type: ignore[type-arg]
    template_name = "processing/upload_form.html"
    form_class = ScreenshotUploadForm
    success_url = reverse_lazy("upload-list")

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["files"] = self.request.FILES
        return kwargs

    def form_valid(self, form: ScreenshotUploadForm) -> HttpResponse:
        queued = restored = 0
        for index, file in enumerate(form.cleaned_data["screenshot"], 1):
            try:
                document = create_uploaded_document(
                    user=self.request.user,
                    uploaded_file=file,
                    retention_policy=form.cleaned_data["retention_policy"],
                    statement_month=form.cleaned_data["statement_month"],
                    data_key=request_data_key(self.request),
                )
                if document.processing_status == SourceDocument.Status.QUEUED:
                    queued += 1
                else:
                    restored += 1
            except ApplicationError as exc:
                form.add_error("screenshot", f"File {index} — {exc.public_message}")
        if queued:
            messages.success(self.request, f"{queued} screenshot(s) queued for processing.")
        if restored:
            messages.success(
                self.request,
                f"{restored} original screenshot(s) restored. Rows already read are unchanged; "
                "open the review page to read one again.",
            )
        if form.errors:
            return self.form_invalid(form)
        return super().form_valid(form)


class UploadDetailView(LoginRequiredMixin, View):
    def get(self, request: HttpRequest, pk: object) -> HttpResponse:
        document = get_owned_object_or_404(SourceDocument, request.user, pk=pk)
        return render(
            request,
            "processing/upload_detail.html",
            {
                "document": document,
                "filename": _filename(request, document),
                "near_duplicates": near_duplicates_of(document),
                "error_definition": definition_for(document.error_code),
            },
        )


class UploadDeleteView(LoginRequiredMixin, View):
    def post(self, request: HttpRequest, pk: object) -> HttpResponse:
        document = get_owned_object_or_404(SourceDocument, request.user, pk=pk)
        delete_document(document.pk, user=request.user)
        messages.success(request, "The screenshot was deleted.")
        return redirect("upload-list")
