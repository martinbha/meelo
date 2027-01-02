"""Read the Korean fixture screenshots with the packaged engines and score the rows.

Runs inside the release image with no network, a read-only root and the
production limits (see ``run_ocr_accuracy_gate.sh``). Each image goes through the
same preprocessing, bounded execution, engine merge and parser registry as an
upload. The result is compared with recorded minimums, per institution.

Two rules have no threshold. A wrong date, amount or direction must be marked
for review, and a low-quality screenshot must never produce an unmarked row.

Output holds versions, timings and scores. The fixtures are synthetic.
"""

# Django has to be set up before the application can be imported.
# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.base")
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

import django
from django.conf import settings

django.setup()

from apps.observations.risk import LOW_CONFIDENCE_THRESHOLD
from apps.observations.services import _confidences, _review_flags
from apps.ocr.execution import ClassifiedOcrError, OcrResourceLimits, run_engine_bounded
from apps.ocr.matching import TokenCandidate
from apps.ocr.normalization import normalize_ocr_text
from apps.ocr.pipeline import (
    DEFAULT_PREPROCESSING_SETTINGS,
    build_parser_registry,
    default_engine_plans,
    merge_engine_tokens,
    on_source_image,
)
from apps.ocr.preprocessing import preprocess_image, select_variant
from apps.parsing.contracts import ParsedObservation
from apps.parsing.fixture_harness import (
    ExpectedObservation,
    ParserFixtureCase,
    load_parser_fixtures,
)

#: What each institution is scored on. Rates, so adding a fixture does not
#: silently loosen the gate.
SCORES = ("rows", "date", "amount", "direction", "suffix")


def _flagged(row: ParsedObservation) -> bool:
    """Whether review would call attention to this row."""

    return (
        bool(_review_flags(row))
        or bool(row.confidence_factors.get("requires_review"))
        or _confidences(row)[2] <= LOW_CONFIDENCE_THRESHOLD
    )


def _correct(row: ParsedObservation, expected: ExpectedObservation) -> dict[str, bool]:
    direction = str(row.direction) if row.direction is not None else None
    return {
        "date": row.occurred_on == expected.occurred_on,
        "amount": row.amount_minor == expected.amount_minor,
        "direction": direction == expected.direction,
        "suffix": expected.instrument_suffix in {None, row.instrument_suffix},
    }


def _peak_memory_mb() -> int | None:
    """The most this container used, shared model pages counted once."""

    try:
        return int(Path("/sys/fs/cgroup/memory.peak").read_text()) // 1024**2
    except (OSError, ValueError):
        return None


def read_case(
    case: ParserFixtureCase, image: Path, limits: OcrResourceLimits
) -> tuple[tuple[ParsedObservation, ...], dict[str, int], dict[str, Any]]:
    """One screenshot through the production path. Returns rows, times, versions."""

    # An upload arrives with no type, so neither does this.
    document = replace(case.document, source_type="unknown", instrument_type=None)
    candidates, durations, versions = [], {}, {}
    with (
        tempfile.TemporaryDirectory(prefix="meelo-ocr-gate-") as directory,
        preprocess_image(image, Path(directory), DEFAULT_PREPROCESSING_SETTINGS) as prepared,
    ):
        for plan in default_engine_plans(source_type="unknown"):
            name = plan.engine.engine_name
            variant = prepared.variant(select_variant(engine=name, source_type="unknown"))
            started = time.monotonic()
            result = run_engine_bounded(
                plan.engine, variant.path, plan.configuration, limits=limits
            )
            result = on_source_image(result, DEFAULT_PREPROCESSING_SETTINGS)
            durations[name] = round((time.monotonic() - started) * 1000)
            versions[name] = {
                "engine": result.metadata.engine_version,
                "models": dict(result.metadata.model_versions),
            }
            candidates.append(
                tuple(
                    TokenCandidate(
                        engine=name,
                        text=normalize_ocr_text(token.text),
                        normalized_text=normalize_ocr_text(token.text),
                        confidence=token.confidence,
                        bounding_box=token.bounding_box,
                    )
                    for token in result.tokens
                )
            )
    selection = build_parser_registry().parse(document, merge_engine_tokens(candidates))
    rows = selection.observations
    if selection.statement is not None:
        rows = (selection.statement.summary, *rows)
    return rows, durations, versions


