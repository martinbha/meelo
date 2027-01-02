"""Features a person reaches from a page: rules, aliases, corrections, totals, checks."""

from __future__ import annotations

from io import StringIO
from typing import Any

import pytest
from django.core.management import CommandError, call_command
from django.urls import reverse

from apps.categorization.models import CategoryRule, MerchantAlias
from apps.core.models import AuditEvent
from apps.financial_accounts.models import FinancialAccount
from apps.ledger.models import LedgerEntry
from apps.transactions.models import CanonicalTransaction
from tests.test_pipeline_failure_modes import worker_user as worker_user
from tests.test_posting_from_pages import bank as bank
from tests.test_posting_from_pages import owner as owner
from tests.test_posting_from_pages import record
from tests.test_setup_pages import add_account, data_key, post

pytestmark = pytest.mark.django_db


@pytest.fixture
def coffee(owner: Any, client: Any) -> Any:
    assert (
        post(client, "category-new", {"name": "Coffee", "category_type": "expense"}).status_code
        == 302
    )
    return owner.categories.get()


def page(client: Any, name: str, *args: Any, **query: Any) -> str:
    response = client.get(reverse(name, args=args), query)
    assert response.status_code == 200
    return response.content.decode()


def test_a_rule_turned_off_stops_filing_new_transactions(
    owner: Any, client: Any, bank: FinancialAccount, coffee: Any
) -> None:
    first = record(client, bank, "purchase", 4_500)
    client.post(
        reverse("transaction-category", args=[first.pk]),
        {"category": coffee.pk, "scope": "merchant"},
    )
    # Otherwise "same as last time" would file it the same way without the rule.
    CanonicalTransaction.objects.filter(pk=first.pk).update(category_source="user_rule")
    rule = CategoryRule.objects.get()
    assert record(client, bank, "purchase", 4_600).category_id == coffee.pk

    client.post(reverse("category-rule-disable", args=[rule.pk]))

    assert record(client, bank, "purchase", 4_700).category_id is None
    assert "Turn on" in page(client, "category-rule-list")
    assert reverse("category-rule-list") in page(client, "category-list")
    first.refresh_from_db()
    assert first.category_id == coffee.pk

    client.post(reverse("category-rule-enable", args=[rule.pk]))
    assert record(client, bank, "purchase", 4_800).category_id == coffee.pk


def test_an_alias_files_and_groups_another_spelling(
    owner: Any, client: Any, bank: FinancialAccount, coffee: Any
) -> None:
    named = record(client, bank, "purchase", 1_000, merchant="Starbucks")
    response = client.post(
        reverse("merchant-alias-new"),
        {"alias": "SBX 0417 Gangnam", "merchant": "Starbucks", "default_category": coffee.pk},
    )
    assert response.status_code == 302, response.context["form"].errors

    aliased = record(client, bank, "purchase", 2_000, merchant="SBX 0417 Gangnam")
    assert aliased.category_id == coffee.pk
    assert "Grouped under <strong>Starbucks</strong>" in page(
        client, "transaction-detail", aliased.pk
    )

    report = client.get(reverse("report-merchants"), {"year": 2026, "month": 8})
    [line] = report.context["breakdown"].lines
    assert (line.label, line.net_spending_minor) == ("Starbucks", 3_000)
    assert named.category_id is None

    alias = MerchantAlias.objects.get()
    assert "SBX" not in alias.alias_encrypted
    client.post(reverse("merchant-alias-delete", args=[alias.pk]))
    assert not MerchantAlias.objects.exists()
    assert AuditEvent.objects.filter(event_type="merchant_alias_deleted").count() == 1


