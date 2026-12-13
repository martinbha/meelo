"""Exercise the web workflow with deterministic OCR output and isolated storage."""

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.categorization.models import Category
from apps.financial_accounts.models import FinancialAccount
from apps.instruments.models import PaymentInstrument
from apps.observations.models import ImportedObservation
from apps.ocr.contracts import OcrConfiguration, OcrRunResult, OcrToken
from apps.ocr.normalization import normalize_ocr_text
from apps.ocr.pipeline import EnginePlan, build_parser_registry
from apps.ocr.tesseract import _tokens
from apps.parsing.contracts import NormalizedToken
from apps.parsing.fixture_harness import load_parser_fixtures
from apps.processing.cleanup import stale_document_candidates
from apps.processing.models import SourceDocument
from apps.processing.services import process_one_job
from apps.transactions.models import CanonicalTransaction
from tests.factories import make_account, make_transaction, make_user
from tests.test_ocr_pipeline import StubEngine
from tests.test_pipeline_failure_modes import worker_user as worker_user
from tests.test_uploads import screenshot

CASES = load_parser_fixtures(Path(__file__).parent / "fixtures" / "parsers")


@pytest.mark.parametrize(
    "case",
    [case for case in CASES if case.expected_source_type == "credit_card_statement"],
    ids=lambda case: case.name,
)
def test_ordinary_upload_keeps_statement_lines_only(case: Any) -> None:
    document = replace(
        case.document, source_type="unknown", statement_month=None, instrument_type=None
    )
    # The statement can be issued before its due date.
    document = replace(document, uploaded_at=case.document.uploaded_at.replace(month=8, day=21))
    result = build_parser_registry().parse(document, case.tokens)
    assert result.metadata.name == case.parser
    assert result.statement and result.statement.total_minor == case.expected[0].amount_minor
    assert result.statement.due_date.year == 2026
    assert len(result.observations) == 1
    assert result.observations[0].amount_minor == case.expected[1].amount_minor


@pytest.mark.django_db
def test_card_upload_to_monthly_report(worker_user: Any, client: Any, monkeypatch: Any) -> None:
    client.force_login(worker_user)

    def post(name: str, data: dict[str, Any], **kwargs: Any) -> Any:
        response = client.post(reverse(name, kwargs=kwargs), data)
        assert response.status_code == 302, response.context["form"].errors
        return response

    post(
        "financial-account-new",
        dict(
            name="Card balance",
            institution="KB",
            account_type="credit_card_liability",
            currency="KRW",
            is_active="on",
        ),
    )
    account = FinancialAccount.objects.get()
    post(
        "instrument-new",
        dict(
            name="Everyday",
            issuer="KB국민카드",
            instrument_type="credit_card",
            financial_account=account.pk,
            last_four="1234",
            is_active="on",
        ),
    )
    card = PaymentInstrument.objects.get()
    post(
        "category-new",
        dict(
            name="Household supplies",
            category_type="expense",
            monthly_budget="50000",
            budget_currency="KRW",
        ),
    )
    category = Category.objects.get()
    assert "50000" not in category.monthly_budget_encrypted
    assert client.get(reverse("category-edit", args=[category.pk])).status_code == 200
    post(
        "upload-new",
        {
            "screenshot": [screenshot(size=(540, 960)), screenshot(size=(541, 960))],
            "retention_policy": "seven_days",
            "statement_month": "2025-08",
        },
    )
    assert SourceDocument.objects.count() == 2
    case = next(c for c in CASES if c.name == "kb-card-transaction-list")
    engine = StubEngine("paddleocr")
    config = OcrConfiguration(("ko",))

    def recognize(*args: Any, **kwargs: Any) -> OcrRunResult:
        return OcrRunResult(
            tokens=tuple(OcrToken(t.text, 0.99, t.bounding_box) for t in case.tokens),
            metadata=engine.metadata,
            configuration=config,
            duration_ms=2,
        )

    monkeypatch.setattr(
        "apps.ocr.pipeline.default_engine_plans", lambda **kwargs: (EnginePlan(engine, config),)
    )
    monkeypatch.setattr("apps.ocr.pipeline.run_engine_bounded", recognize)
    assert process_one_job()
    document = SourceDocument.objects.get(processing_status="ready_for_review")
    assert Path(document.temporary_path).exists()
    assert not stale_document_candidates(cutoff=timezone.now() + timedelta(days=1))
    rows = list(ImportedObservation.objects.filter(source_document=document).order_by("row_index"))
    assert [r.transaction_type_guess for r in rows] == ["purchase", "purchase", "refund"]
    assert rows[0].occurred_at == date(2025, 8, 15)
    assert all(r.payment_instrument_guess == card for r in rows)
    assert rows[0].category_guess_id
    assert b"Everyday" in client.get(reverse("observation-review", args=[document.pk])).content
    for row in rows:
        post("observation-action", {"confirmed": "1"}, pk=row.pk, action="accept")
    first = CanonicalTransaction.objects.get(occurred_at="2025-08-15")
    post("transaction-category", dict(category=category.pk, scope="merchant"), pk=first.pk)
    assert process_one_job()
    repeat = ImportedObservation.objects.exclude(source_document=document).get(row_index=0)
    post("observation-action", {"confirmed": "1"}, pk=repeat.pk, action="accept")
    assert CanonicalTransaction.objects.count() == 3
    assert (
        b"Possible duplicate"
        in client.get(reverse("observation-review", args=[repeat.source_document_id])).content
    )
    report = client.get(reverse("report-overview"), {"year": 2025, "month": 8})
    assert report.context["overview"].net_spending_minor == 502400
    assert report.context["budgets"][0][-1].amount_minor == 10100
    assert len(report.context["schedules"][0][1]) == 5
    post(
        "observation-action", {"confirmed": "1", "allow_repeat": "1"}, pk=repeat.pk, action="accept"
    )
    repeat.refresh_from_db()
    assert repeat.canonical_transaction is not None
    assert repeat.canonical_transaction.category == category
    assert repeat.canonical_transaction.category_source == "user_rule"


