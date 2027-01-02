"""One purchase or payment on two screens becomes one transaction, end to end.

Driven through the nightly command and the browser, because the matchers always
worked on their own: what was missing was anything calling them.
"""

from __future__ import annotations

from datetime import date
from io import BytesIO
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from PIL import Image, ImageDraw

from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.observations.models import ImportedObservation
from apps.processing.models import SourceDocument
from apps.processing.services import process_one_job
from apps.reconciliation.models import NearDuplicateDocument, ReconciliationMatch
from apps.reconciliation.statements import summarize_statement
from apps.reports.spending import monthly_spending
from apps.transactions.models import CanonicalTransaction
from tests.factories import make_document
from tests.test_pipeline_failure_modes import worker_user as worker_user
from tests.test_posting_from_pages import balance, record
from tests.test_posting_from_pages import bank as bank
from tests.test_posting_from_pages import owner as owner
from tests.test_setup_pages import card_data, data_key, post

pytestmark = pytest.mark.django_db

_Match = ReconciliationMatch.MatchType


@pytest.fixture
def debit_card(owner: Any, client: Any, bank: FinancialAccount) -> PaymentInstrument:
    response = post(
        client,
        "instrument-new",
        card_data(name="Debit", instrument_type="debit_card", financial_account=bank.pk),
    )
    assert response.status_code == 302, response.context["form"].errors
    return PaymentInstrument.objects.get()


@pytest.fixture
def credit_card(owner: Any, client: Any, bank: FinancialAccount) -> PaymentInstrument:
    response = post(
        client,
        "instrument-new",
        card_data(new_liability_name="Card debt", settlement_account=bank.pk),
    )
    assert response.status_code == 302, response.context["form"].errors
    return PaymentInstrument.objects.get()


def see(owner: Any, screen: str, amount: int, **values: Any) -> ImportedObservation:
    """One row read from one screen."""

    count = SourceDocument.objects.count()
    document = make_document(owner, file_sha256=f"{count:064x}", source_type=screen)
    merchant = values.pop("merchant", "Corner Cafe")
    row = ImportedObservation(
        user=owner,
        source_document=document,
        row_index=0,
        import_key=f"row-{count}",
        currency="KRW",
        overall_confidence=0.99,
        **{"occurred_at": date(2026, 8, 15), "direction": "debit", **values},
    )
    row.encrypt_fields(
        {"amount_encrypted": f"{amount}:KRW", "merchant_raw_encrypted": merchant},
        key=data_key(owner),
    )
    row.save()
    return row


def see_purchase(owner: Any, card: PaymentInstrument, amount: int = 4_200) -> list[Any]:
    """A debit-card purchase in the card app, and again in the bank app."""

    return [
        see(
            owner,
            "card_transaction_list",
            amount,
            payment_instrument_guess=card,
            financial_account_guess=card.financial_account,
            transaction_type_guess="purchase",
        ),
        see(owner, "bank_transaction_list", amount, financial_account_guess=card.financial_account),
    ]


def propose(owner: Any) -> list[ReconciliationMatch]:
    call_command(
        "generate_reconciliation_candidates",
        email=owner.email,
        start="2026-08-01",
        end="2026-09-30",
        verbosity=0,
    )
    return list(ReconciliationMatch.objects.filter(status="proposed"))


def act(client: Any, match: ReconciliationMatch, action: str = "confirm") -> str:
    response = client.post(reverse("match-action", args=[match.pk, action]), follow=True)
    match.refresh_from_db()
    return str(list(response.context["messages"])[-1])


def accept(client: Any, row: ImportedObservation, **values: Any) -> None:
    client.post(
        reverse("observation-action", args=[row.pk, "accept"]), {"confirmed": "1", **values}
    )
    row.refresh_from_db()
    assert row.canonical_transaction_id


def spent(owner: Any) -> int:
    month = monthly_spending(owner, year=2026, month=8, data_key=data_key(owner))
    return month.totals("KRW").net_spending_minor


def test_a_debit_purchase_on_both_screens_is_spent_once(
    owner: Any, client: Any, bank: FinancialAccount, debit_card: PaymentInstrument
) -> None:
    rows = see_purchase(owner, debit_card)
    # One question about the pair, not a duplicate and a card match as well.
    [match] = propose(owner)
    assert match.match_type == _Match.DEBIT_CARD_BANK_MATCH

    for _ in range(2):
        act(client, match)

    transaction = CanonicalTransaction.objects.get(transaction_type="purchase")
    for row in rows:
        row.refresh_from_db()
        assert row.canonical_transaction_id == transaction.pk
        accept(client, row)
    assert transaction.payment_instrument_id == debit_card.pk
    assert CanonicalTransaction.objects.filter(transaction_type="purchase").count() == 1
    assert spent(owner) == 4_200
    assert balance(owner, bank) == 95_800


