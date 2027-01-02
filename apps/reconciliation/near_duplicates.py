"""Uploads that show the same screen twice without being the same file.

The image hash alone cannot decide this. Finance screens are mostly white space
in the same layout, so two different days of one bank app hash almost alike. It
is used to shortlist, and the rows read from both screens decide: near-identical
means it looks alike *and* lists nearly the same dates and amounts.

Nothing is merged or hidden. The link is shown to the reviewer, who can reject
the second copy.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from django.db.models import Q

from apps.observations.models import ImportedObservation
from apps.observations.review import decrypt_observation
from apps.processing.models import SourceDocument

from .images import (
    PerceptualHashError,
    find_similar,
    near_duplicate_detection_enabled,
    perceptual_hash,
)
from .models import NearDuplicateDocument
from .services import record_near_duplicates

#: Share of rows two screens must have in common, counting repeats.
MINIMUM_SHARED_ROWS = 0.8


def remember_image(document: SourceDocument, path: Path) -> None:
    """Keep the picture's hash, which outlives the picture."""

    if not near_duplicate_detection_enabled():
        return
    try:
        document.perceptual_hash = perceptual_hash(path)
    except PerceptualHashError:
        return
    document.save(update_fields=["perceptual_hash"])


def _rows(document_id: Any, *, user: Any, data_key: bytes) -> Counter[tuple[Any, ...]]:
    return Counter(
        (
            row.occurred_at,
            row.direction,
            row.currency,
            decrypt_observation(row, user=user, data_key=data_key).amount_minor,
        )
        for row in ImportedObservation.objects.filter(
            source_document_id=document_id, user_id=user.pk
        )
    )


def link_near_duplicates(
    document: SourceDocument, *, data_key: bytes
) -> tuple[NearDuplicateDocument, ...]:
    """Link a newly read document to earlier uploads of the same screen."""

    NearDuplicateDocument.objects.filter(
        Q(document=document) | Q(similar_document=document)
    ).delete()
    if not document.perceptual_hash or not near_duplicate_detection_enabled():
        return ()
    user = document.user
    rows = _rows(document.pk, user=user, data_key=data_key)
    dates = {occurred_at for occurred_at, *_ in rows if occurred_at is not None}
    if not dates:
        return ()
    # Only screens sharing a date can share rows, which keeps the comparison off
    # the rest of the history.
    others = (
        SourceDocument.objects.filter(user=user, imported_observations__occurred_at__in=dates)
        .exclude(pk=document.pk)
        .exclude(processing_status=SourceDocument.Status.DELETED)
        .values_list("pk", "perceptual_hash")
        .distinct()
    )
    pairs = []
    for pair in find_similar(
        document_id=document.pk, image_hash=document.perceptual_hash, others=others
    ):
        theirs = _rows(pair.similar_document_id, user=user, data_key=data_key)
        if (rows & theirs).total() >= MINIMUM_SHARED_ROWS * (rows | theirs).total():
            pairs.append(pair)
    return record_near_duplicates(user=user, pairs=pairs)


def near_duplicates_of(document: SourceDocument) -> list[SourceDocument]:
    """The other uploads this one appears to repeat, newest first."""

    return list(
        SourceDocument.objects.filter(user_id=document.user_id)
        .filter(
            Q(near_duplicate_links__similar_document=document)
            | Q(near_duplicate_backlinks__document=document)
        )
        .exclude(processing_status=SourceDocument.Status.DELETED)
        .order_by("-uploaded_at")
        .distinct()
    )
