FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.5.30 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    PADDLE_OCR_MODEL_ROOT="/opt/meelo/paddle-models" \
    PADDLE_PDX_CACHE_HOME="/opt/meelo/paddle-models" \
    PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True" \
    TESSDATA_PREFIX="/usr/share/tesseract-ocr/5/tessdata"

WORKDIR /app

RUN apt-get update \
    && apt-get install --no-install-recommends -y libgl1 tesseract-ocr tesseract-ocr-eng tesseract-ocr-kor \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY scripts/provision_paddle_models.py ./scripts/provision_paddle_models.py
RUN uv run --no-sync python scripts/provision_paddle_models.py "$PADDLE_OCR_MODEL_ROOT"
COPY scripts/smoke_test_ocr.py ./scripts/smoke_test_ocr.py

COPY config ./config
COPY apps ./apps
COPY templates ./templates
COPY static ./static
COPY manage.py ./manage.py

RUN DJANGO_SETTINGS_MODULE=config.settings.base uv run --no-sync python manage.py collectstatic --noinput

# A fixed identity, because the shared tmpfs volume, the master-key file, and the
# backup directory all have to be owned by it from outside the image.
RUN addgroup --system --gid 10001 app && adduser --system --uid 10001 --ingroup app app \
    && chown -R app:app /app

USER app

CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000"]
