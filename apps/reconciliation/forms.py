"""Forms for linking two rows by hand.

The matcher misses relationships a person can see at a glance — a refund whose
merchant OCR'd badly, a transfer the bank dated a week late. This form is how
that judgement gets recorded, and its querysets are scoped to the requesting
user so a crafted post cannot reach across accounts.
"""

from __future__ import annotations

from typing import Any

from django import forms

from apps.core.form_fields import ReadableModelChoiceField
from apps.core.ownership import owned_queryset
from apps.core.value_objects import Money
from apps.observations.models import ImportedObservation
from apps.observations.selection_labels import observation_label

from .models import ReconciliationMatch


class ManualLinkForm(forms.Form):
    """Two observations the user says belong together, and how."""

    left_observation = ReadableModelChoiceField(
        queryset=ImportedObservation.objects.none(), label="First row"
    )
    right_observation = ReadableModelChoiceField(
        queryset=ImportedObservation.objects.none(), label="Second row"
    )
    match_type = forms.ChoiceField(
        # Statements are compared with purchases on their own page; no row is one.
        choices=[
            choice
            for choice in ReconciliationMatch.MatchType.choices
            if choice[0] != ReconciliationMatch.MatchType.STATEMENT_MEMBERSHIP
        ],
        label="Relationship",
    )

    def __init__(self, *args: Any, user: Any, data_key: bytes | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Rejected and merged rows are excluded: a row already folded into
        # another cannot take part in a second relationship, and one the user
        # discarded is not a candidate for anything.
        linkable = (
            owned_queryset(ImportedObservation, user)
            .exclude(review_status__in=ImportedObservation.RESOLVED_STATUSES)
            .order_by("-occurred_at", "row_index", "pk")
        )
        self.fields["left_observation"].queryset = linkable  # type: ignore[attr-defined]
        self.fields["right_observation"].queryset = linkable  # type: ignore[attr-defined]
        if data_key is not None:
            self.fields["left_observation"].set_label_builder(  # type: ignore[attr-defined]
                lambda observation: observation_label(observation, user=user, data_key=data_key)
            )
            self.fields["right_observation"].set_label_builder(  # type: ignore[attr-defined]
                lambda observation: observation_label(observation, user=user, data_key=data_key)
            )

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        left = cleaned.get("left_observation")
        right = cleaned.get("right_observation")
        if left is not None and right is not None and left.pk == right.pk:
            raise forms.ValidationError("A link needs two different rows.")
        return cleaned


class InstallmentPlanForm(forms.Form):
    """How many months a purchase was split over."""

    months = forms.IntegerField(min_value=2, max_value=60, label="Number of months")


class InstallmentPaymentForm(forms.Form):
    """A recorded card payment, and how much of it went towards one plan."""

    payment = forms.ChoiceField(label="Card payment")
    amount = forms.DecimalField(
        max_digits=18,
        help_text="Enter everything that is left to record an early payoff.",
        widget=forms.NumberInput(attrs={"step": "any"}),
    )

    def __init__(self, *args: Any, payments: Any, currency: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.currency = currency
        self.fields["payment"].choices = [  # type: ignore[attr-defined]
            (str(item.pk), f"{item.occurred_at} · {left.format()} available")
            for item, left in payments
        ]

    def clean_amount(self) -> Money:
        entered = self.cleaned_data["amount"]
        amount = Money.from_decimal(entered, self.currency)
        if amount.decimal_amount != entered or amount.amount_minor <= 0:
            raise forms.ValidationError("Enter a valid amount in the purchase currency.")
        return amount


class InstallmentCancelForm(forms.Form):
    """When the rest was cancelled, or the refund that already says so."""

    refund = forms.ChoiceField(required=False, label="Refund already recorded")
    occurred_at = forms.DateField(
        label="Cancelled on",
        widget=forms.DateInput(attrs={"type": "date"}),
        help_text="Used only when a new refund is recorded.",
    )

    def __init__(self, *args: Any, refunds: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["refund"].choices = [  # type: ignore[attr-defined]
            ("", "None. Record the unpaid part as a refund"),
            *(
                (str(item.pk), f"{item.occurred_at} · {amount.format()}")
                for item, amount in refunds
            ),
        ]
