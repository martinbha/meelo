from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from django.conf import settings
from PIL import Image, ImageDraw

from .matching import MatchStatus, TokenGroup


def render_debug_overlay(
    image_path: Path,
    groups: Sequence[TokenGroup],
    output_path: Path,
) -> Path:
    if not settings.DEBUG:
        raise PermissionError("OCR debug overlays are disabled outside development.")
    colors = {
        MatchStatus.MATCHED: "#1f9d55",
        MatchStatus.UNMATCHED: "#d97706",
        MatchStatus.CONFLICT: "#dc2626",
    }
    with Image.open(image_path) as source:
        image = source.convert("RGB")
    draw = ImageDraw.Draw(image)
    for group in groups:
        box = group.region
        draw.rectangle(
            (box.left, box.top, box.right, box.bottom),
            outline=colors[group.status],
            width=2,
        )
        for token in group.tokens:
            token_box = token.bounding_box
            engine_color = "#2563eb" if token.engine == "paddleocr" else "#7c3aed"
            draw.rectangle(
                (token_box.left, token_box.top, token_box.right, token_box.bottom),
                outline=engine_color,
                width=1,
            )
            draw.text(
                (token_box.left, max(0, token_box.top - 10)),
                f"{token.engine} {token.confidence:.2f}",
                fill=engine_color,
            )
    output_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    image.save(output_path, format="PNG")
    return output_path