@pytest.mark.django_db
def test_monthly_comparison_and_recurring_charges(worker_user: Any, client: Any) -> None:
    client.force_login(worker_user)
    account = make_account(worker_user)
    for day in [date(2025, 11, 28), date(2025, 12, 28), date(2026, 1, 29)]:
        make_transaction(worker_user, account, occurred_at=day)
    make_transaction(
        worker_user,
        account,
        occurred_at=date(2026, 1, 8),
        amount_encrypted="250:KRW",
        merchant_blind_index="other",
    )
    report = client.get(reverse("report-overview"), {"year": 2026, "month": 1})
    assert report.context["change"].amount_minor == 250
    assert len(report.context["recurring"]) == 1
    assert report.context["recurring"][0][1].amount_minor == 100


@pytest.mark.django_db
def test_setup_never_maps_another_owners_account(worker_user: Any, client: Any) -> None:
    client.force_login(worker_user)
    account = make_account(make_user())
    assert client.get(reverse("financial-account-edit", args=[account.pk])).status_code == 404
    response = client.post(
        reverse("instrument-new"),
        dict(
            name="Test",
            issuer="KB국민카드",
            instrument_type="debit_card",
            financial_account=account.pk,
            last_four="1234",
        ),
    )
    assert "financial_account" in response.context["form"].errors
    assert not PaymentInstrument.objects.exists()


def test_tesseract_syllables_and_unmasked_header_are_not_spurious_refunds() -> None:
    case = next(c for c in CASES if c.name == "kb-card-transaction-list")
    rows = [
        [(15, "국"), (41, "민"), (66, "카드"), (180, "이용내역")],
        [(15, "국민카드"), (212, "-1234")],
        [
            (15, "08.15"),
            (180, "쿠"),
            (210, "팡"),
            (320, "할"),
            (350, "부"),
            (405, "6"),
            (430, "개"),
            (455, "월"),
            (600, "39,900"),
            (718, "원"),
        ],
        [(15, "08.14"), (180, "쿠팡"), (320, "취"), (345, "소"), (600, "39,900원")],
    ]
    data: dict[str, list[Any]] = {}
    for line, words in enumerate(rows, 1):
        for left, text in words:
            attributes = dict(
                left=left,
                top=line * 70,
                width=len(text) * 22,
                height=30,
                line_num=line,
                conf=95,
                text=text,
            )
            for name, value in attributes.items():
                data.setdefault(name, []).append(value)
    tokens = tuple(
        NormalizedToken(normalize_ocr_text(t.text), t.confidence, t.bounding_box, i)
        for i, t in enumerate(_tokens(data))
    )
    selection = build_parser_registry().parse(replace(case.document, source_type="unknown"), tokens)
    assert selection.metadata.name == "kb_card"
    purchase, refund = selection.observations
    assert purchase.merchant == "쿠팡"
    assert purchase.installment_months == 6
    assert purchase.amount_minor == refund.amount_minor == 39900
    assert purchase.instrument_suffix == refund.instrument_suffix == "1234"
    assert refund.direction == "credit"
