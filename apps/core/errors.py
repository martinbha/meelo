from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final


@dataclass(frozen=True, slots=True)
class ErrorDefinition:
    """The safe public meaning of one persisted application error code."""

    message: str
    recovery_hint: str
    status_code: int = 400
    retryable: bool = False


ERROR_CATALOGUE: Final[Mapping[str, ErrorDefinition]] = MappingProxyType(
    {
        "APPLICATION_ERROR": ErrorDefinition(
            "The request could not be completed.", "Try again or contact an operator."
        ),
        "UNKNOWN_ERROR": ErrorDefinition(
            "Something went wrong while completing the request.",
            "Try again. If the problem continues, contact an operator.",
            status_code=500,
        ),
        "INVALID_REQUEST": ErrorDefinition(
            "The request could not be accepted.", "Check the submitted information and try again."
        ),
        "RESOURCE_NOT_FOUND": ErrorDefinition(
            "The requested item could not be found.",
            "Return to the previous page and try again.",
            status_code=404,
        ),
        "FORBIDDEN": ErrorDefinition(
            "You do not have permission to perform that action.",
            "Sign in with the account that owns the item.",
            status_code=403,
        ),
        "CONFLICT": ErrorDefinition(
            "The item changed before the action completed.",
            "Reload the page and try again.",
            status_code=409,
        ),
        "INTERNAL_SERVER_ERROR": ErrorDefinition(
            "An unexpected error occurred.",
            "Try again. If the problem continues, contact an operator.",
            status_code=500,
        ),
        "DUPLICATE_UPLOAD": ErrorDefinition(
            "This screenshot was already uploaded.",
            "Open the existing upload or choose a different screenshot.",
        ),
        "FILE_TOO_LARGE": ErrorDefinition(
            "The screenshot is larger than the allowed limit.",
            "Choose a smaller screenshot and try again.",
        ),
        "INVALID_FILE_TYPE": ErrorDefinition(
            "The screenshot format or declared content type is not supported.",
            "Use a PNG, JPEG, or WebP screenshot.",
        ),
        "IMAGE_DECODE_FAILED": ErrorDefinition(
            "The screenshot could not be read.",
            "Export the screenshot again and upload the new copy.",
        ),
        "IMAGE_DIMENSIONS_TOO_LARGE": ErrorDefinition(
            "The screenshot dimensions exceed the safe limit.", "Crop the screenshot and try again."
        ),
        "TEMP_STORAGE_FAILED": ErrorDefinition(
            "The screenshot could not be stored safely.",
            "Try again. If the problem continues, contact an operator.",
            retryable=True,
        ),
        "CLEANUP_FAILED": ErrorDefinition(
            "The temporary screenshot could not be removed.",
            "Contact an operator to check storage cleanup.",
        ),
        "DOCUMENT_NOT_FOUND": ErrorDefinition(
            "The document could not be found.",
            "Return to the upload list and try again.",
            status_code=404,
        ),
        "DOCUMENT_PROCESSING_FAILED": ErrorDefinition(
            "The document could not be processed.", "Try processing the screenshot again."
        ),
        "SOURCE_UNAVAILABLE": ErrorDefinition(
            "The original screenshot is no longer stored.",
            "Upload the same file again to restore it.",
            status_code=409,
        ),
        "TEMP_PATH_INVALID": ErrorDefinition(
            "The stored screenshot is unavailable.", "Upload the screenshot again."
        ),
        "TEMP_FILE_MISSING": ErrorDefinition(
            "The stored screenshot is unavailable.", "Upload the screenshot again."
        ),
        "UNSUPPORTED_TASK": ErrorDefinition(
            "The processing request is not supported by this worker.",
            "Contact an operator to update the application containers.",
        ),
        "UNHANDLED_ERROR": ErrorDefinition(
            "The document could not be processed.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "TASK_TIMEOUT": ErrorDefinition(
            "Document processing took too long.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "WORKER_LOST": ErrorDefinition(
            "Processing stopped unexpectedly each time it was tried.",
            "Upload a smaller or cropped copy of the screenshot, or contact an operator.",
        ),
        "OCR_CONFIGURATION_INVALID": ErrorDefinition(
            "Text recognition is not configured for this screenshot.",
            "Contact an operator to check the recognition configuration.",
        ),
        "LANGUAGE_PACK_MISSING": ErrorDefinition(
            "Text recognition could not load its language data.",
            "Contact an operator to install the required language data.",
        ),
        "OCR_ENGINE_FAILED": ErrorDefinition(
            "Text recognition could not read the screenshot.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "OCR_ENGINE_CRASHED": ErrorDefinition(
            "Text recognition stopped unexpectedly.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "OCR_ENGINE_TIMEOUT": ErrorDefinition(
            "Text recognition took too long.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "OCR_RESOURCE_EXHAUSTED": ErrorDefinition(
            "Text recognition exceeded the worker's memory limit.",
            "Try a smaller or less-detailed screenshot, or ask an operator to "
            "review worker capacity.",
            retryable=True,
        ),
        "OCR_ALL_ENGINES_FAILED": ErrorDefinition(
            "Text recognition could not read the screenshot.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "OCR_PARSE_HANDOFF_FAILED": ErrorDefinition(
            "The recognized text could not be prepared for review.",
            "Try processing the screenshot again.",
        ),
        "OCR_TIMEOUT": ErrorDefinition(
            "Text recognition took too long.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "ENGINE_TIMEOUT": ErrorDefinition(
            "Text recognition took too long.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "PADDLEOCR_FAILED": ErrorDefinition(
            "One text-recognition engine could not read the screenshot.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "TESSERACT_FAILED": ErrorDefinition(
            "One text-recognition engine could not read the screenshot.",
            "Try processing the screenshot again.",
            retryable=True,
        ),
        "NO_TEXT_DETECTED": ErrorDefinition(
            "No readable text was found in the screenshot.",
            "Upload a clearer or uncropped screenshot.",
        ),
        "PARSER_FAILED": ErrorDefinition(
            "The screenshot format could not be interpreted.",
            "Upload a supported screenshot and try again.",
        ),
        "PARSER_NOT_FOUND": ErrorDefinition(
            "This screenshot format is not supported yet.",
            "Upload a supported screenshot or contact an operator.",
        ),
        "RETRYABLE_ERROR": ErrorDefinition(
            "The document could not be processed yet.",
            "The system will try again automatically.",
            retryable=True,
        ),
        "PERMANENT_ERROR": ErrorDefinition(
            "The document could not be processed.",
            "Upload a new screenshot or contact an operator.",
        ),
        "DATABASE_CONNECTION_FAILED": ErrorDefinition(
            "The service is temporarily unavailable.",
            "Try again shortly.",
            status_code=503,
            retryable=True,
        ),
        "DATABASE_POOL_EXHAUSTED": ErrorDefinition(
            "The service is temporarily busy.",
            "Try again shortly.",
            status_code=503,
            retryable=True,
        ),
        "DATABASE_WRITE_FAILED": ErrorDefinition(
            "The change could not be saved.", "Try again shortly.", retryable=True
        ),
        "DECRYPTION_FAILED": ErrorDefinition(
            "The protected data could not be read.",
            "Try again. If the problem continues, contact an operator.",
            retryable=True,
        ),
        "ENCRYPTION_FAILED": ErrorDefinition(
            "The protected data could not be saved.",
            "Try again. If the problem continues, contact an operator.",
            retryable=True,
        ),
        "OBSERVATION_IMPORT_FAILED": ErrorDefinition(
            "The recognized rows could not be prepared for review.",
            "Try processing the screenshot again.",
        ),
        "OBSERVATION_ACTION_INVALID": ErrorDefinition(
            "That review action is not available for this row.",
            "Reload the review queue and try again.",
        ),
        "REPROCESS_NOT_ALLOWED": ErrorDefinition(
            "This screenshot cannot be processed again.",
            "Upload the screenshot again if a new result is needed.",
        ),
        "RECONCILIATION_INVALID": ErrorDefinition(
            "That reconciliation action cannot be completed.",
            "Reload the reconciliation queue and try again.",
        ),
        "POSTING_BLOCKED": ErrorDefinition(
            "This transaction needs more detail before it can be confirmed.",
            "Edit the transaction, then confirm it.",
            status_code=409,
        ),
        "CURRENCY_MISMATCH": ErrorDefinition(
            "The amounts use different currencies.", "Choose values with the same currency."
        ),
        "INVALID_CURRENCY": ErrorDefinition(
            "The currency is not supported.", "Choose a supported currency and try again."
        ),
        "INVALID_MONEY": ErrorDefinition(
            "The amount is not valid.", "Enter a whole amount in the smallest currency unit."
        ),
        "INVALID_DATE": ErrorDefinition(
            "The date is not valid.", "Enter a valid transaction date."
        ),
        "INVALID_DATE_CONTEXT": ErrorDefinition(
            "The date could not be resolved.", "Correct the date in the review form."
        ),
        "BLIND_INDEX_FAILED": ErrorDefinition(
            "The protected search value could not be prepared.",
            "Try again. If the problem continues, contact an operator.",
        ),
        "INVALID_CIPHERTEXT": ErrorDefinition(
            "The protected data could not be verified.",
            "Contact an operator to check the protected data.",
        ),
        "MALFORMED_PAYLOAD": ErrorDefinition(
            "The protected value is not valid.",
            "Try again. If the problem continues, contact an operator.",
        ),
        "KEY_MANAGEMENT_FAILED": ErrorDefinition(
            "Protected data is temporarily unavailable.",
            "Contact an operator to check key configuration.",
        ),
        "BACKUP_FAILED": ErrorDefinition(
            "The backup could not be created or read.", "Check the backup settings and try again."
        ),
        "EXPORT_FAILED": ErrorDefinition(
            "The export could not be created or read.", "Check the export request and try again."
        ),
    }
)


