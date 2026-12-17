# CI architecture / 持续集成架构

CI verifies deterministic code behavior. It never logs into a publisher, uses a
personal browser profile, or treats a live publisher response as a release test.
The authenticated live-acceptance program remains a separate, user-operated
step. For the first public v0.6.0 release, its formal qualification is deferred
by the project owner and must be disclosed; CI success does not imply that
institutional access has been certified.

## Execution tiers

| Event | Python 3.11 fast | Python 3.12–3.14 | Package | OCR | Linux browser | Windows + browser |
|---|---:|---:|---:|---:|---:|---:|
| Draft PR, ordinary commits | no | no | no | no | no | no |
| Draft PR, newly applied `ci:full` label | yes | yes | yes | yes | yes | yes |
| Ready PR / later commits | yes | yes | yes | yes | yes | yes |
| `main` push or merge queue | yes | yes | yes | yes | yes | yes |
| Manual `workflow_dispatch`, `fast` | yes | no | no | no | no | no |
| Manual `workflow_dispatch`, `full` | yes | yes | yes | yes | yes | yes |

The fast job (`test (3.11)`) runs `pip check`, Ruff format/lint across `src tests benchmarks scripts`, mypy, `compileall` across `src benchmarks scripts`, frozen benchmark verification, and fail-closed schema compatibility, suite hygiene, and `python scripts/run_tests.py fast --check-only` manifest validation before running the deterministic pytest suite (with `--ignore=tests/test_schema_compatibility.py --ignore=tests/test_suite_hygiene.py` so those fast-fail gates are not executed twice in the same job). A matrix reruns the full deterministic suite on Python 3.12, 3.13, and 3.14. The package job builds/checks the distributions and installs the wheel in a clean virtual environment. The OCR job (`ocr-extra (Poppler + Tesseract)`) installs Poppler, Tesseract and the image-OCR extra, then runs the targeted PIL/OCR/Poppler-dependent content suite (14 modules in `tests/content/`), `tests/processing/test_page_region.py`, and the two Poppler-gated page-vision tests in `tests/processing/` while network access is denied by the integration test — avoiding ~590 pure-Python duplicates of `test (3.11)` while closing previous Poppler CI blind spots. Browser jobs run real Chromium on Linux and Windows; `browser-extra` installs `poppler-utils` on Linux so `tests/workbench/test_visual_export.py::test_visual_download_browser` verifies real embedded source-page PNG rendering, and the Windows job also reruns the deterministic suite. Expensive jobs wait for `test (3.11)`.

The path-filtered `Local workbench` workflow (`.github/workflows/workbench.yml`) retains its `ubuntu-latest` + `windows-latest` matrix and runs `pip check` plus `benchmarks/verify_workbench.py --output workbench-acceptance` without duplicating Ruff lint or `pytest tests/workbench` (which already run in `tests.yml` on both Linux and Windows).

Locally, developers can iterate using the declarative 3-tier runner (`scripts/run_tests.py` + `tests/test_tiers.toml`): `fast` (a curated daily inner-loop subset with ~2 min soft budget and fail-closed required-group verification — reducing daily run scope rather than claiming a full-suite speedup), `changed` (changed-path domain + regression selection that auto-escalates critical auth, consent, storage, evidence, research, search, diagnostics, browser, SI, and MCP implementation paths to `fast` and picks up `test_r1_*`, `test_r2_*`, and any `test_r3_*` regressions; `--with-fast` forces unioning with `fast` for any path), and `full` (complete deterministic suite with optional `--include-browser` / `--include-ocr` flags). Bare `pytest` always retains full collection semantics.

Browser jobs cover the shared acquisition engine, CNKI and the default ordinary
visible launch/reconnect lifecycle. Linux uses Xvfb; Windows uses its test desktop.
Every integration fixture uses a fresh test-owned profile, never the user's
institutional browser. The local v0.7 verifier exposes `--browser-smoke` (shared
engine + CNKI) and `--visible-browser-smoke` (ordinary launch) separately.

