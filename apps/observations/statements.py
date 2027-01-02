"""Keeping what a card statement says, beside the purchases it lists."""

from __future__ import annotations

from apps.core.encrypted_values import encode_money
from apps.core.value_objects import Money
from apps.instruments.models import PaymentInstrument
from apps.parsing.contracts import ParsedStatement, ParserMetadata
from apps.processing.models import SourceDocument

from .models import CardStatement


def store_statement(
    document: SourceDocument,
    parsed: ParsedStatement | None,
    *,
    parser: ParserMetadata,
    card: PaymentInstrument | None,
    data_key: bytes,
    key_version: int,
) -> CardStatement | None:
    """Record the statement this document turned out to be, if it is one.

    One document is one statement, so reading it again replaces what was read
    before. A document that no longer reads as a statement loses its record;
    rows already reviewed from it are kept.
    """

    if parsed is None:
        CardStatement.objects.filter(source_document=document).delete()
        return None
    statement = CardStatement.objects.filter(source_document=document).first() or CardStatement(
        user_id=document.user_id, source_document=document
    )
    statement.payment_instrument = card
    statement.period_start = parsed.period_start
    statement.period_end = parsed.period_end
    statement.due_date = parsed.due_date
    statement.currency = parsed.currency
    statement.parser_name = parser.name
    statement.parser_version = parser.version
    statement.encrypt_fields(
        {"total_encrypted": encode_money(Money(parsed.total_minor, parsed.currency))},
        key=data_key,
        key_version=key_version,
    )
    statement.save()
    return statement
