#!/bin/sh
# Score the packaged OCR engines on the Korean fixture screenshots, inside the
# release image: no network, read-only root, and the worker's own limits.

set -eu

image="${1:?usage: $0 IMAGE[:TAG] [REPORT.json]}"
report="${2:-ocr-accuracy-report.json}"
root="$(cd "$(dirname "$0")/.." && pwd)"
container="meelo-ocr-accuracy-$$"

trap 'docker rm --force "$container" >/dev/null 2>&1 || true' EXIT HUP INT TERM

docker run --rm --name "$container" \
    --network none \
    --read-only \
    --cpus 2 \
    --memory 2g \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=128m,mode=1777 \
    --env PADDLE_PDX_CACHE_HOME=/tmp/paddlex-cache \
    --env XDG_CACHE_HOME=/tmp \
    --env OMP_NUM_THREADS=2 \
    --env MKL_NUM_THREADS=2 \
    --volume "$root/scripts/verify_ocr_accuracy.py:/app/scripts/verify_ocr_accuracy.py:ro" \
    --volume "$root/tests/fixtures:/fixtures:ro" \
    --volume "$root/tests/ocr_image_baselines.json:/baselines.json:ro" \
    --entrypoint python \
    "$image" \
    -m scripts.verify_ocr_accuracy \
    --fixtures /fixtures/parsers \
    --images /fixtures/ocr_images \
    --baseline /baselines.json \
    >"$report"
