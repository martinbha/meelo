"""Owner-scoped setup for the accounts, cards and categories used in review."""

from copy import copy
from decimal import Decimal
from typing import Any

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from apps.categorization.models import Category
from apps.financial_accounts.models import FinancialAccount
from apps.financial_accounts.opening_balances import (
    correct_opening_balance,
    stored_opening_balance,
)
from apps.instruments.models import PaymentInstrument
from apps.ledger.chart import FINANCIAL_ACCOUNT_LEDGER_TYPES
from apps.ledger.models import LedgerAccount

from .audit import record_audit_event
from .blind_index import SearchKey
from .currencies import currency_choices
from .encrypted_values import encode_money
from .key_scope import request_data_key, request_search_key
from .names import name_index, named_choices
from .ownership import get_owned_object_or_404, selectable
from .searchable import identifier_index, institution_index
from .value_objects import Money


def check_decimal_places(form: forms.Form, field: str, currency: str | None) -> None:
    """Refuse an amount its currency cannot hold, rather than rounding it."""

    amount = form.cleaned_data.get(field)
    if amount is None or not currency:
        return
    if Money.from_decimal(amount, currency).decimal_amount != amount:
        form.add_error(field, "Check the decimal places for this currency.")


class AccountForm(forms.Form):
    name = forms.CharField(max_length=120)
    institution = forms.CharField(max_length=120)
    account_type = forms.ChoiceField(choices=FinancialAccount.AccountType.choices)
    currency = forms.ChoiceField(choices=currency_choices(), initial="KRW")
    identifier_last_four = forms.RegexField(
        r"^[0-9]{4}$",
        required=False,
        label="Last four digits",
        help_text="Optional. Helps tell apart accounts at the same bank.",
    )
    opening_balance = forms.DecimalField(
        required=False,
        max_digits=18,
        help_text="What the account held, or what was owed on it, before your first recorded "
        "transaction. Changing it later posts the difference.",
        widget=forms.NumberInput(attrs={"step": "any"}),
    )
    is_active = forms.BooleanField(
        initial=True,
        required=False,
        label="Active",
        help_text="Untick to hide this account from new entries. Its history stays.",
    )

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        check_decimal_places(self, "opening_balance", data.get("currency"))
        return data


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
        required=False,
        help_text="Use a credit-card liability for credit cards or a bank account for debit cards.",
    )
    new_liability_name = forms.CharField(
        max_length=120,
        required=False,
        label="Or create a liability account named",
        help_text="Credit cards only. Uses the card issuer as its institution.",
    )
    settlement_account = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.none(), required=False
    )
    is_active = forms.BooleanField(
        initial=True,
        required=False,
        label="Active",
        help_text="Untick to hide this card from new entries. Its history stays.",
    )

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if "financial_account" in self.errors:
            return data
        account, new_name = data.get("financial_account"), data.get("new_liability_name")
        if account and new_name:
            self.add_error("new_liability_name", "Choose an account or name a new one, not both.")
        elif new_name and data.get("instrument_type") != "credit_card":
            self.add_error("new_liability_name", "Only a credit card has a liability account.")
        elif not account and not new_name:
            self.add_error("financial_account", "Choose the account this card posts to.")
        return data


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
            check_decimal_places(self, "monthly_budget", data.get("budget_currency") or "KRW")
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


def check_account_change(account: FinancialAccount, data: dict[str, Any]) -> None:
    """Refuse changes that would make the account's existing history wrong."""

    errors = {}
    if account.currency != data["currency"] and account.canonical_transactions.exists():
        errors["currency"] = "This account has transactions in its current currency."
    kinds = FINANCIAL_ACCOUNT_LEDGER_TYPES
    if (
        kinds[account.account_type] != kinds[data["account_type"]]
        and LedgerAccount.objects.filter(financial_account=account).exists()
    ):
        errors["account_type"] = (
            "Posted balances depend on whether this account holds money or owes it."
        )
    if errors:
        raise ValidationError(errors)


def save_opening_balance(
    account: FinancialAccount, form: AccountForm, *, user: Any, data_key: bytes
) -> None:
    """Post the opening balance, or the difference when it was corrected."""

    entered = form.cleaned_data["opening_balance"]
    recorded = stored_opening_balance(account, data_key=data_key)
    if entered is None and recorded is None:
        return
    correct_opening_balance(
        account,
        user=user,
        corrected=Money.from_decimal(entered or 0, account.currency),
        reason="account_settings",
        occurred_at=timezone.localdate(account.created_at),
        account_name=form.cleaned_data["name"],
        data_key=data_key,
        key_version=user.encryption_key_version,
    )


def create_liability_account(
    form: CardForm, *, user: Any, data_key: bytes, search_key: SearchKey | bytes
) -> FinancialAccount:
    """The account a new credit card owes against, made while adding the card."""

    name, issuer = form.cleaned_data["new_liability_name"], form.cleaned_data["issuer"]
    settlement = form.cleaned_data.get("settlement_account")
    account = FinancialAccount(
        user=user,
        account_type=FinancialAccount.AccountType.CREDIT_CARD_LIABILITY,
        currency=settlement.currency if settlement else "KRW",
        name_blind_index=name_index(FinancialAccount, name, user, search_key),
        institution_blind_index=institution_index(issuer, user_id=user.pk, key=search_key),
    )
    if FinancialAccount.objects.filter(
        user=user, name_blind_index=account.name_blind_index
    ).exists():
        raise ValidationError({"new_liability_name": "This name is already in use."})
    account.encrypt_fields(
        {"name_encrypted": name, "institution_encrypted": issuer},
        key=data_key,
        key_version=user.encryption_key_version,
    )
    account.full_clean(exclude=["opening_balance_encrypted"])
    account.save()
    return account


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
        if kind == "account":
            opening = stored_opening_balance(instance, data_key=key)
            initial["opening_balance"] = opening.decimal_amount if opening else None
        for field in form_type.base_fields:
            if field in {
                "monthly_budget",
                "budget_currency",
                "opening_balance",
                "new_liability_name",
            }:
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
        form.fields["parent"].queryset = selectable(
            Category, user, keep=instance.parent_id
        ).exclude(pk=instance.pk)
    if form.is_valid():
        before = copy(instance)
        search_key = request_search_key(request)
        secrets = {}
        for field, value in form.cleaned_data.items():
            encrypted = f"{field}_encrypted"
            if field in {"budget_currency", "opening_balance", "new_liability_name"}:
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
        if kind == "account":
            # Kept in step with the visible digits so a masked number on a
            # screenshot can be matched without decrypting every account.
            digits = form.cleaned_data["identifier_last_four"]
            secrets["masked_identifier_encrypted"] = digits
            instance.identifier_blind_index = identifier_index(
                digits, user_id=user.pk, key=search_key
            )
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
                if kind == "card" and form.cleaned_data["new_liability_name"]:
                    instance.financial_account = create_liability_account(
                        form, user=user, data_key=key, search_key=search_key
                    )
                instance.full_clean(
                    exclude=["opening_balance_encrypted"] if kind == "account" else []
                )
                if pk and kind == "account":
                    check_account_change(before, form.cleaned_data)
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
                    save_opening_balance(instance, form, user=user, data_key=key)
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