def definition_for(code: str | None) -> ErrorDefinition:
    """Return a catalogue entry, safely handling blank and unknown codes."""

    normalized = str(code or "").strip().upper()
    return ERROR_CATALOGUE.get(normalized, ERROR_CATALOGUE["UNKNOWN_ERROR"])


def public_error_message(code: str | None) -> str:
    return definition_for(code).message


def recovery_hint(code: str | None) -> str:
    return definition_for(code).recovery_hint


class ApplicationError(Exception):
    """An expected application failure with safe public rendering."""

    code = "APPLICATION_ERROR"
    status_code = 400

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    @property
    def public_message(self) -> str:
        return public_error_message(self.code)

    @property
    def public_recovery_hint(self) -> str:
        return recovery_hint(self.code)

    @property
    def public_details(self) -> dict[str, Any]:
        """Only explicitly approved structured data may leave the error boundary."""

        return {}


class InvalidRequestError(ApplicationError):
    code = "INVALID_REQUEST"
    status_code = 400


class ResourceNotFoundError(ApplicationError):
    code = "RESOURCE_NOT_FOUND"
    status_code = 404


class ForbiddenError(ApplicationError):
    code = "FORBIDDEN"
    status_code = 403


class ConflictError(ApplicationError):
    code = "CONFLICT"
    status_code = 409


class InternalServerError(ApplicationError):
    code = "INTERNAL_SERVER_ERROR"
    status_code = 500
