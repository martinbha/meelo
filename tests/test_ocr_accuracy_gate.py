"""The image-backed OCR gate must fail when it should.

The engines themselves run only in the release image. What is checked here is the
judgement: which readings are acceptable, and which count as invented.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from apps.ocr.pipeline import build_parser_registry
from apps.parsing.fixture_harness import ParserFixtureCase, load_parser_fixtures
from scripts.verify_ocr_accuracy import failures, score_case, summarize

FIXTURES = Path(__file__).parent / "fixtures"
CASES = {case.name: case for case in load_parser_fixtures(FIXTURES / "parsers")}


def rows_of(case: ParserFixtureCase) -> tuple[Any, ...]:
    return build_parser_registry().parse(case.document, case.tokens).observations


def confident_rows(case: ParserFixtureCase) -> tuple[Any, ...]:
    """The same rows without the flag a partial date raises."""

    return tuple(
        replace(row, confidence_factors={**row.confidence_factors, "requires_review": False})
        for row in rows_of(case)
    )


@pytest.fixture
def case() -> ParserFixtureCase:
    return CASES["hyundai-card-transaction-list"]


def test_every_screen_fixture_has_a_screenshot_of_its_size() -> None:
    sources = sorted((FIXTURES / "parsers").glob("*/*.json"))
    images = sorted((FIXTURES / "ocr_images").glob("*/*.png"))
    assert [path.with_suffix("").parts[-2:] for path in images] == [
        path.with_suffix("").parts[-2:] for path in sources
    ]
    sizes = set()
    for path in images:
        with Image.open(path) as image:
            sizes.add(image.size)
            assert not image.info.keys() & {"exif", "Author", "Software", "Comment"}
    assert sizes == {(1080, 1920), (720, 1280)}


def test_a_correct_reading_scores_fully(case: ParserFixtureCase) -> None:
    result = score_case(case, rows_of(case))
    assert result["silent_errors"] == []
    assert set(result["correct"].values()) == {len(case.expected)}


def test_a_wrong_amount_is_only_acceptable_when_flagged(case: ParserFixtureCase) -> None:
    first, *rest = confident_rows(case)
    wrong = replace(first, amount=first.amount * 10)
    assert score_case(case, (wrong, *rest))["silent_errors"]

    flagged = replace(
        wrong, confidence_factors={**wrong.confidence_factors, "requires_review": True}
    )
    result = score_case(case, (flagged, *rest))
    assert result["silent_errors"] == []
    assert result["correct"]["amount"] == len(case.expected) - 1


def test_an_invented_row_is_an_error(case: ParserFixtureCase) -> None:
    rows = confident_rows(case)
    assert "does not exist" in score_case(case, (*rows, rows[0]))["silent_errors"][0]


def test_a_low_quality_screenshot_may_not_look_certain() -> None:
    case = CASES["toss-bank-low-quality-list"]
    certain = tuple(
        replace(row, confidence_factors={**row.confidence_factors, "token_confidence": 0.99})
        for row in rows_of(case)
    )
    assert any("low-quality" in item for item in score_case(case, certain)["silent_errors"])


def report(case: ParserFixtureCase, rows: Any, **values: Any) -> dict[str, Any]:
    cases = {
        case.name: {
            "institution": case.institution,
            "quality": case.quality,
            **score_case(case, rows),
        }
    }
    return {
        "cases": cases,
        "institutions": summarize(cases),
        "seconds": {"cold": 1.0, "warm": 1.0},
        "versions": {"paddleocr": "1"},
        **values,
    }


def test_the_gate_reports_each_kind_of_regression(case: ParserFixtureCase) -> None:
    good = report(case, rows_of(case))
    baseline = {
        "institutions": good["institutions"],
        "maximum_seconds": {"cold": 2, "warm": 2},
        "versions": {"paddleocr": "1"},
    }
    assert failures(good, baseline) == []

    fewer = failures(report(case, rows_of(case)[:-1]), baseline)
    assert any(".rows" in item for item in fewer)
    slow = failures({**good, "seconds": {"cold": 3.0, "warm": 1.0}}, baseline)
    assert slow == ["cold screenshot took 3.0s, over 2s"]
    changed = failures({**good, "versions": {"paddleocr": "2"}}, baseline)
    assert "versions changed" in changed[0]
    unknown = failures(good, {**baseline, "institutions": {}})
    assert "no recorded minimum" in unknown[0]
    missing = failures({**good, "institutions": {}}, baseline)
    assert "no screenshot was read" in missing[0]


def test_the_gate_scores_every_institution_against_a_recorded_minimum() -> None:
    root = FIXTURES.parents[1]
    script = (root / "scripts/run_ocr_accuracy_gate.sh").read_text()
    groups = re.findall(r"^score \w+ (\S+) &$", script, re.M)
    scored = [name for group in groups for name in group.split(",")]
    recorded = json.loads((root / "tests/ocr_image_baselines.json").read_text())["institutions"]
    assert (
        sorted(scored) == sorted(recorded) == sorted({case.institution for case in CASES.values()})
    )
    # Dates, direction and amounts stay mostly right even where recognition is weakest.
    assert all(score >= 0.75 for scores in recorded.values() for score in scores.values())
