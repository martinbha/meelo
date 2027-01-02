#!/bin/sh
# Score the packaged OCR engines on the Korean fixture screenshots, inside the
# release image: no network, read-only root, and the worker's own limits.
#
# Each screenshot takes about half a minute, so cards and banks are read at the
# same time. That needs four CPUs and 6 GB of memory.

set -eu

image="${1:?usage: $0 IMAGE[:TAG] [REPORT_DIRECTORY]}"
reports="${2:-ocr-accuracy}"
root="$(cd "$(dirname "$0")/.." && pwd)"
container="meelo-ocr-accuracy-$$"

trap 'docker rm --force "$container-cards" "$container-banks" >/dev/null 2>&1 || true' EXIT HUP INT TERM
mkdir -p "$reports"

score() {
    docker run --rm --name "$container-$1" \
        --network none \
        --read-only \
        --cpus 2 \
        --memory 3g \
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
        --institutions "$2" \
        >"$reports/$1.json"
}

score cards hyundai_card,kb_card,samsung_card &
cards=$!
score banks kakao_bank,kb_bank,shinhan_bank,toss_bank &
banks=$!

result=0
wait "$cards" || result=1
wait "$banks" || result=1
exit "$result"
