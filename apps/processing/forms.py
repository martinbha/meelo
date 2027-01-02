from __future__ import annotations

from typing import Any

from django import forms

from apps.core.errors import ApplicationError, public_error_message

from .models import SourceDocument
from .overrides import institution_choices
from .validation import validate_uploaded_file


class ScreenshotInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class ScreenshotsField(forms.FileField):
    widget = ScreenshotInput

    def clean(self, data: Any, initial: Any = None) -> list[Any]:
        files = data if isinstance(data, list) else [data]
        if not files:
            raise forms.ValidationError("Choose a screenshot.")
        return [forms.FileField.clean(self, file, initial) for file in files]


class ScreenshotUploadForm(forms.Form):
    screenshot = ScreenshotsField(label="Screenshots", allow_empty_file=False)
    statement_month = forms.DateField(
        required=False,
        input_formats=["%Y-%m"],
        widget=forms.DateInput(format="%Y-%m", attrs={"type": "month"}),
        help_text="Optional. Use the billing month for historical screenshots with partial dates.",
    )
    retention_policy = forms.ChoiceField(
        choices=SourceDocument.RetentionPolicy.choices,
        initial=SourceDocument.RetentionPolicy.IMMEDIATE,
        label="Keep the original",
        help_text="Originals are stored encrypted. Without a fixed period, one is deleted once "
        "every row is reviewed, or after 30 days.",
    )

    def clean_screenshot(self) -> Any:
        uploaded = self.cleaned_data["screenshot"]
        try:
            for file in uploaded:
                validate_uploaded_file(file)
        except ApplicationError as exc:
            raise forms.ValidationError(exc.public_message) from exc
        except Exception as exc:
            raise forms.ValidationError(public_error_message("UNKNOWN_ERROR")) from exc
        return uploaded


class DocumentOverrideForm(forms.Form):
    """What a reviewer says a screenshot is, when detection got it wrong.

    Both fields are optional and both are submitted together: the form posts
    the whole override, so leaving a field empty clears it. A form that could
    only add would leave a reviewer no way back to automatic detection.
    """

    source_type = forms.ChoiceField(
        required=False,
        label="Screenshot type",
        choices=[("", "Detect automatically"), *SourceDocument.SourceType.choices],
    )
    institution = forms.ChoiceField(
        required=False,
        label="Institution",
        # Read from the parser registry at construction time rather than at
        # import time, so a newly registered parser appears without a restart
        # and a removed one cannot be offered.
        choices=[],
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["institution"].choices = [  # type: ignore[attr-defined]
            ("", "Detect automatically"),
            *institution_choices(),
        ]
