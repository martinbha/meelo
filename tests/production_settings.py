"""Production settings for a machine without Tesseract, for subprocess tests."""

from config.settings.production import *  # noqa: F403

OCR_VERIFY_TESSERACT_INSTALLATION = False
