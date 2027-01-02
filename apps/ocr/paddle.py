from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from time import perf_counter
from typing import Any

from PIL import Image

from .contracts import (
    BoundingBox,
    EngineMetadata,
    OcrConfiguration,
    OcrConfigurationError,
    OcrEngine,
    OcrEngineError,
    OcrRunResult,
    OcrToken,
)

PADDLE_LANGUAGES = frozenset({"en", "ko"})
LANGUAGE_MODEL_NAMES = {"en": "en", "ko": "korean"}
MODEL_MANIFEST_NAME = "manifest.json"
MODEL_ROOT_ENV = "PADDLE_OCR_MODEL_ROOT"
# Server detector's upstream `min` default can turn a short-side screenshot
# into an enormous image (for example, 900x240 becomes 2760x736). Cap the
# longest detector side instead; a 1080x1920 source doubled by preprocessing
# is bounded to 450x800.
DEFAULT_TEXT_DET_LIMIT_SIDE_LEN = 800
DEFAULT_TEXT_DET_LIMIT_TYPE = "max"
#: Most pixels the detector may be given. Its memory follows the area, not the
#: longest side: 450x800 takes about 2 GB, and 800x800 would take nearly twice
#: that. Squarer images are reduced further, to stay inside the worker's limit.
MAXIMUM_DETECTION_PIXELS = 450 * 800
DEFAULT_OCR_CPU_THREADS = 2


def detection_side(width: int, height: int, configured: int) -> int:
    """The longest side to detect at, so that the area stays within its limit."""

    longest, shortest = max(width, height), max(min(width, height), 1)
    return min(configured, int((MAXIMUM_DETECTION_PIXELS * longest / shortest) ** 0.5))


def _detection_override(image_path: Path, options: Mapping[str, Any]) -> dict[str, int]:
    """What to change for this one image. Empty for an ordinary phone screenshot."""

    if options["text_det_limit_type"] != "max":
        return {}
    configured = int(options["text_det_limit_side_len"])
    try:
        with Image.open(image_path) as image:
            side = detection_side(image.width, image.height, configured)
    except OSError:
        # Unreadable here is unreadable to the engine too, which reports it.
        return {}
    return {"text_det_limit_side_len": side} if side < configured else {}


@dataclass(frozen=True, slots=True)
class PaddleModelAssets:
    detection_name: str
    detection_dir: Path
    detection_digest: str
    recognition_name: str
    recognition_dir: Path
    recognition_digest: str
    ocr_version: str

    @property
    def versions(self) -> dict[str, str]:
        return {
            "ocr": self.ocr_version,
            "detection": f"{self.detection_name}@sha256:{self.detection_digest}",
            "recognition": f"{self.recognition_name}@sha256:{self.recognition_digest}",
        }


def _local_assets(language: str) -> PaddleModelAssets:
    configured = os.environ.get(MODEL_ROOT_ENV, "")
    root = Path(configured) if configured else Path("/nonexistent/paddle-models")
    try:
        payload = json.loads((root / MODEL_MANIFEST_NAME).read_text(encoding="utf-8"))
        detection = payload["detection"]
        recognition = payload["recognition"][language]
        assets = PaddleModelAssets(
            detection_name=str(detection["name"]),
            detection_dir=root / str(detection["directory"]),
            detection_digest=str(detection["sha256"]),
            recognition_name=str(recognition["name"]),
            recognition_dir=root / str(recognition["directory"]),
            recognition_digest=str(recognition["sha256"]),
            ocr_version=str(payload["ocr_version"]),
        )
    except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise OcrEngineError(
            "Pinned PaddleOCR model assets are missing or invalid.",
            code="PADDLEOCR_FAILED",
            retryable=False,
        ) from exc
    if (
        not assets.detection_dir.is_dir()
        or not assets.recognition_dir.is_dir()
        or _model_digest(assets.detection_dir) != assets.detection_digest
        or _model_digest(assets.recognition_dir) != assets.recognition_digest
    ):
        raise OcrEngineError(
            "Pinned PaddleOCR model assets are missing or invalid.",
            code="PADDLEOCR_FAILED",
            retryable=False,
        )
    return assets


