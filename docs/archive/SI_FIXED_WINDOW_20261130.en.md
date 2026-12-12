# Fixed AN Edge recovery and large-file policy (2026-11-30)

[中文](SI_FIXED_WINDOW_20261130.md)

See the subsequent [general SI pipeline and main-text coupling review](SI_GENERAL_PIPELINE_20261130.en.md): AIP access was confirmed and checked routes returned SI_NOT_FOUND; CDP initialization and keepawake were addressed; a real main text plus three SI files completed. The stage observations below remain historical evidence.

This follows the [completeness review](SI_COMPLETENESS_20261130.en.md). At the user's request, recovery uses the already-running AN `human-handoff` Edge window through its explicit local control endpoint. No replacement browser or new named session is launched. The old batch window's connection timeout remains recorded. Personal Edge, system proxy, authentication settings, and extensions were not changed.

## Actual additional delivery

- RSC `10.1039/d4cc01176g`: after user verification, a 1,106,403-byte SI PDF was saved, SHA-256 `d8c066cb186f9eec8eb2eea9a16a0dc79f39a17537f6ad300953502930c509fe`.
- Elsevier `10.1016/j.elecom.2022.107204`: after the login-wait fix, official parent identity was confirmed and one SI file was actually obtained. Exact file and provenance checks are in the current machine record.
- Together with the earlier 15 files, delivery now contains **13 papers and 17 files**, from ACS, AIP, Taylor & Francis, Royal Society, Wiley, RSC, and Elsevier. This does not establish complete SI delivery for every input.

Original evidence is unchanged. New records are under `F:/AI4S/outputs/AN_SI_FIXED_WINDOW_20261130/`. Initial `result.json` retains failures; `auth-resume/result.json` records subsequent retries in the same window. These separate rounds are not combined into a new frozen benchmark. ACS authentication returned to the article, but no supported explicit SI link was found. AIP identity confirmation after verification and Springer's browser-side block still require review; neither is counted as delivery or proof that SI does not exist.

## Waiting defects found and fixed

1. Reusing an already-open, DOI-confirmed article now enters the same core challenge wait. DOI identity is checked again if verification changes the document.
2. A native attachment download can finish while its tab retains an old challenge or blank redirect document. Waiting now checks an exact URL, owned frame, completion event, and real file together. Only the owned completed transfer ends the wait; size, format, checksum, and provenance validation still follow. Unrelated or incomplete transfers cannot clear it.
3. The shared core previously missed `/institutional-login` and `/as/authorization.oauth2`, allowing a same-site institutional login to appear complete. These authentication paths are now recognized and remain pending until return to the publisher.
4. Explicit interactive tasks retain a hard permission-gate page for review or legitimate institutional login. No access boundary is bypassed, and no file is counted as acquired. The operational retry queue holds at manual access-review gates until an explicit retry or skip.

The first ACS login was prematurely advanced by the old check; that failure remains recorded. The repaired retry recognized `SSO` and waited in the same window for the user to finish.

## Large files are skipped by default

The default per-file cap is **100 MiB / 104,857,600 bytes**. A known official manifest size is checked before requesting the file; unknown sizes remain subject to response-header and streamed-byte limits. Dedicated status `SKIPPED_TOO_LARGE` records the filename, known size, configured cap, and source. If all files exceed the cap, the paper/batch uses that status; the task container is partial, preserving its dedicated result rather than claiming complete delivery or a generic network failure. A paper with other saved files remains `PARTIAL`.

Users can explicitly raise the UI per-file MiB cap or pass `--max-bytes 268435456` to request files up to 256 MiB. Other safety and identity checks remain in force. A size rejection does not trigger another browser transport attempt.

Live default-policy retest of `10.1098/rspb.2022.1062`: the **193,367,083-byte** `rspb20221062_si_002.zip` received `SKIPPED_TOO_LARGE` without another ZIP request. The existing 1,051,964-byte PDF was reused and the paper remained `PARTIAL`. The earlier 256 MiB attempt was cancelled by its owned transfer and download tab only; the AN window remained open. A zero-byte `.crdownload` was never counted as delivery.

## Validation and limits

Size-policy checks: 125 passed; core waiting: 69 passed; earlier related SI checks: 190 passed. Final full-suite results are recorded in the current machine record. Boundary cases cover a default 100 MiB+1 manifest without a file request, explicit increased limits allowing delivery, oversized responses without another Edge attempt, durable task status, attachment details, and the two authentication paths. Automation does not enter credentials or solve CAPTCHA during human verification.

Source changes remain in `F:/AI4S/worktrees/an-v082-storage`, unreleased. Older wheels and the 15-file ZIP remain historical artifacts; current packages, machine records, and file bundles are identified by the subsequent delivery record for this report.
