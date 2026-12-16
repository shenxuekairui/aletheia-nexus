# Independent SI recovery through the AN browser (2026-11-29)

[中文](SI_BROWSER_RECOVERY_20261129.md)

A subsequent live Edge batch delivered 14 SI files for 11 of 20 papers. Read the [follow-up batch acceptance](SI_EDGE_REAL_BATCH_20261129.en.md). The earlier-stage failures and engineering results below remain historical evidence.

Development continues in `an-v082-storage`, branch `feat/si-independent-acquisition`, based on `5ac7db2713b8f6cb25480390a4f3e82cb1d890a5`. Version remains development 0.8.2. Changes remain in the worktree; the wheel is a local validation artifact.

## Product changes

- Independent SI reuses `SupplementBrowserTransport` after public routes fail, using only an explicitly selected AN session. A batch shares a lazily started session. No main text is requested or fabricated.
- The UI selects a session and manual wait duration. Login/verification pages remain available; “验证后继续” rechecks and resumes the same task. Skip and cancellation work; zero seconds waits until a decision. This path requires manual Continue rather than automatic clearance detection.
- CLI adds `--browser`, `--browser-profile`, and `--browser-channel`. Manual gates return `INTERACTION_REQUIRED` with retained pages; rerun after verification to reuse files. MCP independent SI retains its existing public-HTTP authorization scope.
- Supported inline images/text can be saved from completed responses correlated to the exact owned main-frame navigation and official redirects. Declared and actual size and existing format checks still apply. Unknown-length bodies are not read without bounds; PDF viewer delivery remains separate.
- Cached reuse obeys the current byte cap. Task rows show SI outcomes separately from `NOT_REQUESTED` main text. Undelivered terminal interaction outcomes no longer appear complete. Independent SI uses the material-operation lock.
- Receipts retain the actual HTTP/browser transport. Browser diagnostics include sanitized `net::…` errors; independent-SI messages no longer claim a main paper was preserved.

## Live AN browser observations

The actual AN `BrowserSession`, named `human-handoff` (Edge on this machine), was exercised through the product CLI/shared service as requested.

| DOI | Observed result | Saved files |
| --- | --- | ---: |
| `10.1039/d4cc01176g` | Correct RSC article, 403/CAPTCHA, retained | 0 |
| `10.1002/cctc.202201687` | Wiley navigation/observation timeout | 0 |
| `10.1016/j.elecom.2022.107204` | Correct linkinghub → ScienceDirect route, CAPTCHA | 0 |
| `10.3390/nano13050931` | Unique article DOI confirmed, no supported explicit SI links found | 0 |
| `10.1007/s11814-019-0365-0` | Browser navigation failure | 0 |
| `10.1063/5.0334034` | Article CAPTCHA; native manifest route blocked by local DNS safety gate | 0 |
| `10.7554/elife.93646` | Current page did not satisfy the parent DOI identity gate | 0 |
| `10.1080/21505594.2024.2440554` | Two attachments discovered; a real 2,807,393-byte inline JPEG response exposed the missing save path, while another file reset the connection | 0 |

**No final live SI files were saved in this round.** Post-fix DOI-only retries and an already discovered article-page trial were blocked by the local proxy; the latter explicitly reported `net::ERR_PROXY_CONNECTION_FAILED`. Fixture success does not establish live publisher success or an improved success rate. Restore the proxy before retesting the same DOI, preserving DNS/SSRF, identity and file gates. Real CAPTCHA completion remains manual.

The six-paper native HTTP baseline also delivered nothing: local DNS returned `198.18.0.25` for `doi.org`, which the native safety gate correctly rejected. These observations cannot be directly compared to the November 4 network conditions or coverage figures.

## Validation

- Final full suite: **4272 passed, 152 skipped, zero failures, 309.73 seconds**. Skips are not counted as passes; the initial failed run remains preserved.
- **16 passed** in real isolated Chromium, covering original browser/native delivery, independent PDF/PNG bytes, same-task manual continuation, ownership, user-tab preservation and receipts. All verification pages were local fixtures; no real CAPTCHA was operated automatically.
- **92 passed** against an isolated installed wheel. All 231 packaged Python modules match final source bytes. Wheel SHA-256: `66c54d7792a570dc1883be062d832bfbda5cb5224d735ddba6780486ae2349a4`.
- Ruff lint, formatting of the 18 changed Python files, diff whitespace checks and pip dependency checks pass. Repository-wide formatting still flags an existing unchanged `workbench/ui.py` issue.
- The initial full run had 4256 passed, 6 failed and 150 skipped. New untranslated errors were localized. Five mocked-HTTP failures also reproduce against pristine baseline source because the tests depended on real machine DNS. Local DNS fixtures were added at those two test locations; production safety and identity/file assertions remain unchanged.
- NiceGUI instance tests cover the default public scope, browser/wait submission, frozen library selection, task statuses and controls. This is not a first-time-user or real institutional-login acceptance claim.

[Machine audit and source hashes](validation/si-browser-recovery-20261129.json). Full local evidence: `F:/AI4S/outputs/AN_SI_RECOVERY_20261129/`, including baseline results, each CLI JSON, browser network errors, initial/final test logs, isolated installation and the development wheel. Failed receipts were not overwritten.

Next, restore the proxy and verify both real T&F files for the same DOI. After manual RSC/Elsevier/AIP verification, check same-task continuation. Keep public failures separate from successful fixture tests.