def _model_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    files = sorted(
        path for path in directory.rglob("*") if path.is_file() and ".cache" not in path.parts
    )
    if not files:
        return ""
    for path in files:
        digest.update(path.relative_to(directory).as_posix().encode())
        digest.update(b"\0")
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()


def _package_version(package: str) -> str:
    try:
        return version(package)
    except PackageNotFoundError:
        return "unavailable"


def _default_factory(**options: Any) -> Any:
    os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
    try:
        from paddleocr import PaddleOCR  # type: ignore[import-untyped]
    except (ImportError, OSError) as exc:
        raise OcrConfigurationError(
            "PaddleOCR is unavailable; install the local Paddle runtime and models."
        ) from exc
    try:
        return PaddleOCR(**options)
    except MemoryError:
        raise
    except Exception as exc:
        raise OcrEngineError(
            "PaddleOCR model initialization failed.",
            code="PADDLEOCR_FAILED",
            retryable=False,
        ) from exc


def _box(points: Sequence[Sequence[float]]) -> BoundingBox:
    if len(points) < 2:
        raise OcrConfigurationError("PaddleOCR returned an invalid token boundary.")
    xs = [max(0, round(point[0])) for point in points]
    ys = [max(0, round(point[1])) for point in points]
    return BoundingBox(min(xs), min(ys), max(xs), max(ys))


def _result_mapping(page: Any) -> Mapping[str, Any] | None:
    if isinstance(page, Mapping):
        return page
    serialized = getattr(page, "json", None)
    if isinstance(serialized, Mapping):
        result = serialized.get("res", serialized)
        return result if isinstance(result, Mapping) else None
    return None


def _normalized_tokens(output: Any) -> tuple[OcrToken, ...]:
    tokens: list[OcrToken] = []
    pages = output or []
    for page in pages:
        mapping = _result_mapping(page)
        if mapping is not None:
            for text, confidence, points in zip(
                mapping.get("rec_texts", ()),
                mapping.get("rec_scores", ()),
                mapping.get("rec_polys", ()),
                strict=True,
            ):
                tokens.append(
                    OcrToken(
                        text=str(text),
                        confidence=max(0.0, min(1.0, float(confidence))),
                        bounding_box=_box(points),
                    )
                )
            continue
        for item in page or []:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            points, recognition = item
            if not isinstance(recognition, (list, tuple)) or len(recognition) != 2:
                continue
            text, confidence = recognition
            tokens.append(
                OcrToken(
                    text=str(text),
                    confidence=max(0.0, min(1.0, float(confidence))),
                    bounding_box=_box(points),
                )
            )
    return tuple(tokens)


def _json_safe_output(output: Any) -> Any:
    if isinstance(output, Mapping):
        return {str(key): _json_safe_output(value) for key, value in output.items()}
    if isinstance(output, (list, tuple)):
        return [_json_safe_output(value) for value in output]
    serialized = getattr(output, "json", None)
    if isinstance(serialized, Mapping):
        return _json_safe_output(serialized.get("res", serialized))
    to_list = getattr(output, "tolist", None)
    if callable(to_list):
        return _json_safe_output(to_list())
    if isinstance(output, str | int | float | bool) or output is None:
        return output
    return str(output)


