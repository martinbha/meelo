# Changelog

## Unreleased

### Added

- Track monthly spending from KB Kookmin, Hyundai and Samsung card screenshots with batch uploads, automatic categorization, duplicate warnings and category budgets ([#422](https://github.com/martinbha/meelo/pull/422)).

### Security

- Encrypt uploaded filenames, count login failures per client address, and stop CSV exports running as formulas ([#423](https://github.com/martinbha/meelo/pull/423)).
- Resume interrupted key rotations and keep category rules working after a search-key rotation ([#423](https://github.com/martinbha/meelo/pull/423)).
- Share two-factor attempt limits across workers and prevent simultaneous reuse of a verification code ([#421](https://github.com/martinbha/meelo/pull/421)).
- Preserve enrolled two-factor devices and recovery codes in encrypted application backups ([#419](https://github.com/martinbha/meelo/pull/419)).
- Run offline OCR within the worker memory budget using patched runtime dependencies ([#415](https://github.com/martinbha/meelo/pull/415)).

### Fixed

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