The Linux runner installs a CI-only copy of its existing Chrome sandbox helper
with root ownership and SUID permissions, then makes it available to the separately
downloaded browser through `CHROME_DEVEL_SANDBOX`. A startup probe checks the
helper's ownership/mode and launches a fresh headless profile before the visible
integration tests. This follows [Chromium's Linux sandbox
guidance](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md):
Ubuntu may restrict user namespaces for downloaded browsers. CI does not add
`--no-sandbox` to ordinary launch or disable AppArmor globally. The runner-only
setting does not change application defaults or users' operating-system policy.

This is a **cost policy**, not a reduced release standard. A draft PR cannot be
merged. GitHub still records ordinary draft PR events, but jobs are skipped
before runner allocation; a skipped check is **not** proof that tests passed.
GitHub can display a skipped job as a successful required check, so release
review must inspect the actual job conclusion (`success`, not `skipped`) and
the head SHA, rather than trusting a green PR badge alone.
For an early cloud check on a specific draft head, apply the `ci:full` label
to the PR: that **label event** runs the complete matrix once. To repeat it on
a later draft head, remove and reapply the label. A label left on the PR does
not cause every draft commit to run CI. Applying any other label **to a draft**
does not allocate a runner; labels on a ready PR run the full gate, avoiding a
new skipped check that could be mistaken for a real pass. A one-shot draft check
is useful when changing shared PDF
identity validation, dependencies, platform/browser behavior, or architecture
that cannot be reproduced locally. It is also appropriate before requesting
review on a high-risk change. Do not withhold these checks merely to save
minutes. Conversely, do not label every intermediate typo or documentation
commit.

Marking the PR ready triggers the complete gate, and every subsequent PR commit reruns it.
A full run is also triggered after merge to `main` and for a merge queue.
The workflow exposes `test (3.11)`, the `test (3.12)` through `test (3.14)`
matrix, `package + clean wheel`, `ocr-extra (Poppler + Tesseract)`,
`browser-extra`, and `windows (3.11 + Chromium)`. If branch
protection/rulesets are configured, require the complete set on the protected release branch and enable the merge-group
event when using a merge queue. Do not make a path-filtered workflow a required
check: GitHub can leave that check pending when the workflow is skipped.

The test workflow grants only `contents: read`, uses standard Ubuntu and Windows runners, caches pip by
`pyproject.toml`, sets bounded job timeouts, and cancels superseded PR/main runs.
It does not upload artifacts by default. There is no scheduled full matrix or
real-network job consuming minutes while nobody is preparing a release.

## Release procedure

1. Keep development PRs in draft while iterating. Ordinary draft pushes do not
   consume cloud runner minutes. Run deterministic checks locally with
   `python benchmarks/verify_v07_rc.py --browser-smoke --visible-browser-smoke --ocr-smoke`.
   The hosted compatibility gate covers Python 3.11 through 3.14.
   If the change has significant cross-platform or browser risk, apply
   `ci:full` once to run the complete hosted matrix on that draft head. Record
   the run URL and commit. If Actions quota is exhausted, report the missing
   cloud evidence explicitly; local success does not waive the release gate.
2. For the first public v0.6.0 release, explicitly disclose that the formal
   entitled positive-control and fixed-corpus live acceptance is deferred.
   Historical cumulative live observations are useful evidence but do not
   satisfy that qualification. Complete it later in the intended institutional
   environment as defined in `docs/v0.6-acquisition-maximization.md`, recording
   results without credentials.
3. Make the final release commit, then mark the PR ready for review. Wait for
   every required CI job to conclude `success` **on that commit**. If a subsequent
   commit lands,
   repeat the full gate. Never treat a skipped draft job as a green release gate.
