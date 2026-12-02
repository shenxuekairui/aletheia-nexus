# Real SI inventory tests and authentication fixes (2026-12-02)

[中文](SI_INVENTORY_LIVE_20261202.md)

Following the [module review](SI_INVENTORY_20261202.en.md), real public-site acquisition and page checks used only AN Edge profile `human-handoff`. Its old window had closed, so that original profile was reopened once; subsequent retests attached to the same window. Personal Edge, frontend code and production libraries were untouched. No model calls or publication occurred; changes remain uncommitted.

## Actual outcomes

| Case | Delivered outcome | Reconciliation |
| --- | --- | --- |
| `10.1098/rspa.2024.0224` | PDF 334,595 bytes; MP4 777,501 bytes; MP4 705,605 bytes | One PMC and two Figshare manifests MATCHED; article observation remains technically unresolved |
| `10.1098/rspb.2022.1062` | PDF 1,051,964 bytes; 193,367,083-byte ZIP skipped by default | PDF manifest MATCHED; ZIP INCOMPLETE; two peer-review candidates explicitly excluded, not counted as two unique files |
| `10.1016/j.elecom.2022.107204` | DOCX 1,562,255 bytes actually saved after repair | One SI found on the DOI-confirmed article; archive CRC passed |
| `10.1063/5.0336439` | After user authentication, SI_NOT_FOUND with no attachment errors | Checked official repository and confirmed full article found no SI; both user pages preserved |

Total: **5 real files, 4,431,920 bytes**. All four available official MD5 checks match; all five file and receipt SHA-256 values were verified. These files match previous real-delivery hashes and do not add five new unique contents to the historical set of 17.

Actual repeated acquisition of the multi-source Royal case on final source returned **3 REUSED, 0 new files**, with all five delivered files and receipts unchanged. Bundle: `F:/AI4S/outputs/AN_SI_INVENTORY_REAL_ACCEPTANCE_20261202/AN_SI_真实对账_5文件_20261202.zip`, containing files, provenance and inventories without authentication data.

## General issues found and repaired

1. **Repository success prevented authorized browser article fallback after HTTP failure.** Article evidence is now checked independently and merged with repository candidates.
2. **An empty article-shaped document after login caused premature completion and tab cleanup.** Initial Elsevier CAPTCHA/SSO processing returned SI_NOT_FOUND without SI detection and closed the article; the user reported no opportunity to finish login. That result remains invalid absence evidence. Bounded control hydration and document readiness now precede empty discovery; unresolved post-auth inventories retain the page for rechecking. Handoff pages are retained before callbacks can unwind. Real DOCX acquisition passed after repair; empty post-auth retention also has deterministic regression coverage.
3. **The authentication wait watched an old tab despite a successful return elsewhere.** AIP's old abstract page retained a login prompt while the user had opened readable full text in the same window. The new observer accepts only a clear, ready, exact-DOI article within the official source family after four stable observations. This branch passed on the real existing pages without navigating or closing either; subsequent full-article checking returned SI_NOT_FOUND.

The Royal challenge auto-cleared after about 12 seconds. It had ended by the time the user replied that no challenge was visible. Events are preserved. Its three repository files were delivered, but the article route remained `BROWSER_PAGE_UNAVAILABLE`; article completeness is not claimed.

## Validation and scope

Final regressions: **1499 passed / 26 skipped** across workbench and challenge-wait regressions; focused checks: **121 passed**. Ruff and changed-file formatting pass. Seven SI production modules changed relative to Nov30; frontend hashes are unchanged. The historical 4360-test full-project suite was not repeated and no new wheel was built.

This is a review of distinct frozen stages, **not one uninterrupted four-paper batch**:

- `AN_SI_INVENTORY_LIVE_20261202/`: initial four cases and earlier-source reuse, retaining Elsevier misclassification and other failures.
- `AN_SI_INVENTORY_AUTH_REPAIR_20261202/`: driver WS/HTTP configuration error before browser acquisition; not acceptance.
- `AN_SI_INVENTORY_AUTH_REPAIR_R1_20261202/`: three positive/size-policy cases completed; the operator stopped the stale AIP wait after identifying authenticated full text elsewhere, to repair and retest. This was not a user-requested skip.
- `AN_SI_AIP_CROSS_TAB_20261202/`: real final-source cross-tab return and full-article absence check, with pages preserved.
- `AN_SI_FINAL_REUSE_20261202/`: final-source three-file reuse and unchanged five files/receipts.

After the three positive downloads, `supplements_browser.py` gained the cross-tab repair. Final absence checking, actual reuse and final regressions cover final source. Snapshot hashes, per-file verification, unresolved sources and failures are in the [machine record](validation/si-inventory-live-20261202.json). Positive downloads are not falsely attributed to byte-identical final source.

Article completeness remains `UNCONFIRMED`; MATCHED is scoped to an official record/version. AIP absence is limited to checked routes. Media validation is not scientific-content review or complete video decoding.

The original window remains open. Keepawake state: `F:/AI4S/outputs/AN_SI_INVENTORY_LIVE_20261202/awake-state.json`; creating sibling `awake-stop` stops the helper and leaves the browser open. The previous helper stopped with the old window; the new helper serves the same AN profile without changing Edge sleep preferences.
