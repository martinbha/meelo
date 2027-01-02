import json
from pathlib import Path
from typing import Any

import pytest

from apps.ocr.contracts import OcrConfiguration, OcrConfigurationError, OcrEngineError
from apps.ocr.execution import ClassifiedOcrError, run_engine_bounded
from apps.ocr.paddle import (
    DEFAULT_OCR_CPU_THREADS,
    DEFAULT_TEXT_DET_LIMIT_SIDE_LEN,
    DEFAULT_TEXT_DET_LIMIT_TYPE,
    PaddleOcrEngine,
    _model_digest,
)


class FakePaddle:
    def __init__(self, output: Any) -> None:
        self.output = output
        self.calls: list[tuple[str, bool]] = []

    def ocr(self, path: str, *, cls: bool) -> Any:
        self.calls.append((path, cls))
        return self.output


class FakePaddleV3:
    def __init__(self, output: Any) -> None:
        self.output = output
        self.calls: list[str] = []

    def predict(self, path: str) -> Any:
        self.calls.append(path)
        return self.output


def test_paddle_adapter_normalizes_korean_tokens_without_network(tmp_path: Path) -> None:
    image = tmp_path / "sanitized.png"
    image.write_bytes(b"local fixture")
    paddle = FakePaddle([[[[[10, 20], [50, 20], [50, 35], [10, 35]], ["결제", 0.975]]]])
    factory_options: dict[str, Any] = {}

    def factory(**options: Any) -> FakePaddle:
        factory_options.update(options)
        return paddle

    result = PaddleOcrEngine(factory=factory).run(image, OcrConfiguration(("ko",)))

    assert result.text == "결제"
    assert result.tokens[0].confidence == 0.975
    assert result.tokens[0].bounding_box.right == 50
    assert factory_options == {
        "lang": "korean",
        "use_doc_orientation_classify": False,
        "use_doc_unwarping": False,
        "use_textline_orientation": False,
        "enable_mkldnn": False,
        "cpu_threads": DEFAULT_OCR_CPU_THREADS,
        "text_det_limit_side_len": DEFAULT_TEXT_DET_LIMIT_SIDE_LEN,
        "text_det_limit_type": DEFAULT_TEXT_DET_LIMIT_TYPE,
    }
    assert paddle.calls == [(str(image), False)]
    assert "결제" in result.raw_output


def test_paddle_adapter_normalizes_current_mapping_results(tmp_path: Path) -> None:
    image = tmp_path / "sanitized.png"
    image.touch()
    paddle = FakePaddleV3(
        [
            {
                "rec_texts": ["승인", "10,000원"],
                "rec_scores": [0.98, 0.93],
                "rec_polys": [
                    [[1, 2], [20, 2], [20, 8], [1, 8]],
                    [[1, 10], [40, 10], [40, 18], [1, 18]],
                ],
            }
        ]
    )

    result = PaddleOcrEngine(factory=lambda **options: paddle).run(
        image, OcrConfiguration(("ko",), {"ocr_version": "PP-OCRv5"})
    )

    assert result.text == "승인 10,000원"
    assert paddle.calls == [str(image)]
    assert result.metadata.model_versions["ocr"] == "PP-OCRv5"
    assert result.metadata.model_versions["language"] == "korean"
    assert json.loads(result.raw_output)[0]["rec_texts"] == ["승인", "10,000원"]


def test_paddle_adapter_records_explicit_model_configuration(tmp_path: Path) -> None:
    image = tmp_path / "fixture.png"
    image.touch()
    captured: dict[str, Any] = {}

    def factory(**options: Any) -> FakePaddle:
        captured.update(options)
        return FakePaddle([])

    configuration = OcrConfiguration(("en",), {"device": "cpu", "text_det_limit_side_len": 960})
    result = PaddleOcrEngine(factory=factory).run(image, configuration)

    assert result.configuration == configuration
    assert captured["device"] == "cpu"
    assert captured["cpu_threads"] == DEFAULT_OCR_CPU_THREADS
    assert captured["text_det_limit_side_len"] == 960
    assert result.metadata.engine == "paddleocr"
    assert "paddlepaddle" in result.metadata.model_versions
    assert captured["text_det_limit_type"] == DEFAULT_TEXT_DET_LIMIT_TYPE