4. If development used stacked PRs, consolidate them into one complete
   `main`-targeted release PR before the final gate. Do not merge a superseded
   base PR separately or infer that its old checks validate the combined diff.
   Merge only after the mandatory code/CI gates pass and the deferred live
   qualification is prominently disclosed; tag the merged `main` commit, not
   an unmerged PR commit.

`workflow_dispatch` is available once the workflow file exists on the default
branch. The `fast`/`full` input belongs to the v0.6 workflow and may not appear
in the Actions UI until that version is on `main`; do not rely on it for an
unmerged PR. Once present, it is useful for a manual recheck of `main`, but
does not replace PR checks on an unmerged release commit. On a draft PR, use
the one-shot `ci:full` label for an attached PR check instead.

## Quota and future scaling

Private-repository GitHub-hosted jobs consume the account's Actions allowance.
An exhausted allowance means GitHub may allocate **no runner at all**; changing
YAML or deleting old run logs cannot recover already-used minutes. Wait for the
billing-cycle reset, configure billing deliberately, or use a dedicated,
isolated self-hosted runner if its security and maintenance are acceptable.
Never put a self-hosted runner that handles untrusted PR code on the personal
machine/browser profile used for institutional access.

The first public release uses a new, clean-history public repository rather
than exposing the prior private repository's commit metadata and Actions logs.
Standard GitHub-hosted runners are free for public repositories; the full
release matrix remains mandatory even though ordinary draft updates are
still skipped to avoid needless work. This does not make larger runners free.

The original allowance depletion was dominated by branch `push` plus PR
triggering the same Tests workflow for the same commit, multiplied by two or
three concurrent jobs. Branch pushes are now restricted to `main`; all active
v0.6/v0.6.1 PR branches must carry this policy. Ordinary draft updates skip every
cloud job, while `ci:full` remains an intentional full-cloud escape hatch.

Review usage by event, branch, job count and runner start time when the monthly
allowance changes unexpectedly; a high number of workflow records is not by
itself equivalent to billable runner minutes. Do not disable the mandatory
ready-PR/main gates to make a release appear green. If usage grows, first
measure job setup/test duration and duplicate triggers, then change only the
expensive tier. Keep audit evidence for any policy change.

If the deterministic suite grows, first measure per-test time. Split slow
deterministic tests into explicit test groups only when that is cheaper and
clearer than the current one-job suite. Keep the always-on PR check stable;
add expensive integration matrices only to the full tier. Publisher-network
tests remain outside automatic CI because authentication, entitlements and
rate limits are environment-dependent.

## Package publishing

`.github/workflows/publish-pypi.yml` runs automatically for a published, stable
GitHub Release. The test environment installs both the dev and UI extras.
The clean-wheel smoke check still installs only the core package and pytest.
The workflow rejects a tag that
does not match `pyproject.toml` exactly, reruns deterministic tests, builds and
checks the sdist/wheel, and smokes the wheel's installed CLI in a clean virtual
environment. A separate `pypi` environment job receives only OIDC
`id-token: write` and uploads through PyPI Trusted Publishing. No long-lived
PyPI secret is stored in GitHub. The PyPI account owner must register the
matching pending/trusted publisher before the first upload, and should protect
the `pypi` environment and release tags. Publishing a GitHub Release is not a
substitute for checking the complete Tests workflow on the final commit.

### Retrying a failed PyPI build

Check PyPI for the target version before retrying. If the release workflow
itself needs a fix, merge and verify the fix on `main`. Leave the published
tag unchanged. Create an annotated `vX.Y.Z-pypi-retry.N` tag on the corrected
main commit, using a positive attempt number. Dispatch `publish-pypi.yml`
on that tag. No additional GitHub Release is needed.

The retry verifies that the original `vX.Y.Z` is a published stable release
and an ancestor of the workflow commit on main. It checks out that exact
release before checking the version, testing and building. The same
`pypi` environment and owner review apply. Confirm both PyPI downloads
match the approved build artifact after publishing.