class PaddleOcrEngine(OcrEngine):
    engine_name = "paddleocr"

    def __init__(self, *, factory: Callable[..., Any] = _default_factory) -> None:
        self._factory = factory
        self._requires_local_assets = factory is _default_factory
        self._engines: dict[str, Any] = {}

    def _cached_engine(self, options: dict[str, Any]) -> tuple[str, Any]:
        cache_key = json.dumps(options, sort_keys=True, separators=(",", ":"))
        if cache_key not in self._engines:
            self._engines[cache_key] = self._factory(**options)
        return cache_key, self._engines[cache_key]

    def _runtime_options(self, configuration: OcrConfiguration) -> dict[str, Any]:
        self.validate_configuration(configuration)
        if len(configuration.languages) != 1:
            raise OcrConfigurationError("PaddleOCR runs require exactly one model language.")
        options = dict(configuration.options)
        language = configuration.languages[0]
        options.setdefault("lang", LANGUAGE_MODEL_NAMES[language])
        options.setdefault("use_doc_orientation_classify", False)
        options.setdefault("use_doc_unwarping", False)
        options.setdefault("use_textline_orientation", False)
        options.setdefault("enable_mkldnn", False)
        options.setdefault("cpu_threads", DEFAULT_OCR_CPU_THREADS)
        options.setdefault("text_det_limit_side_len", DEFAULT_TEXT_DET_LIMIT_SIDE_LEN)
        options.setdefault("text_det_limit_type", DEFAULT_TEXT_DET_LIMIT_TYPE)
        assets = _local_assets(language) if self._requires_local_assets else None
        if assets is not None:
            options["ocr_version"] = assets.ocr_version
            options["text_detection_model_name"] = assets.detection_name
            options["text_detection_model_dir"] = str(assets.detection_dir)
            options["text_recognition_model_name"] = assets.recognition_name
            options["text_recognition_model_dir"] = str(assets.recognition_dir)
        return options

    def prepare(self, configuration: OcrConfiguration) -> None:
        """Initialize the process-local model before a bounded child is forked."""

        self._cached_engine(self._runtime_options(configuration))

    def reset(self, configuration: OcrConfiguration) -> None:
        """Discard a model after a failed child run so the next run rebuilds it."""

        options = self._runtime_options(configuration)
        cache_key = json.dumps(options, sort_keys=True, separators=(",", ":"))
        self._engines.pop(cache_key, None)

    @property
    def metadata(self) -> EngineMetadata:
        return EngineMetadata(
            engine="paddleocr",
            engine_version=_package_version("paddleocr"),
            model_versions={"paddlepaddle": _package_version("paddlepaddle")},
        )

    @property
    def supported_languages(self) -> frozenset[str]:
        return PADDLE_LANGUAGES

    def run(self, image_path: Path, configuration: OcrConfiguration) -> OcrRunResult:
        if not image_path.is_file():
            raise OcrConfigurationError("The PaddleOCR input image does not exist.")
        options = self._runtime_options(configuration)
        language = configuration.languages[0]
        assets = _local_assets(language) if self._requires_local_assets else None
        cache_key, engine = self._cached_engine(options)
        started = perf_counter()
        try:
            predict = getattr(engine, "predict", None)
            output = (
                predict(str(image_path), **_detection_override(image_path, options))
                if callable(predict)
                else engine.ocr(str(image_path), cls=False)
            )
        except MemoryError:
            self._engines.pop(cache_key, None)
            # Let the bounded runner preserve its resource-exhaustion code.
            raise
        except Exception as exc:
            self._engines.pop(cache_key, None)
            raise OcrEngineError(
                "PaddleOCR execution failed.", code="PADDLEOCR_FAILED", retryable=True
            ) from exc
        duration_ms = round((perf_counter() - started) * 1000)
        metadata = EngineMetadata(
            engine="paddleocr",
            engine_version=_package_version("paddleocr"),
            model_versions={
                "paddlepaddle": _package_version("paddlepaddle"),
                "ocr": str(options.get("ocr_version", "PP-OCRv5")),
                "language": str(options["lang"]),
                **(assets.versions if assets is not None else {}),
            },
        )
        return OcrRunResult(
            tokens=_normalized_tokens(output),
            metadata=metadata,
            configuration=configuration,
            duration_ms=duration_ms,
            raw_output=json.dumps(
                _json_safe_output(output), ensure_ascii=False, separators=(",", ":")
            ),
        )
