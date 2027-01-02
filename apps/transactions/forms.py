from __future__ import annotations

from copy import copy
from decimal import Decimal, InvalidOperation
from typing import Any

from django import forms
from django.core.exceptions import NON_FIELD_ERRORS

from apps.categorization.models import Category
from apps.core.blind_index import SearchKey
from apps.core.crypto import InvalidCiphertextError, is_encrypted_value
from apps.core.currencies import UnknownCurrencyError, definition_for, normalize_code
from apps.core.encrypted_values import MalformedPayloadError
from apps.core.form_fields import ReadableModelChoiceField
from apps.core.ownership import selectable
from apps.core.selection_labels import (
    category_label,
    financial_account_label,
    payment_instrument_label,
)
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument

from .models import CanonicalTransaction
from .money import read_money
from .services import create_manual_transaction, update_manual_transaction


class ManualTransactionForm(forms.Form):
    UNREADABLE_SOURCE_MESSAGE = (
        "One or more saved values could not be read. This transaction was not changed. "
        "Follow the transaction recovery instructions before editing it."
    )

    occurred_at = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    amount = forms.DecimalField(
        min_value=Decimal("0"),
        max_digits=18,
        # The currency is another form field. Validate its exponent in clean()
        # without reserving decimal places and reducing the whole-digit limit.
        decimal_places=None,
        help_text="Enter the amount in the selected currency's units.",
        widget=forms.NumberInput(attrs={"step": "any"}),
    )
    currency = forms.CharField(max_length=3, initial="KRW")
    transaction_type = forms.ChoiceField(choices=CanonicalTransaction.TransactionType.choices)
    financial_account = ReadableModelChoiceField(queryset=FinancialAccount.objects.none())
    payment_instrument = ReadableModelChoiceField(
        queryset=PaymentInstrument.objects.none(), required=False
    )
    transfer_account = ReadableModelChoiceField(
        queryset=FinancialAccount.objects.none(),
        required=False,
        label="Other account",
        help_text="For transfers, cash withdrawals, and card or loan payments: the other "
        "account of yours that is involved.",
    )
    category = ReadableModelChoiceField(queryset=Category.objects.none(), required=False)
    merchant = forms.CharField(max_length=500, required=False)
    counterparty = forms.CharField(max_length=500, required=False)
    notes = forms.CharField(widget=forms.Textarea, required=False)

    def __init__(
        self,
        *,
        user: Any,
        data_key: bytes | None = None,
        instance: CanonicalTransaction | None = None,
        **kwargs: Any,
    ) -> None:
        self.user = user
        self.data_key = data_key
        self.instance = instance
        self._source_values_unreadable = False
        super().__init__(**kwargs)
        # A draft keeps the account and card it was saved with even after they are
        # deactivated; only new choices are limited to active ones.
        self.fields["financial_account"].queryset = selectable(  # type: ignore[attr-defined]
            FinancialAccount, user, keep=instance.financial_account_id if instance else None
        )
        self.fields["transfer_account"].queryset = selectable(  # type: ignore[attr-defined]
            FinancialAccount, user, keep=instance.transfer_account_id if instance else None
        )
        self.fields["payment_instrument"].queryset = selectable(  # type: ignore[attr-defined]
            PaymentInstrument, user, keep=instance.payment_instrument_id if instance else None
        )
        self.fields["category"].queryset = selectable(  # type: ignore[attr-defined]
            Category, user, keep=instance.category_id if instance else None
        )
        if data_key is not None:
            for field in ("financial_account", "transfer_account"):
                self.fields[field].set_label_builder(  # type: ignore[attr-defined]
                    lambda account: financial_account_label(account, user=user, data_key=data_key)
                )
            self.fields["payment_instrument"].set_label_builder(  # type: ignore[attr-defined]
                lambda instrument: payment_instrument_label(
                    instrument, user=user, data_key=data_key
                )
            )
            self.fields["category"].set_label_builder(  # type: ignore[attr-defined]
                lambda category: category_label(category, user=user, data_key=data_key)
            )
        try:
            initial = self._read_initial_values(instance) if instance is not None else None
        except (ValueError, MalformedPayloadError):
            # Never put an envelope or an unreadable value into a form field.
            # The non-field error also blocks a bound POST from saving blanks
            # over the original data.
            self._source_values_unreadable = True
        else:
            if instance is not None and not self.is_bound and initial is not None:
                self.initial.update(initial)

    def _read_initial_values(self, instance: CanonicalTransaction) -> dict[str, Any]:
        amount = read_money(instance, "amount_encrypted", data_key=self.data_key)
        merchant = self._read_editable_text(instance, "merchant_encrypted")
        counterparty = self._read_editable_text(instance, "counterparty_encrypted")
        notes = self._read_editable_text(instance, "notes_encrypted")
        return {
            "occurred_at": instance.occurred_at,
            "amount": amount.decimal_amount,
            "currency": str(amount.resolved_currency),
            "transaction_type": instance.transaction_type,
            "financial_account": instance.financial_account_id,
            "payment_instrument": instance.payment_instrument_id,
            "transfer_account": instance.transfer_account_id,
            "category": instance.category_id,
            "merchant": merchant,
            "counterparty": counterparty,
            "notes": notes,
        }

    def _read_editable_text(self, instance: CanonicalTransaction, field: str) -> str:
        value = instance.read_field(field, key=self.data_key)
        if is_encrypted_value(value):
            # A prefix alone is not proof: ordinary user text can start with
            # "v1.". Check whether the string authenticates as another value
            # for this exact field/record. A genuine historical nested
            # envelope is blocked, never displayed or automatically rewritten.
            probe = copy(instance)
            setattr(probe, field, value)
            try:
                probe.read_field(field, key=self.data_key)
            except InvalidCiphertextError:
                return value
            raise ValueError("A saved transaction value needs explicit recovery.")
        return value

    def clean_currency(self) -> str:
        currency = normalize_code(self.cleaned_data["currency"])
        try:
            definition_for(currency)
        except UnknownCurrencyError as exc:
            raise forms.ValidationError(str(exc)) from exc
        return currency

    def clean(self) -> dict[str, Any] | None:
        cleaned = super().clean()
        if cleaned is None:
            return cleaned
        account = cleaned.get("financial_account")
        instrument = cleaned.get("payment_instrument")
        if account and instrument and instrument.financial_account_id != account.pk:
            self.add_error(
                "payment_instrument",
                "This card posts to a different account. Choose the account it is linked to, "
                "or a card linked to this account.",
            )
        if account and cleaned.get("transfer_account") == account:
            self.add_error("transfer_account", "Choose a different account from the one above.")
        amount = cleaned.get("amount")
        currency = cleaned.get("currency")
        if amount is None or currency is None:
            return cleaned

        exponent = definition_for(currency).minor_unit_exponent
        quantum = Decimal(1).scaleb(-exponent)
        try:
            representable = amount.quantize(quantum)
        except InvalidOperation:
            self.add_error("amount", "Enter a valid amount for this currency.")
            return cleaned

        if amount != representable:
            decimal_label = "decimal places" if exponent != 1 else "decimal place"
            self.add_error(
                "amount",
                f"{currency} supports at most {exponent} {decimal_label}.",
            )
            return cleaned
        if representable <= 0:
            self.add_error("amount", "Amount must be greater than zero.")
            return cleaned

        cleaned["amount_minor"] = int(representable.scaleb(exponent))
        return cleaned

    def full_clean(self) -> None:
        super().full_clean()
        if self._source_values_unreadable:
            errors = self.errors.setdefault(NON_FIELD_ERRORS, self.error_class())
            if self.UNREADABLE_SOURCE_MESSAGE not in errors:
                errors.append(self.UNREADABLE_SOURCE_MESSAGE)

    def save(
        self,
        *,
        data_key: bytes | None = None,
        blind_index_key: SearchKey | bytes | None = None,
        key_version: int = 1,
    ) -> CanonicalTransaction:
        """Persist the entry, encrypting its values when a key is supplied.

        The view always supplies one. The parameter is optional so a test can
        exercise the form without a key store behind it.
        """

        if not self.is_valid():
            raise ValueError("Call is_valid() before save().")
        data = self.cleaned_data
        kwargs = {
            "user": self.user,
            "occurred_at": data["occurred_at"],
            "amount_minor": data["amount_minor"],
            "currency": data["currency"],
            "transaction_type": data["transaction_type"],
            "financial_account": data["financial_account"],
            "payment_instrument": data.get("payment_instrument"),
            "transfer_account": data.get("transfer_account"),
            "category": data.get("category"),
            "merchant": data.get("merchant", ""),
            "counterparty": data.get("counterparty", ""),
            "notes": data.get("notes", ""),
        }
        if self.instance is None:
            return create_manual_transaction(
                **kwargs,
                data_key=data_key,
                blind_index_key=blind_index_key,
                key_version=key_version,
            )
        return update_manual_transaction(
            self.instance.pk,
            **kwargs,
            data_key=data_key,
            blind_index_key=blind_index_key,
            key_version=key_version,
        )


class TransactionCorrectionForm(forms.Form):
    """What may still change once a transaction is posted: when it happened."""

    occurred_at = forms.DateField(
        label="Date", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})
    )
    posted_at = forms.DateField(
        label="Posted",
        required=False,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    reason = forms.CharField(
        max_length=200, help_text="Kept with the transaction's notes, encrypted."
    )

    def clean(self) -> dict[str, Any] | None:
        cleaned = super().clean()
        if cleaned is None:
            return cleaned
        occurred, posted = cleaned.get("occurred_at"), cleaned.get("posted_at")
        if occurred and posted and posted < occurred:
            self.add_error("posted_at", "This cannot be before the date it happened.")
        return cleaned