def test_paddle_adapter_rejects_missing_input_and_multi_model_runs(tmp_path: Path) -> None:
    adapter = PaddleOcrEngine(factory=lambda **options: FakePaddle([]))
    with pytest.raises(OcrConfigurationError, match="does not exist"):
        adapter.run(tmp_path / "missing.png", OcrConfiguration(("ko",)))

    image = tmp_path / "fixture.png"
    image.touch()
    with pytest.raises(OcrConfigurationError, match="exactly one"):
        adapter.run(image, OcrConfiguration(("ko", "en")))


def test_default_adapter_fails_with_stable_code_when_models_are_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "fixture.png"
    image.touch()
    monkeypatch.setenv("PADDLE_OCR_MODEL_ROOT", str(tmp_path / "missing-models"))

    with pytest.raises(ClassifiedOcrError) as failure:
        run_engine_bounded(PaddleOcrEngine(), image, OcrConfiguration(("ko",)), timeout_seconds=2)

    assert failure.value.code == "PADDLEOCR_FAILED"
    assert failure.value.retryable is False


def test_default_engine_plan_records_bounded_server_detector_configuration() -> None:
    from apps.ocr.pipeline import default_engine_plans

    configuration = default_engine_plans()[0].configuration

    assert configuration.options["text_det_limit_side_len"] == DEFAULT_TEXT_DET_LIMIT_SIDE_LEN
    assert configuration.options["text_det_limit_type"] == DEFAULT_TEXT_DET_LIMIT_TYPE
    assert configuration.options["cpu_threads"] == DEFAULT_OCR_CPU_THREADS


def test_paddle_memory_error_survives_adapter_for_resource_classification(
    tmp_path: Path,
) -> None:
    class MemoryHungryPaddle:
        def predict(self, path: str) -> None:
            del path
            raise MemoryError("detector allocation refused")

    image = tmp_path / "fixture.png"
    image.touch()
    adapter = PaddleOcrEngine(factory=lambda **options: MemoryHungryPaddle())

    with pytest.raises(ClassifiedOcrError) as failure:
        run_engine_bounded(adapter, image, OcrConfiguration(("en",)), timeout_seconds=5)

    assert failure.value.code == "OCR_RESOURCE_EXHAUSTED"
    assert failure.value.retryable is True


def test_paddle_reuses_a_model_and_rebuilds_it_after_failure(tmp_path: Path) -> None:
    image_path = tmp_path / "fixture.png"
    image_path.touch()

    class FailingPaddle(FakePaddle):
        fail = False

        def ocr(self, path: str, *, cls: bool) -> list[Any]:
            if self.fail:
                raise RuntimeError("inference failed")
            return super().ocr(path, cls=cls)

    created: list[FailingPaddle] = []

    def factory(**options: Any) -> FailingPaddle:
        del options
        model = FailingPaddle([])
        created.append(model)
        return model

    adapter = PaddleOcrEngine(factory=factory)
    configuration = OcrConfiguration(("ko",))
    adapter.run(image_path, configuration)
    adapter.run(image_path, configuration)
    assert len(created) == 1

    created[0].fail = True
    with pytest.raises(OcrEngineError, match="execution failed"):
        adapter.run(image_path, configuration)
    adapter.run(image_path, configuration)
    assert len(created) == 2


