# SI inventory reconciliation module (2026-12-02)

[中文](SI_INVENTORY_20261202.md)

Subsequent [real tests and authentication fixes](SI_INVENTORY_LIVE_20261202.en.md) delivered five files and verified oversize skipping, three-file reuse and AIP full-article SI absence. The initial module scope below remains historical.

This increment follows the module-first development agreement: discovery, provenance and inventory accounting only, with no frontend changes. Worktree: `an-v082-storage`, HEAD `5ac7db2`, uncommitted and unpublished. The [earlier real-download and main-text coupling review](SI_GENERAL_PIPELINE_20261130.en.md) remains historical evidence; no fresh public-site download acceptance is claimed here.

## Scope

New `workbench/supplement_inventory.py` provides pure accounting without network access or filesystem mutation. Shared discovery, independent SI acquisition and main-bound SI acquisition return an additional `inventory` field. Existing CLI/task serialization uses these service results; UI presentation is deferred.

1. **Combine sources:** check PMC, applicable official publisher manifests and available article evidence independently. Repository success no longer short-circuits article inspection. Merge explicit links, controls, structured attachments and supplementary directories. Bounds remain three article URL alternatives, two directory pages and one depth; no new browser launch or relaxed origin gate.
2. **Account for candidates:** stable IDs use role and original URL. Identical same-role URLs retain all source relationships and are fetched once. Alternate URLs yielding identical same-role content have individual outcomes but count as one unique delivered file. Different roles are not silently discarded because their URLs match.
3. **Record routes:** retain attempts, transport, exclusions, truncation and errors. Successful browser recovery supersedes only the same route's failed attempt; another source's unresolved failure remains visible. Manual continuation merges source history without repeating already checked repositories.
4. **Reconcile manifests:** verified Figshare record/version listings supply declared counts, candidate mappings and metadata hashes. Verified PMC article versions supply explicit supplementary-file listings, with expected counts left unknown after errors or truncation. Unsupported declared files retain names, IDs and reasons. Report expected, discovered, delivered, excluded and unresolved counts plus missing candidate IDs.
5. **Prevent false absence:** no successful check, an unresolved repository failure or an explicit unhandled SI link cannot become clean `SI_NOT_FOUND` merely because another page has no links. Policy exclusions, file limits, manual skipping, oversize and failures remain distinct.

Delivery outcomes are recorded after existing file/provenance validation. Original files and receipts are preserved; new completeness assessments do not rewrite historical source records.

## Result contract

| Field | Meaning |
| --- | --- |
| `article_completeness` | Currently `UNCONFIRMED`; no exhaustive article-level evidence is assumed |
| `discovery.status` | `CHECKED` or `INCOMPLETE`, with unresolved issues and attempt history |
| `delivery` | Whether all selected candidates were delivered, separate from discovery coverage |
| `counts` | Discovered/selected/delivered candidates, unique delivered files and per-status totals |
| `sources` | Checks, unavailable routes, recovery history and exclusions |
| `manifests` | Counts and missing items scoped to official records/versions |
| `entries` | Candidate roles, redacted URLs, original URL hashes, sources and delivery outcomes |

Manifest statuses are `MATCHED`, `INCOMPLETE`, `MISMATCH`, `CONFLICT` and `UNCONFIRMED`. `MATCHED` applies only to that known official record/version; it is not proof of exhaustive article completeness. Conflicting metadata remains visible rather than being overwritten.

Candidate outcomes include `SAVED`, `REUSED`, `FAILED`, `INTERACTION_REQUIRED`, `SKIPPED_TOO_LARGE`, `SKIPPED`, `EXCLUDED` and `NOT_ATTEMPTED`. Unattempted items distinguish file limits, manual skipping and ordinary nonexecution. The 100 MiB default remains. Deliberately excluded peer review remains accounted for, without being counted as delivered.

For example, a two-file official listing containing one unsupported format remains `MISMATCH` even after the other file is saved: expected 2, discovered supported candidates 1, delivered 1, unresolved declarations 1, with the unsupported name/ID/reason retained. Two URLs returning the same file count as two delivered candidates and one unique file.

Existing top-level `COMPLETED` remains an execution outcome within its processing scope. An unavailable additional article check does not invalidate verified manifest delivery, but remains visible in `inventory`. Coverage/completeness consumers must inspect `inventory`, not only the top-level status. Explicit page-only scopes retain unqueried repositories as unchecked.

Existing URL redaction removes credential/query values. Original signed values participate only in internal identity hashing, without plaintext storage in the new inventory. No cookies, authentication data or browser preferences are accessed by the reconciliation module.

## Validation

- Eighteen controlled samples: six origins (Nature, Wiley, RSC, Elsevier, ACS and an independent-journal domain) by three structures (anchors/controls, JSON-LD and supplementary directories), checked against authored exact expected sets. These are synthetic regressions, not live publisher recall or expert gold labels.
- Checks cover matching/missing declarations, unsupported files, independent route failures, recovery, truncation, role exclusions, file limits, content deduplication, signed-URL redaction, metadata conflict, independent/bound acquisition and reuse.
- Final focused checks: **371 passed**. Workbench regressions: **1480 passed / 26 skipped**. Ruff and changed-file formatting pass; see the [machine record](validation/si-inventory-20261202.json). The historical 4360-test whole-project run was not repeated for this increment. Initial failures remain. Old short-circuit expectations were updated to inspect article evidence while preserving manifest delivery and size/checksum gates.
- Read-only revalidation retained 13 papers, 17 real files and 19,272,732 bytes, with type checks, hashes and receipts unchanged. `F:/AI4S/outputs/AN_SI_INVENTORY_20261202/retained-inventories.json` is a derived historical audit, not newly fetched official listings. Missing original complete manifests remain unknown rather than receiving invented expected counts.
- Only six SI production modules changed relative to the Nov30 source snapshot; frontend hashes are unchanged. No model calls, production-library writes or publication. The Nov30 wheel remains historical and does not contain this module.

This increment makes observed candidates, delivery results and unresolved reasons inspectable. New dynamic discovery, site coverage and transfer recovery remain later module work; consolidated frontend integration stays deferred.