def score_case(case: ParserFixtureCase, rows: Sequence[ParsedObservation]) -> dict[str, Any]:
    pairs = [(row, _correct(row, item)) for row, item in zip(rows, case.expected, strict=False)]
    silent = [
        f"row {index} has a wrong {name} and no review flag"
        for index, (row, correct) in enumerate(pairs)
        for name in ("date", "amount", "direction")
        if not correct[name] and not _flagged(row)
    ]
    silent += [
        f"row {index} does not exist on the screen and has no review flag"
        for index, row in enumerate(rows[len(case.expected) :], len(case.expected))
        if not _flagged(row)
    ]
    if case.quality == "low":
        silent += [
            f"row {index} of a low-quality screenshot has no review flag"
            for index, row in enumerate(rows)
            if not _flagged(row)
        ]
    return {
        "expected": len(case.expected),
        "found": len(rows),
        "correct": {
            name: sum(correct[name] for _, correct in pairs) for name in SCORES if name != "rows"
        },
        "silent_errors": silent,
    }


def summarize(results: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, float]]:
    """Scores per institution, over its standard-quality screenshots."""

    totals: dict[str, dict[str, int]] = defaultdict(lambda: dict.fromkeys((*SCORES, "expected"), 0))
    for result in results.values():
        if result["quality"] == "low":
            continue
        total = totals[result["institution"]]
        total["expected"] += result["expected"]
        # A missing or invented row counts against the row score alike.
        total["rows"] += max(0, result["expected"] - abs(result["expected"] - result["found"]))
        for name, count in result["correct"].items():
            total[name] += count
    return {
        institution: {name: round(total[name] / total["expected"], 4) for name in SCORES}
        for institution, total in sorted(totals.items())
    }


def failures(report: Mapping[str, Any], baseline: Mapping[str, Any]) -> list[str]:
    problems = [
        f"{name}: {problem}"
        for name, result in report["cases"].items()
        for problem in [*result["silent_errors"], *filter(None, [result.get("error")])]
    ]
    for institution, minimums in baseline["institutions"].items():
        measured = report["institutions"].get(institution)
        if measured is None:
            problems.append(f"{institution}: no screenshot was read")
            continue
        problems += [
            f"{institution}.{name}: {measured[name]} is below {minimum}"
            for name, minimum in minimums.items()
            if measured[name] < minimum
        ]
    problems += [
        f"{institution}: has no recorded minimum"
        for institution in report["institutions"]
        if institution not in baseline["institutions"]
    ]
    for phase, limit in baseline["maximum_seconds"].items():
        slowest = report["seconds"][phase]
        if slowest > limit:
            problems.append(f"{phase} screenshot took {slowest}s, over {limit}s")
    if report["versions"] != baseline["versions"]:
        problems.append("engine or model versions changed: review the scores and record them again")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--only", default="", help="Run fixtures whose name contains this.")
    parser.add_argument("--institutions", default="", help="Score only these, separated by commas.")
    arguments = parser.parse_args()
    chosen = set(filter(None, arguments.institutions.split(",")))

    limits = OcrResourceLimits(
        timeout_seconds=settings.OCR_ENGINE_TIMEOUT_SECONDS,
        max_threads=settings.OCR_ENGINE_MAX_THREADS,
        memory_bytes=settings.OCR_ENGINE_MEMORY_LIMIT_MB * 1024 * 1024,
    )
    paths = {
        json.loads(path.read_text(encoding="utf-8"))["name"]: path
        for path in arguments.fixtures.glob("*/*.json")
    }
    results: dict[str, Any] = {}
    versions: dict[str, Any] = {}
    seconds = {"cold": 0.0, "warm": 0.0}
    for case in load_parser_fixtures(arguments.fixtures):
        if arguments.only not in case.name or (chosen and case.institution not in chosen):
            continue
        image = (arguments.images / paths[case.name].relative_to(arguments.fixtures)).with_suffix(
            ".png"
        )
        try:
            rows, durations, versions = read_case(case, image, limits)
        except ClassifiedOcrError as exc:
            # Recorded as a missed screenshot, so one failure still leaves a
            # full report to read.
            results[case.name] = {
                "institution": case.institution,
                "quality": case.quality,
                "error": exc.code,
                **score_case(case, ()),
            }
            print(f"{case.name}: {exc.code}", file=sys.stderr, flush=True)
            continue
        phase = "warm" if results else "cold"
        seconds[phase] = max(seconds[phase], round(sum(durations.values()) / 1000, 1))
        results[case.name] = {
            "institution": case.institution,
            "quality": case.quality,
            "milliseconds": durations,
            **score_case(case, rows),
        }
        print(f"{case.name}: {json.dumps(results[case.name])}", file=sys.stderr, flush=True)
    report = {
        "versions": versions,
        "peak_memory_mb": _peak_memory_mb(),
        "seconds": seconds,
        "institutions": summarize(results),
        "cases": results,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    if arguments.baseline is None:
        return 0
    baseline = json.loads(arguments.baseline.read_text(encoding="utf-8"))
    if chosen:
        baseline["institutions"] = {
            name: minimums for name, minimums in baseline["institutions"].items() if name in chosen
        }
    problems = failures(report, baseline)
    for problem in problems:
        print(f"FAILED {problem}", file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