def test_default_adapter_loads_pinned_manifest_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "models"
    detection = root / "official_models" / "det"
    recognition = root / "official_models" / "rec-ko"
    detection.mkdir(parents=True)
    recognition.mkdir(parents=True)
    (detection / "inference.json").write_text("detection", encoding="utf-8")
    (recognition / "inference.json").write_text("recognition", encoding="utf-8")
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "ocr_version": "PP-OCRv5",
                "detection": {
                    "name": "det",
                    "directory": "official_models/det",
                    "sha256": _model_digest(detection),
                },
                "recognition": {
                    "ko": {
                        "name": "rec-ko",
                        "directory": "official_models/rec-ko",
                        "sha256": _model_digest(recognition),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PADDLE_OCR_MODEL_ROOT", str(root))
    captured: dict[str, Any] = {}
    adapter = PaddleOcrEngine()

    def factory(**options: Any) -> FakePaddle:
        captured.update(options)
        return FakePaddle([])

    adapter._factory = factory
    image = tmp_path / "fixture.png"
    image.touch()
    result = adapter.run(
        image,
        OcrConfiguration(
            ("ko",),
            {
                "text_detection_model_dir": "/tmp/unpinned-detector",
                "text_recognition_model_dir": "/tmp/unpinned-recognizer",
            },
        ),
    )

    assert captured["text_detection_model_dir"] == str(detection)
    assert captured["text_recognition_model_dir"] == str(recognition)
    assert result.metadata.model_versions["detection"] == (f"det@sha256:{_model_digest(detection)}")
    assert result.metadata.model_versions["recognition"] == (
        f"rec-ko@sha256:{_model_digest(recognition)}"
    )


def test_default_adapter_rejects_model_content_that_does_not_match_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "models"
    detection = root / "det"
    recognition = root / "rec"
    detection.mkdir(parents=True)
    recognition.mkdir()
    (detection / "model").write_text("changed", encoding="utf-8")
    (recognition / "model").write_text("valid", encoding="utf-8")
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "ocr_version": "PP-OCRv5",
                "detection": {"name": "det", "directory": "det", "sha256": "wrong"},
                "recognition": {
                    "ko": {
                        "name": "rec",
                        "directory": "rec",
                        "sha256": _model_digest(recognition),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PADDLE_OCR_MODEL_ROOT", str(root))
    image = tmp_path / "fixture.png"
    image.touch()

    with pytest.raises(ClassifiedOcrError) as failure:
        run_engine_bounded(PaddleOcrEngine(), image, OcrConfiguration(("ko",)), timeout_seconds=2)

    assert failure.value.code == "PADDLEOCR_FAILED"
    assert failure.value.retryable is False


@pytest.mark.parametrize(
    ("size", "side"),
    [
        ((2160, 3840), 800),  # A phone screenshot, as prepared: unchanged.
        ((1080, 9000), 800),  # A long scrolling capture.
        ((2000, 2000), 600),  # Square: same area, shorter side.
        ((3840, 2160), 800),
        ((1536, 2048), 692),  # A tablet.
    ],
)
def test_detection_memory_is_bounded_by_area(size: tuple[int, int], side: int) -> None:
    from apps.ocr.paddle import MAXIMUM_DETECTION_PIXELS, detection_side

    assert detection_side(*size, 800) == side
    shortest = side * min(size) / max(size)
    assert side * shortest <= MAXIMUM_DETECTION_PIXELS * 1.001


def test_a_square_image_is_detected_at_a_smaller_size(tmp_path: Path) -> None:
    from PIL import Image

    seen: list[dict[str, Any]] = []

    class Engine:
        def predict(self, path: str, **options: Any) -> list[Any]:
            seen.append(options)
            return []

    engine = PaddleOcrEngine(factory=lambda **options: Engine())
    for index, size in enumerate([(1080, 1920), (1000, 1000)]):
        path = tmp_path / f"{index}.png"
        Image.new("RGB", size, "white").save(path)
        engine.run(path, OcrConfiguration(("ko",)))
    assert seen == [{}, {"text_det_limit_side_len": 600}]


def test_the_worker_has_the_memory_recognition_is_allowed() -> None:
    import yaml
    from django.conf import settings

    compose = yaml.safe_load((settings.BASE_DIR / "docker-compose.yml").read_text())
    limit = compose["services"]["worker"]["deploy"]["resources"]["limits"]["memory"]
    assert limit == f"{settings.OCR_ENGINE_MEMORY_LIMIT_MB // 1024}g"
