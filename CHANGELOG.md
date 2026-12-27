# Changelog

## 1.2.7

- Keep the five newest integration database backups.
- Run backup retention only after all corrections are verified and a fresh scan finds no remaining correction candidates.
- Protect the backup created for the current correction; retain all backups when verification is incomplete or the correction fails.
- Report backup-cleanup problems in the integration status without changing a successful correction result.

## 1.2.6

- Recognize a meter replacement/reset when a negative absolute-state jump is followed by a positive Recorder-sum increase matching the new meter reading.
- Report recognized meter replacements separately as diagnostics; do not create a correction candidate from the transition.
- Keep the 450-liter-per-five-minute positive-outlier threshold.
- Automatically correct a positive outlier only when the absolute meter state and Recorder running sum both exceed the time-scaled threshold and agree within the configured tolerance.
- Retain non-matching positive sum jumps for manual review.
- Keep raw sensor states unchanged; update Recorder statistics through the Recorder API.
- Verify candidate uniqueness and eligibility before correction, create an SQLite online backup, and verify the resulting statistics afterward.

## 1.2.5

- Added automatic detection for extreme positive measurement jumps confirmed by both meter state and Recorder statistics.
- Added the 450-liter-per-five-minute threshold.

## 1.2.4

- Manual review for ambiguous positive sum jumps.
- Recorder-statistic correction and safety-audit workflow.
