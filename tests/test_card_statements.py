"""A statement screenshot, from upload to the statements page.

The screens are the parser fixtures, but everything after recognition is the
real path: worker, parser registry, import, review and page.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from django.urls import reverse

from apps.core.crypto import is_encrypted_value
from apps.core.key_management import get_user_data_key, load_master_key
from apps.core.value_objects import Money
from apps.instruments.models import PaymentInstrument
from apps.observations.models import CardStatement, ImportedObservation
from apps.observations.reprocessing import request_reprocess
from apps.ocr.contracts import OcrConfiguration, OcrRunResult, OcrToken
from apps.ocr.pipeline import EnginePlan
from apps.parsing.fixture_harness import load_parser_fixtures
from apps.processing.models import SourceDocument
from apps.processing.services import process_one_job
from apps.reconciliation.statements import summarize_statement
from apps.transactions.models import CanonicalTransaction
from tests.factories import make_transaction
from tests.test_ocr_pipeline import StubEngine
from tests.test_pipeline_failure_modes import worker_user as worker_user
from tests.test_setup_pages import add_account, card_data
from tests.test_uploads import screenshot

pytestmark = pytest.mark.django_db

CASES = [
    case
    for case in load_parser_fixtures(Path(__file__).parent / "fixtures" / "parsers")
    if case.expected_source_type == "credit_card_statement"
]
ISSUERS = {"hyundai_card": "현대카드", "samsung_card": "삼성카드", "kb_card": "KB국민카드"}


@pytest.fixture
def owner(worker_user: Any, client: Any, settings: Any) -> Any:
    settings.FIELD_ENCRYPTION_REQUIRED = True
    client.force_login(worker_user)
    return worker_user


def key_of(user: Any) -> bytes:
    return get_user_data_key(user=user, actor=user, master_key=load_master_key())


def make_card(client: Any, case: Any) -> PaymentInstrument:
    bank = add_account(client, "Bank")
    response = client.post(
        reverse("instrument-new"),
        card_data(
            issuer=ISSUERS[case.parser],
            last_four=case.expected[0].instrument_suffix,
            new_liability_name="Card balance",
            settlement_account=bank.pk,
        ),
    )
    assert response.status_code == 302, response.context["form"].errors
    return PaymentInstrument.objects.get()


def read_screen(monkeypatch: Any, tokens: Any) -> None:
    engine, config = StubEngine("paddleocr"), OcrConfiguration(("ko",))
    monkeypatch.setattr(
        "apps.ocr.pipeline.default_engine_plans", lambda **kwargs: (EnginePlan(engine, config),)
    )
    monkeypatch.setattr(
        "apps.ocr.pipeline.run_engine_bounded",
        lambda *args, **kwargs: OcrRunResult(
            tokens=tuple(OcrToken(t.text, 0.99, t.bounding_box) for t in tokens),
            metadata=engine.metadata,
            configuration=config,
            duration_ms=2,
        ),
    )
    assert process_one_job()


def upload(client: Any, monkeypatch: Any, tokens: Any) -> SourceDocument:
    response = client.post(
        reverse("upload-new"),
        {
            "screenshot": screenshot(),
            "retention_policy": "seven_days",
            "statement_month": "2026-08",
        },
    )
    assert response.status_code == 302
    read_screen(monkeypatch, tokens)
    document = SourceDocument.objects.get()
    assert document.processing_status == "ready_for_review", document.error_code
    return document


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_a_statement_is_kept_apart_from_its_purchases(
    owner: Any, client: Any, monkeypatch: Any, case: Any
) -> None:
    card = make_card(client, case)
    document = upload(client, monkeypatch, case.tokens)

    statement = CardStatement.objects.get()
    total, line = case.expected
    assert is_encrypted_value(statement.total_encrypted)
    stored = statement.read_money_field("total_encrypted", key=key_of(owner))
    assert stored.amount_minor == total.amount_minor
    assert statement.due_date == total.occurred_on
    assert (statement.period_start, statement.period_end) == (date(2026, 8, 1), date(2026, 8, 31))
    assert statement.payment_instrument == card
    assert statement.parser_name == case.parser

    (row,) = ImportedObservation.objects.filter(source_document=document)
    assert row.statement == statement
    assert row.transaction_type_guess == "purchase"
    amount = row.read_field("amount_encrypted", key=key_of(owner))
    assert amount == f"{line.amount_minor}:KRW"
    # Recognition ran on a copy twice the size; the stored box is on the original.
    region = json.loads(row.read_field("source_region_json_encrypted", key=key_of(owner)))
    line_tokens = [token.bounding_box for token in case.tokens if token.bounding_box.top == 380]
    assert region["left"] == min(box.left for box in line_tokens) // 2
    assert region["top"] == 190
    assert "card statement" in (
        client.get(reverse("observation-review", args=[document.pk])).content.decode()
    )


def test_reading_it_again_replaces_the_statement_and_keeps_reviewed_rows(
    owner: Any, client: Any, monkeypatch: Any
) -> None:
    case = CASES[0]
    make_card(client, case)
    document = upload(client, monkeypatch, case.tokens)
    row = ImportedObservation.objects.get()
    client.post(reverse("observation-action", args=[row.pk, "accept"]), {"confirmed": "1"})

    request_reprocess(document.pk, user=owner)
    read_screen(monkeypatch, case.tokens)

    assert CardStatement.objects.count() == 1
    row.refresh_from_db()
    assert row.canonical_transaction_id
    repeat = ImportedObservation.objects.exclude(pk=row.pk).get()
    client.post(reverse("observation-action", args=[repeat.pk, "accept"]), {"confirmed": "1"})
    # The same purchase seen twice is stopped, not counted twice.
    assert CanonicalTransaction.objects.count() == 1


def test_a_total_on_its_own_is_still_a_statement(owner: Any, client: Any, monkeypatch: Any) -> None:
    case = next(case for case in CASES if case.parser == "hyundai_card")
    make_card(client, case)
    header = [token for token in case.tokens if token.bounding_box.top < 380]

    upload(client, monkeypatch, header)

    assert CardStatement.objects.count() == 1
    assert not ImportedObservation.objects.exists()


def test_an_unreadable_statement_falls_back_with_low_confidence(
    owner: Any, client: Any, monkeypatch: Any
) -> None:
    """Two totals: nothing says which one is owed, so neither is believed."""

    from dataclasses import replace

    case = next(case for case in CASES if case.parser == "hyundai_card")
    second = [
        replace(
            token,
            bounding_box=replace(
                token.bounding_box,
                top=token.bounding_box.top + 200,
                bottom=token.bounding_box.bottom + 200,
            ),
        )
        for token in case.tokens
        if token.bounding_box.top == 300
    ]

    upload(client, monkeypatch, [*case.tokens, *second])

    assert not CardStatement.objects.exists()
    rows = list(ImportedObservation.objects.all())
    assert rows and {row.parser_name for row in rows} == {"generic"}
    assert all(row.requires_review for row in rows)
    assert max(row.parser_confidence for row in rows) < 0.6


def test_the_page_compares_purchases_and_payments(
    owner: Any, client: Any, monkeypatch: Any
) -> None:
    case = next(case for case in CASES if case.parser == "hyundai_card")
    card = make_card(client, case)
    upload(client, monkeypatch, case.tokens)
    row = ImportedObservation.objects.get()
    client.post(reverse("observation-action", args=[row.pk, "accept"]), {"confirmed": "1"})
    statement = CardStatement.objects.get()

    before = summarize_statement(statement, data_key=key_of(owner))
    assert before.purchases == Money(48_000, "KRW")
    assert before.gap == Money(576_800, "KRW")
    assert before.payment_state == "Not paid yet"
    assert before.outstanding == Money(624_800, "KRW")

    bank = card.settlement_account
    assert bank is not None
    for amount, day in ((100_000, 24), (624_800, 25)):
        make_transaction(
            owner,
            bank,
            transaction_type="credit_card_payment",
            occurred_at=date(2026, 8, day),
            amount_encrypted=f"{amount}:KRW",
            merchant_encrypted="현대카드",
        )
    after = summarize_statement(statement, data_key=key_of(owner))
    assert [payment.is_exact for payment in after.payments] == [False, True]
    assert after.is_paid

    body = client.get(reverse("statement-list")).content.decode()
    assert "₩624,800" in body
    assert after.payment_state in body
