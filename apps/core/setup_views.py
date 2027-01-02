"""Owner-scoped setup for the accounts, cards and categories used in review."""

from decimal import Decimal
from typing import Any

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from apps.categorization.models import Category
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.ledger.models import LedgerAccount

from .audit import record_audit_event
from .currencies import currency_choices
from .encrypted_values import encode_money
from .key_scope import request_data_key, request_search_key
from .names import name_index, named_choices
from .ownership import get_owned_object_or_404, selectable
from .searchable import institution_index
from .value_objects import Money


class AccountForm(forms.Form):
    name = forms.CharField(max_length=120)
    institution = forms.CharField(max_length=120)
    account_type = forms.ChoiceField(choices=FinancialAccount.AccountType.choices)
    currency = forms.CharField(max_length=3, initial="KRW")
    is_active = forms.BooleanField(initial=True, required=False)


class CardForm(forms.Form):
    name = forms.CharField(max_length=120)
    issuer = forms.CharField(
        max_length=120, help_text="For automatic matching use KB국민카드, 현대카드 or 삼성카드."
    )
    instrument_type = forms.ChoiceField(
        choices=PaymentInstrument.InstrumentType.choices, initial="credit_card"
    )
    last_four = forms.RegexField(r"^[0-9]{4}$", label="Last four digits")
    financial_account = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.none(),
        help_text="Use a credit-card liability for credit cards or a bank account for debit cards.",
    )
    settlement_account = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.none(), required=False
    )
    is_active = forms.BooleanField(initial=True, required=False)


class CategoryForm(forms.Form):
    monthly_budget = forms.DecimalField(
        required=False,
        min_value=Decimal("0.01"),
        max_digits=16,
        decimal_places=2,
        help_text="Optional monthly expense limit in the selected currency.",
    )
    budget_currency = forms.ChoiceField(required=False, choices=currency_choices(), initial="KRW")

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if data.get("monthly_budget"):
            if data.get("category_type") != "expense":
                raise ValidationError("Only expense categories can have a budget.")
            amount = Money.from_decimal(
                data["monthly_budget"], data.get("budget_currency") or "KRW"
            )
            if amount.decimal_amount != data["monthly_budget"]:
                raise ValidationError("Check the decimal places for this currency.")
        return data

    name = forms.CharField(max_length=120)
    category_type = forms.ChoiceField(choices=Category.CategoryType.choices)
    parent = forms.ModelChoiceField(queryset=Category.objects.none(), required=False)


def add_model_errors(form: forms.Form, error: ValidationError) -> None:
    """Put each model error beside the field that caused it.

    Encrypted columns are named after their form field plus a suffix, so the
    suffix is dropped. Anything with no field of its own stays at the top.
    """

    if not hasattr(error, "error_dict"):
        form.add_error(None, error)
        return
    for name, messages in error.message_dict.items():
        field = name.removesuffix("_encrypted")
        for message in messages:
            form.add_error(field if field in form.fields else None, message)


def rename_ledger_account(
    account: FinancialAccount, *, name: str, data_key: bytes, key_version: int
) -> None:
    """Keep the ledger's copy of an account name in step with a rename.

    Ledger accounts are found by name index as well as by account. Left behind,
    the old index would hand this account's ledger to the next account created
    under the old name.
    """

    for ledger_account in LedgerAccount.objects.filter(financial_account=account):
        if ledger_account.name_blind_index == account.name_blind_index:
            continue
        ledger_account.name_blind_index = account.name_blind_index
        ledger_account.encrypt_fields(
            {"name_encrypted": name}, key=data_key, key_version=key_version
        )
        ledger_account.save()


SETUP: dict[str, tuple[Any, Any, str]] = {
    "account": (FinancialAccount, AccountForm, "financial-account-list"),
    "card": (PaymentInstrument, CardForm, "instrument-list"),
    "category": (Category, CategoryForm, "category-list"),
}


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def setup(request: HttpRequest, kind: str, pk: Any = None) -> HttpResponse:
    model, form_type, back = SETUP[kind]
    user = request.user
    assert user.is_authenticated
    key = request_data_key(request)
    instance = get_owned_object_or_404(model, user, pk=pk) if pk else model(user=user)
    initial: dict[str, Any] = {}
    if pk:
        if kind == "category" and instance.monthly_budget_encrypted:
            budget = instance.read_money_field("monthly_budget_encrypted", key=key)
            initial.update(
                monthly_budget=budget.decimal_amount, budget_currency=budget.resolved_currency.code
            )
        for field in form_type.base_fields:
            if field in {"monthly_budget", "budget_currency"}:
                continue
            encrypted = f"{field}_encrypted"
            initial[field] = (
                instance.read_field(encrypted, key=key)
                if encrypted in model.encrypted_fields
                else getattr(instance, field)
            )
    form = named_choices(
        form_type(request.POST if request.method == "POST" else None, initial=initial), key
    )
    if kind == "card":
        for field in ("financial_account", "settlement_account"):
            form.fields[field].queryset = selectable(
                FinancialAccount, user, keep=getattr(instance, f"{field}_id")
            )
    if kind == "category":
        form.fields["parent"].queryset = Category.objects.filter(user=user).exclude(pk=instance.pk)
    if form.is_valid():
        search_key = request_search_key(request)
        secrets = {}
        for field, value in form.cleaned_data.items():
            encrypted = f"{field}_encrypted"
            if field == "budget_currency":
                continue
            if field == "monthly_budget":
                secrets[encrypted] = (
                    encode_money(
                        Money.from_decimal(value, form.cleaned_data.get("budget_currency") or "KRW")
                    )
                    if value
                    else ""
                )
            elif encrypted in model.encrypted_fields:
                secrets[encrypted] = value
            else:
                setattr(instance, field, value)
        instance.encrypt_fields(secrets, key=key, key_version=user.encryption_key_version)
        instance.name_blind_index = name_index(model, form.cleaned_data["name"], user, search_key)
        if kind == "account":
            instance.institution_blind_index = institution_index(
                form.cleaned_data["institution"], user_id=user.pk, key=search_key
            )
        try:
            with transaction.atomic():
                duplicates = model.objects.filter(
                    user=user, name_blind_index=instance.name_blind_index
                ).exclude(pk=instance.pk)
                if kind == "category":
                    duplicates = duplicates.filter(parent=instance.parent)
                if duplicates.exists():
                    raise ValidationError({"name": "This name is already in use."})
                instance.full_clean(
                    exclude=["opening_balance_encrypted"] if kind == "account" else []
                )
                if pk and kind == "account":
                    for card in instance.payment_instruments.all():
                        card.financial_account = instance
                        card.clean()
                instance.save()
                if kind == "account":
                    rename_ledger_account(
                        instance,
                        name=form.cleaned_data["name"],
                        data_key=key,
                        key_version=user.encryption_key_version,
                    )
                if kind == "card":
                    record_audit_event(
                        user=user,
                        event_type="payment_instrument_changed",
                        obj=instance,
                        metadata={
                            "financial_account_id": str(instance.financial_account_id),
                            "is_active": instance.is_active,
                        },
                    )
                return redirect(back)
        except ValidationError as error:
            add_model_errors(form, error)
        except IntegrityError:
            form.add_error("name", "This name is already in use.")
    return render(
        request, "setup.html", {"form": form, "kind": kind, "back": back, "editing": bool(pk)}
    )
