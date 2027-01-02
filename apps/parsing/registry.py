from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from .contracts import (
    DocumentMetadata,
    NormalizedToken,
    ParsedCardPayment,
    ParsedObservation,
    ParsedStatement,
    ParserMetadata,
    ParserSupport,
    ScreenshotParser,
)
from .institutions.base import InstitutionParser


class ParserSelectionError(RuntimeError):
    """No registered parser can satisfy an explicit selection."""


@dataclass(frozen=True, slots=True)
class ParserSelection:
    metadata: ParserMetadata
    support: ParserSupport
    observations: tuple[ParsedObservation, ...]
    statement: ParsedStatement | None = None
    card_payment: ParsedCardPayment | None = None


class ParserRegistry:
    def __init__(self, *, generic_parser: ScreenshotParser) -> None:
        self._generic = generic_parser
        self._parsers: dict[str, ScreenshotParser] = {generic_parser.metadata.name: generic_parser}

    def register(self, parser: ScreenshotParser) -> None:
        name = parser.metadata.name
        if name in self._parsers:
            raise ValueError(f"A parser named '{name}' is already registered.")
        self._parsers[name] = parser

    def parsers(self) -> tuple[ScreenshotParser, ...]:
        return tuple(self._parsers[name] for name in sorted(self._parsers))

    def select(
        self, document: DocumentMetadata, tokens: Sequence[NormalizedToken]
    ) -> tuple[ScreenshotParser, ParserSupport]:
        if document.manual_source_override:
            parser = self._parsers.get(document.manual_source_override)
            if parser is None:
                raise ParserSelectionError(
                    f"The requested parser '{document.manual_source_override}' is unavailable."
                )
            return parser, parser.supports(document, tokens)
        scored = [
            (parser.supports(document, tokens), parser)
            for parser in self._parsers.values()
            if parser is not self._generic
        ]
        supported = [(support, parser) for support, parser in scored if support.score > 0]
        if not supported:
            return self._generic, self._generic.supports(document, tokens)
        support, parser = min(
            supported,
            key=lambda item: (
                -item[0].score,
                item[1].metadata.name,
                item[1].metadata.version,
            ),
        )
        return parser, support

    def parse(
        self, document: DocumentMetadata, tokens: Sequence[NormalizedToken]
    ) -> ParserSelection:
        parser, support = self.select(document, tokens)
        observations = self._observations(parser, support, document, tokens)
        statement: ParsedStatement | None = None
        card_payment: ParsedCardPayment | None = None
        unbuilt = False
        if support.detected_source_type == "credit_card_statement":
            if isinstance(parser, InstitutionParser):
                statement = parser.build_statement(document, observations)
            unbuilt = statement is None
        elif support.detected_source_type == "credit_card_payment":
            if isinstance(parser, InstitutionParser):
                card_payment = parser.build_card_payment(observations)
            unbuilt = card_payment is None
        if unbuilt:
            # The screen could not be read as what it claims to be, so its rows
            # come from the generic parser, which makes no such claim.
            parser = self._generic
            support = parser.supports(document, tokens)
            observations = self._observations(parser, support, document, tokens)
        elif statement is not None:
            observations = statement.line_items
        return ParserSelection(parser.metadata, support, observations, statement, card_payment)

    @staticmethod
    def _observations(
        parser: ScreenshotParser,
        support: ParserSupport,
        document: DocumentMetadata,
        tokens: Sequence[NormalizedToken],
    ) -> tuple[ParsedObservation, ...]:
        """The parser's rows, each stamped with who read it and how sure it was."""

        metadata = parser.metadata
        return tuple(
            replace(
                observation,
                parser_name=metadata.name,
                parser_version=metadata.version,
                parser_support_score=support.score,
            )
            for observation in parser.parse(document, tokens)
        )
