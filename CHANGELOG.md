# Changelog

## Unreleased

### Added

- Confirm transactions so they count in account balances: on accepting a row, on saving an entry, one at a time, or all drafts at once.
- Show net worth, turn category rules on or off, manage merchant aliases, and correct the dates of a confirmed transaction.
- Record a debit-card purchase or card payment seen on two screens as one transaction.
- Point out a screenshot that shows the same screen as an earlier upload.
- Show what is left to pay on a card statement, with fees, interest and later refunds.
- List money in that no purchase claims, and check the audit log for tampering on request and weekly.

- Keep original screenshots encrypted until they are reviewed or their chosen period ends, and restore a missing one by uploading it again ([#424](https://github.com/martinbha/meelo/pull/424)).
- Record card statement totals and due dates, and compare them with recorded purchases and payments ([#424](https://github.com/martinbha/meelo/pull/424)).
- Track installment purchases through payments, early payoff and cancellation without counting them as spending twice ([#424](https://github.com/martinbha/meelo/pull/424)).
- Show ledger entries, source rows, matches and category history on each transaction ([#424](https://github.com/martinbha/meelo/pull/424)).
- Roll subcategories up into their parents in the category report, and add a month-by-month income and spending trend ([#424](https://github.com/martinbha/meelo/pull/424)).
- Set opening balances and account suffixes, create a card's liability account inline, and archive categories ([#424](https://github.com/martinbha/meelo/pull/424)).
- Apply category rules, including partial names, to manual transactions as well as imported ones ([#424](https://github.com/martinbha/meelo/pull/424)).

- Track monthly spending from KB Kookmin, Hyundai and Samsung card screenshots with batch uploads, automatic categorization, duplicate warnings and category budgets ([#422](https://github.com/martinbha/meelo/pull/422)).

### Security

- Keep the reason for a correction or deletion encrypted with the transaction instead of readable in the audit log.
- Ask for the password again before deleting a transaction ([#424](https://github.com/martinbha/meelo/pull/424)).
- Stop the admin from creating records it cannot encrypt ([#424](https://github.com/martinbha/meelo/pull/424)).

- Encrypt uploaded filenames, count login failures per client address, and stop CSV exports running as formulas ([#423](https://github.com/martinbha/meelo/pull/423)).
- Resume interrupted key rotations and keep category rules working after a search-key rotation ([#423](https://github.com/martinbha/meelo/pull/423)).
- Share two-factor attempt limits across workers and prevent simultaneous reuse of a verification code ([#421](https://github.com/martinbha/meelo/pull/421)).
- Preserve enrolled two-factor devices and recovery codes in encrypted application backups ([#419](https://github.com/martinbha/meelo/pull/419)).
- Run offline OCR within the worker memory budget using patched runtime dependencies ([#415](https://github.com/martinbha/meelo/pull/415)).

### Fixed

- Count subcategory spending against a parent category's budget.
- Keep corrected rows in the review queue until they are accepted.
- Refuse a transfer whose two rows show different amounts instead of dropping the difference.
- Show transactions a page at a time.
- Read full-size phone screenshots without exhausting the worker, which now needs 3 GB of memory ([#424](https://github.com/martinbha/meelo/pull/424)).
- Highlight the right rows on a reviewed screenshot, including under the production content security policy ([#424](https://github.com/martinbha/meelo/pull/424)).
- Read a screenshot as the type its reviewer chose, even when its markings say otherwise ([#424](https://github.com/martinbha/meelo/pull/424)).
- Create the first master key on a fresh installation with `docker compose run --rm init-key` ([#424](https://github.com/martinbha/meelo/pull/424)).
- Report a worker as unhealthy when it stops taking jobs, not only when the database is unreachable ([#424](https://github.com/martinbha/meelo/pull/424)).

- Start the Compose stack healthy, with writable uploads and working migrations and backups ([#423](https://github.com/martinbha/meelo/pull/423)).
- Apply the newest category rule, and keep categories chosen by hand ([#423](https://github.com/martinbha/meelo/pull/423)).
- Accept a failed or deleted screenshot again, and stop retrying one that always crashes the worker ([#423](https://github.com/martinbha/meelo/pull/423)).
- Record a new transaction when a deleted row is accepted again ([#423](https://github.com/martinbha/meelo/pull/423)).
- Keep reconciliation links consistent when a transaction is deleted ([#420](https://github.com/martinbha/meelo/pull/420)).
- Show readable account, card and category names in financial selectors ([#418](https://github.com/martinbha/meelo/pull/418)).
- Prevent conflicting transactions from merging when approval codes are reused ([#417](https://github.com/martinbha/meelo/pull/417)).
- Display balances and reports in the correct currency units ([#416](https://github.com/martinbha/meelo/pull/416)).
- Save and edit manual amounts using the precision of each currency ([#413](https://github.com/martinbha/meelo/pull/413)).
- Return the intended error responses for invalid requests and domain errors ([#412](https://github.com/martinbha/meelo/pull/412)).
- Preserve decrypted values and search indexes when editing transaction drafts ([#414](https://github.com/martinbha/meelo/pull/414)).

## 0.1.0 — 2026-08-20

Initial MVP release candidate.

### Delivered

- private screenshot upload, bounded local OCR, parser selection, and review workflow;
- encrypted financial fields with key provisioning, rotation, and plaintext auditing;
- owner-scoped reconciliation, ledger posting, reporting, and expiring exports;
- PostgreSQL least-privilege roles, migration drift checks, backup tooling, and CI quality/security gates;
- container resource limits, health checks, TLS/header hardening, and static asset collection.

### Deferred by design

- managed OCR or cloud storage integrations;
- multi-tenant administration and organisation-wide reporting;
- asynchronous broker infrastructure beyond the database-backed worker;
- production deployment evidence for backup/restore and key-rotation drills.

The deferred items are intentionally out of scope for 0.1.0 and must not be
described as supported features.