def test_a_row_accepted_earlier_keeps_its_transaction(
    owner: Any, client: Any, bank: FinancialAccount, debit_card: PaymentInstrument
) -> None:
    card_row, bank_row = see_purchase(owner, debit_card)
    accept(client, card_row)
    [match] = propose(owner)

    act(client, match)

    bank_row.refresh_from_db()
    assert bank_row.canonical_transaction_id == card_row.canonical_transaction_id
    assert (spent(owner), balance(owner, bank)) == (4_200, 95_800)


def test_two_rows_already_accepted_apart_are_not_joined_silently(
    owner: Any, client: Any, bank: FinancialAccount, debit_card: PaymentInstrument
) -> None:
    rows = see_purchase(owner, debit_card)
    [match] = propose(owner)
    for row in rows:
        accept(client, row, transaction_type="purchase")

    assert "Delete one of them" in act(client, match)
    assert match.status == ReconciliationMatch.Status.PROPOSED


def test_two_equal_purchases_each_keep_their_own_bank_row(
    owner: Any, client: Any, bank: FinancialAccount, debit_card: PaymentInstrument
) -> None:
    first_card, first_bank = see_purchase(owner, debit_card)
    second_card, second_bank = see_purchase(owner, debit_card)
    candidates = [match for match in propose(owner) if match.match_type == "debit_card_bank_match"]
    assert len(candidates) == 4

    def pairing(one: Any, other: Any) -> ReconciliationMatch:
        return next(
            match
            for match in candidates
            if {match.left_observation_id, match.right_observation_id} == {one.pk, other.pk}
        )

    act(client, pairing(first_card, first_bank))
    crossed = pairing(second_card, first_bank)
    crossed.refresh_from_db()
    assert crossed.status == ReconciliationMatch.Status.REJECTED
    client.post(
        reverse("match-link"),
        {
            "left_observation": second_card.pk,
            "right_observation": first_bank.pk,
            "match_type": "debit_card_bank_match",
        },
    )
    crossed.refresh_from_db()
    assert "already matched to another row" in act(client, crossed)

    act(client, pairing(second_card, second_bank))
    assert (spent(owner), balance(owner, bank)) == (8_400, 91_600)


def test_unlinking_undoes_the_purchase_and_returns_both_rows(
    owner: Any, client: Any, bank: FinancialAccount, debit_card: PaymentInstrument
) -> None:
    rows = see_purchase(owner, debit_card)
    [match] = propose(owner)
    act(client, match)

    act(client, match, "unlink")

    assert (spent(owner), balance(owner, bank)) == (0, 100_000)
    for row in rows:
        row.refresh_from_db()
        assert row.is_open


def test_a_card_payment_on_both_screens_lowers_the_debt_once(
    owner: Any, client: Any, bank: FinancialAccount, credit_card: PaymentInstrument
) -> None:
    debt = credit_card.financial_account
    record(client, debt, "purchase", 30_000, payment_instrument=credit_card.pk)
    see(
        owner,
        "credit_card_payment",
        30_000,
        direction="credit",
        merchant="결제완료",
        payment_instrument_guess=credit_card,
        financial_account_guess=debt,
        transaction_type_guess="credit_card_payment",
    )
    see(
        owner,
        "bank_transaction_list",
        30_000,
        merchant="KB국민카드",
        financial_account_guess=bank,
    )
    # A different amount to the same issuer is some other payment.
    see(owner, "bank_transaction_list", 9_000, merchant="KB국민카드", financial_account_guess=bank)
    [match] = propose(owner)
    assert match.match_type == _Match.CREDIT_CARD_PAYMENT

    act(client, match)

    assert (balance(owner, bank), balance(owner, debt)) == (70_000, 0)
    assert spent(owner) == 30_000


