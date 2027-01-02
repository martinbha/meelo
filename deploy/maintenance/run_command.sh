#!/bin/sh

set -eu

command_name="${1:?usage: $0 MANAGEMENT_COMMAND [ARGUMENT ...]}"
shift

case "$command_name" in
    cleanup_document_files|expire_document_retention|generate_reconciliation_candidates|\
    operational_status|process_document_jobs|prune_audit_events|purge_expired_exports|\
    recover_processing_jobs|rotate_encryption_keys|verify_audit_log)
        ;;
    *)
        echo "Unsupported scheduled management command: $command_name" >&2
        exit 64
        ;;
esac

project_dir="${MEELO_PROJECT_DIR:-/opt/finance-ocr}"
lock_dir="${MEELO_MAINTENANCE_LOCK_DIR:-/run/lock/finance-ocr}"
lock_file="$lock_dir/$command_name.lock"

mkdir -p "$lock_dir"
if ! command -v flock >/dev/null 2>&1; then
    echo "flock is required to run scheduled maintenance safely." >&2
    exit 127
fi
exec 9>"$lock_file"
if ! flock -n 9; then
    echo "Skipped $command_name: another run already holds $lock_file." >&2
    exit 0
fi

cd "$project_dir"
if [ "$command_name" = process_document_jobs ]; then
    # OCR needs the worker's memory limit. Inside `web` it could take the site
    # down with it.
    exec docker compose --profile processing run --rm --no-TTY worker \
        python manage.py "$command_name" "$@"
fi
exec docker compose exec --no-TTY web python manage.py "$command_name" "$@"
