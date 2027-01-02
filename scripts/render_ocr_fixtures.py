"""Draw the parser fixtures as phone screenshots, for the image-backed OCR gate.

The token fixtures already say what each synthetic screen contains and where.
Drawing them gives the engines real Korean pixels with known answers, and no
real financial data. Run on a machine with a Korean font, then commit the PNGs:

    uv run python -m scripts.render_ocr_fixtures --font /path/to/KoreanFont.ttc

Fixtures marked ``"quality": "low"`` are drawn faint, blurred and at half
resolution, as a compressed and forwarded screenshot would be.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

SOURCE = Path("tests/fixtures/parsers")
TARGET = Path("tests/fixtures/ocr_images")
INK, FAINT_INK, PAPER = (25, 25, 30), (120, 120, 125), (255, 255, 255)


def fitted_font(path: str, text: str, width: int, height: int) -> ImageFont.FreeTypeFont:
    """The largest size at which the text stays inside its box."""

    for size in range(height, 7, -1):
        font = ImageFont.truetype(path, size)
        left, top, right, bottom = font.getbbox(text)
        if right - left <= width and bottom - top <= height:
            return font
    raise ValueError("A fixture box is too small to draw.")


def render(fixture: dict[str, Any], font_path: str) -> Image.Image:
    document = fixture["document"]
    low = fixture.get("quality") == "low"
    size = (int(document["width"]), int(document["height"]))
    image = Image.new("RGB", size, PAPER)
    draw = ImageDraw.Draw(image)
    for token in fixture["tokens"]:
        left, top, right, bottom = token["bounds"]
        font = fitted_font(font_path, token["text"], right - left, bottom - top)
        draw.text(
            (left, (top + bottom) // 2),
            token["text"],
            font=font,
            fill=FAINT_INK if low else INK,
            anchor="lm",
        )
    if low:
        half = (size[0] // 2, size[1] // 2)
        image = image.resize(half, Image.Resampling.BILINEAR)
        image = image.resize(size, Image.Resampling.BILINEAR)
        image = image.filter(ImageFilter.GaussianBlur(0.6))
    return image


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--font", required=True)
    arguments = parser.parse_args()
    for path in sorted(SOURCE.glob("*/*.json")):
        target = (TARGET / path.relative_to(SOURCE)).with_suffix(".png")
        target.parent.mkdir(parents=True, exist_ok=True)
        fixture = json.loads(path.read_text(encoding="utf-8"))
        image = render(fixture, arguments.font).convert("L").quantize(32)
        image.save(target, format="PNG", optimize=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