def test_a_statement_counts_this_months_payments_charges_and_refunds(
    owner: Any, client: Any, bank: FinancialAccount, credit_card: PaymentInstrument
) -> None:
    from apps.core.encrypted_values import encode_money
    from apps.core.value_objects import Money
    from apps.observations.models import CardStatement

    debt, card = credit_card.financial_account, credit_card.pk
    statement = CardStatement(
        user=owner,
        source_document=make_document(owner),
        payment_instrument=credit_card,
        period_start=date(2026, 8, 1),
        period_end=date(2026, 8, 31),
        due_date=date(2026, 9, 14),
        currency="KRW",
    )
    statement.encrypt_fields(
        {"total_encrypted": encode_money(Money(50_000, "KRW"))}, key=data_key(owner)
    )
    statement.save()
    for kind, amount, day in (
        ("purchase", 48_000, "2026-08-10"),
        ("interest", 3_000, "2026-08-20"),
        ("refund", 1_000, "2026-08-21"),
        ("refund", 5_000, "2026-09-05"),
    ):
        record(client, debt, kind, amount, payment_instrument=card, occurred_at=day)
    for amount, day in ((20_000, "2026-08-14"), (30_000, "2026-09-14")):
        record(client, bank, "credit_card_payment", amount, merchant="KB국민카드", occurred_at=day)

    summary = summarize_statement(statement, data_key=data_key(owner))

    assert summary.gap == Money(0, "KRW")
    # 50,000 less September's 30,000 and the later refund. August's payment was
    # for the statement before this one.
    assert summary.outstanding == Money(15_000, "KRW")
    assert summary.payment_state == "Partly paid"
    body = client.get(reverse("statement-list")).content.decode()
    assert "₩15,000 left" in body


def screen(lines: int = 6, *, quality: int = 95, crop: int = 0) -> SimpleUploadedFile:
    image = Image.new("RGB", (540, 960), "white")
    draw = ImageDraw.Draw(image)
    for line in range(lines):
        draw.rectangle((30, 90 + line * 120, 260, 110 + line * 120), fill="black")
        draw.rectangle((400, 90 + line * 120, 510, 110 + line * 120), fill="black")
    content = BytesIO()
    image.crop((0, crop, 540, 960)).save(content, "JPEG", quality=quality)
    return SimpleUploadedFile(f"{lines}-{quality}-{crop}.jpg", content.getvalue(), "image/jpeg")


def upload(
    owner: Any, client: Any, monkeypatch: Any, image: Any, amounts: list[int]
) -> SourceDocument:
    """Upload an image the worker reads as these amounts."""

    def recognise(*, document: SourceDocument, source_path: Any, user: Any) -> None:
        for index, amount in enumerate(amounts):
            row = ImportedObservation(
                user=user,
                source_document=document,
                row_index=index,
                import_key=f"{document.pk}-{index}",
                occurred_at=date(2026, 8, 15),
                currency="KRW",
                direction="debit",
            )
            row.encrypt_fields({"amount_encrypted": f"{amount}:KRW"}, key=data_key(user))
            row.save()

    monkeypatch.setattr("apps.processing.pipeline.execute_document_ocr", recognise)
    response = client.post(
        reverse("upload-new"), {"screenshot": image, "retention_policy": "immediate"}
    )
    assert response.status_code == 302, response.context["form"].errors
    assert process_one_job()
    return SourceDocument.objects.latest("uploaded_at")


def test_the_same_screen_saved_differently_is_pointed_out(
    owner: Any, client: Any, monkeypatch: Any
) -> None:
    amounts = [1_000, 2_000, 3_000, 4_000, 5_000]
    first = upload(owner, client, monkeypatch, screen(), amounts)
    again = upload(owner, client, monkeypatch, screen(quality=60, crop=15), amounts)

    assert NearDuplicateDocument.objects.count() == 1
    for page in ("upload-detail", "observation-review"):
        body = client.get(reverse(page, args=[again.pk])).content.decode()
        assert "This looks like a screen you already uploaded" in body
        assert reverse("observation-review", args=[first.pk]) in body
    # Pointed out, never decided: every row is still there to review.
    assert ImportedObservation.objects.filter(review_status="unreviewed").count() == 10


def test_another_day_in_the_same_layout_is_not_a_repeat(
    owner: Any, client: Any, monkeypatch: Any
) -> None:
    upload(owner, client, monkeypatch, screen(), [1_000, 2_000, 3_000])
    other = upload(owner, client, monkeypatch, screen(quality=70), [1_000, 7_000, 8_000])

    assert other.perceptual_hash
    assert not NearDuplicateDocument.objects.exists()


def test_near_duplicate_detection_can_be_turned_off(
    owner: Any, client: Any, monkeypatch: Any, settings: Any
) -> None:
    settings.NEAR_DUPLICATE_DETECTION_ENABLED = False
    for quality in (95, 60):
        document = upload(owner, client, monkeypatch, screen(quality=quality), [1_000, 2_000])

    assert document.processing_status == SourceDocument.Status.READY_FOR_REVIEW
    assert document.perceptual_hash == ""
    assert not NearDuplicateDocument.objects.exists()