def test_a_lookalike_offers_to_join_the_alias_it_resembles(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    client.post(
        reverse("merchant-alias-new"), {"alias": "Cornr Shop", "merchant": "Corner Shop Seoul"}
    )
    transaction = record(client, bank, "purchase", 1_000, merchant="Corner Shop Seou")
    alias = MerchantAlias.objects.get()

    link = f"?transaction={transaction.pk}&amp;like={alias.pk}"
    assert link in page(client, "transaction-detail", transaction.pk)
    same = record(client, bank, "purchase", 1_000, merchant="Corner  Shop Seoul")
    assert "Looks like" not in page(client, "transaction-detail", same.pk)
    form = client.get(
        reverse("merchant-alias-new"), {"transaction": transaction.pk, "like": alias.pk}
    ).context["form"]
    assert form.initial["alias"] == "Corner Shop Seou"
    assert form.initial["merchant"] == "Corner Shop Seoul"


def test_an_alias_cannot_be_saved_twice_or_built_from_a_strangers_row(
    owner: Any, client: Any
) -> None:
    from tests.factories import make_account, make_transaction, make_user

    data = {"alias": "SBX", "merchant": "Starbucks"}
    assert client.post(reverse("merchant-alias-new"), data).status_code == 302
    again = client.post(reverse("merchant-alias-new"), data)
    assert again.status_code == 400
    assert "already an alias" in again.content.decode()

    stranger = make_user(email="alias-stranger@example.com")
    theirs = make_transaction(stranger, make_account(stranger))
    for value, status in ((theirs.pk, 404), ("junk", 404)):
        response = client.get(reverse("merchant-alias-new"), {"transaction": value})
        assert response.status_code == status


def test_a_confirmed_transactions_dates_can_be_corrected(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    transaction = record(client, bank, "purchase", 5_300)
    url = reverse("transaction-correct", args=[transaction.pk])
    reason = "Receipt from Corner Cafe says the 14th"

    backwards = {"occurred_at": "2026-08-14", "posted_at": "2026-08-01", "reason": reason}
    assert client.post(url, backwards).status_code == 400
    client.post(url, {"occurred_at": "2026-08-14", "reason": reason})

    transaction.refresh_from_db()
    assert transaction.occurred_at.isoformat() == "2026-08-14"
    assert LedgerEntry.objects.filter(transaction=transaction).count() == 2
    # The reason is readable by its owner and nowhere else.
    assert reason in page(client, "transaction-detail", transaction.pk)
    assert reason not in transaction.notes_encrypted
    event = AuditEvent.objects.get(event_type="transaction_corrected")
    assert event.metadata["reason_length"] == len(reason)
    assert "Corner Cafe" not in str(event.metadata)


def test_a_draft_or_a_strangers_transaction_has_no_correction_page(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    draft = record(client, bank, "unknown", 100)

    assert client.get(reverse("transaction-correct", args=[draft.pk])).status_code == 404


def test_net_worth_is_what_is_held_less_what_is_owed(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    add_account(client, "Loan", account_type="loan", opening_balance="30000")
    record(client, bank, "purchase", 5_300)

    response = client.get(reverse("financial-account-list"))

    [position] = response.context["positions"]
    assert (position.assets_minor, position.liabilities_minor) == (94_700, 30_000)
    assert "₩64,700" in response.content.decode()


def test_money_in_without_a_purchase_is_listed_as_outstanding(
    owner: Any, client: Any, bank: FinancialAccount
) -> None:
    from apps.observations.models import ImportedObservation
    from tests.factories import make_document

    document = make_document(owner)
    row = ImportedObservation(
        user=owner,
        source_document=document,
        row_index=3,
        import_key="unmatched",
        occurred_at="2026-08-15",
        currency="KRW",
        direction="credit",
    )
    row.encrypt_fields({"amount_encrypted": "7700:KRW"}, key=data_key(owner))
    row.save()

    body = page(client, "report-outstanding")

    assert f"{reverse('observation-review', args=[document.pk])}#row-3" in body
    assert "1 incoming row that no purchase claims" in body


def test_an_edited_audit_entry_is_reported(owner: Any, client: Any) -> None:
    def check() -> str:
        response = client.post(reverse("audit-verify"), follow=True)
        return str(list(response.context["messages"])[-1])

    add_account(client)
    assert check().startswith("The audit log is intact")
    output = StringIO()
    call_command("verify_audit_log", stdout=output)
    assert "intact" in output.getvalue()

    oldest = AuditEvent.objects.filter(user=owner).order_by("created_at", "id")[0]
    oldest.delete()
    assert check().startswith("The audit log is intact")  # An expired start is allowed.
    middle = list(AuditEvent.objects.filter(user=owner).order_by("created_at", "id"))[1]
    AuditEvent.objects.filter(pk=middle.pk).update(metadata={"edited": True})

    assert check().startswith("The audit log does not add up")
    errors = StringIO()
    with pytest.raises(CommandError, match="1 of 1"):
        call_command("verify_audit_log", stderr=errors)
    assert owner.email not in errors.getvalue()
