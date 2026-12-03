# Independent main-paper and SI acceptance: 2026-12-03

[中文](PAPER_SI_ACCEPTANCE_20261203.md)

Twenty new DOI across ten publishers; 34 SI and 2 source-data targets, plus 2 peer-review references excluded from scoring. Independently collected official references were frozen before testing; the engine receives DOI only. Fixed production revision `b3f7c6d7461384cfe302697605546d6c2d10f8d91de7307f40f85489625bd9a6`; no engine changes or outcome-based replacements.

Report status: **FINAL**. Run state `FINISHED`; warm rows recorded 20/20. Unfinished repeats are not counted as passed.

Verdict: **ACCEPTANCE_NOT_MET**. Main VERIFIED 20/20; joint listed-reference pass 18/20; strict complete 16/20. Coupled reference delivery 34/36; diagnostic-only SI after main failure 0, never counted as coupled success. Validated warm reuse 7/20; integrity/parent audit errors 0.

Reference discovery 35/36. Complete listed-reference repeats with unchanged payload content: 8. Same bytes do not establish unchanged locations/receipts. Warm repeats submit a new task into the same library; the original checkpoint recovery entry is not independently tested. Distinct acquisition receipts are retained, not misreported as corruption or stable reuse.

| Case | Publisher | Main | SI status | Coupled reference delivery | SI-only diagnostic | Warm integrity |
|---|---|---|---|---:|---|---|
| nature-01 | Springer_Nature | VERIFIED | COMPLETED | 4/4 | NOT_REQUIRED | False |
| nature-02 | Springer_Nature | VERIFIED | COMPLETED | 4/4 | NOT_REQUIRED | True |
| rsc-01 | RSC | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | True |
| rsc-02 | RSC | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | True |
| acs-01 | ACS | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | False |
| acs-02 | ACS | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | False |
| aip-01 | AIP | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | False |
| aip-02 | AIP | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | False |
| wiley-01 | Wiley | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | False |
| wiley-02 | Wiley | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | False |
| elsevier-01 | Elsevier | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | False |
| elsevier-02 | Elsevier | VERIFIED | PARTIAL | 1/2 | NOT_REQUIRED | False |
| royal-01 | Royal_Society | VERIFIED | PARTIAL | 2/2 | NOT_REQUIRED | False |
| royal-02 | Royal_Society | VERIFIED | COMPLETED | 3/3 | NOT_REQUIRED | False |
| tandf-01 | Taylor_Francis | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | True |
| tandf-02 | Taylor_Francis | VERIFIED | PARTIAL | 1/1 | NOT_REQUIRED | False |
| plos-01 | PLOS | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | True |
| plos-02 | PLOS | VERIFIED | COMPLETED | 7/7 | NOT_REQUIRED | True |
| mdpi-01 | MDPI | VERIFIED | FAILED | 0/1 | NOT_REQUIRED | False |
| mdpi-02 | MDPI | VERIFIED | COMPLETED | 1/1 | NOT_REQUIRED | True |

Two cold reference misses concern different modules. Elsevier-02's MP4 was discovered and returned `200 video/mp4` followed by `206` range responses, but no owned download completed in 30 seconds. Playback is not verified file delivery; the approximately 1.89 MB video is below the 100 MiB cap. MDPI-01's main article was verified, while SI source inspection failed on `about:blank`/DOI-entry URL guards and `BROWSER_PAGE_UNAVAILABLE`, before attachment transfer. This suggests a main-to-SI page-context issue; the root cause remains unconfirmed and is not evidence of SI absence.

Royal-01 and T&F-02 delivered every listed reference but remain strict PARTIAL. Royal correctly rejected an additional ZIP containing only external-hosting notes; another T&F attachment entry returned INTERACTION_REQUIRED. Neither means a listed-reference miss or strict COMPLETED. A subsequent module-focused round should address generic inline-media transfer, reliable main-to-SI source context, and identity/provenance reuse for new same-library tasks. Those changes were not implemented during this acceptance.

Timing for recorded rows, in seconds:

| Mode | Recorded | Wall seconds | Interaction wait seconds | Active seconds |
|---|---:|---:|---:|---:|
| cold | 20 | 1981.87 | 881.10 | 1100.78 |
| diagnostic | 0 | 0.00 | 0.00 | 0.00 |
| warm | 20 | 4749.80 | 3907.00 | 842.81 |

Raw cold findings and diagnostics:

```json
[
  {
    "case": "elsevier-02",
    "main_reason": "正文已通过来源、文件内容与论文身份核验。",
    "si_failed_items": [
      {
        "status": "FAILED",
        "role": "SUPPLEMENT",
        "source_url": "https://ars.els-cdn.com/content/image/1-s2.0-S0956566324001295-mmc2.mp4",
        "error": "browser_attachment_delivery_not_completed",
        "error_type": "SupplementBrowserError",
        "reason": null,
        "diagnostics": [
          {
            "status": "HTTP_DELIVERY_FAILED",
            "error": "AcquisitionUnsafeUrlError"
          },
          {
            "status": "NATIVE_ATTACHMENT_RESPONSE",
            "http_status": 200,
            "content_type": "video/mp4",
            "content_length": "1888417",
            "url": "https://ars.els-cdn.com/content/image/1-s2.0-S0956566324001295-mmc2.mp4"
          },
          {
            "status": "NATIVE_ATTACHMENT_NAVIGATION",
            "http_status": 200,
            "error_type": null,
            "error_code": null
          },
          {
            "status": "NATIVE_ATTACHMENT_PAGE",
            "challenge": "NONE",
            "content_type": "video/mp4",
            "title": "",
            "url": "https://ars.els-cdn.com/content/image/1-s2.0-S0956566324001295-mmc2.mp4",
            "page_retained": false
          },
          {
            "status": "NATIVE_ATTACHMENT_RESPONSE",
            "http_status": 206,
            "content_type": "video/mp4",
            "content_length": "1888417",
            "url": "https://ars.els-cdn.com/content/image/1-s2.0-S0956566324001295-mmc2.mp4"
          },
          {
            "status": "NATIVE_ATTACHMENT_RESPONSE",
            "http_status": 206,
            "content_type": "video/mp4",
            "content_length": "53409",
            "url": "https://ars.els-cdn.com/content/image/1-s2.0-S0956566324001295-mmc2.mp4"
          },
          {
            "status": "NATIVE_ATTACHMENT_RESPONSE",
            "http_status": 206,
            "content_type": "video/mp4",
            "content_length": "1822881",
            "url": "https://ars.els-cdn.com/content/image/1-s2.0-S0956566324001295-mmc2.mp4"
          },
          {
            "status": "BROWSER_NATIVE_INCOMPLETE",
            "owned_downloads": 0,
            "completed_downloads": 0,
            "cancelled_downloads": 0,
            "reason": "NO_OWNED_DOWNLOAD_STARTED",
            "elapsed_seconds": 30.070940000005066,
            "received_bytes": 0,
            "idle_seconds": 30.0709447999252
          }
        ]
      }
    ],
    "si_errors": [],
    "missing": [
      "ref_1be001e982ee8249d5b6"
    ]
  },
  {
    "case": "royal-01",
    "main_reason": "正文已通过来源、文件内容与论文身份核验。",
    "si_failed_items": [
      {
        "status": "FAILED",
        "role": "SUPPLEMENT",
        "source_url": "https://royalsocietypublishing.org/rsos/article-supplement/66492/zip/rsos.240601/",
        "error": "attachment_archive_contains_only_external_references",
        "error_type": "ValueError",
        "reason": null,
        "diagnostics": [
          {
            "status": "HTTP_DELIVERY_FAILED",
            "error": "AcquisitionUnsafeUrlError"
          },
          {
            "status": "NATIVE_ATTACHMENT_RESPONSE",
            "http_status": 200,
            "content_type": "application/x-zip-compressed",
            "content_length": "229",
            "url": "https://royalsocietypublishing.org/rsos/article-supplement/66492/zip/rsos.240601/"
          },
          {
            "status": "NATIVE_ATTACHMENT_NAVIGATION",
            "http_status": null,
            "error_type": "Error",
            "error_code": null
          },
          {
            "status": "NATIVE_ATTACHMENT_PAGE",
            "challenge": "NONE",
            "content_type": "text/html",
            "title": "",
            "url": "about:blank",
            "page_retained": false
          },
          {
            "status": "BROWSER_NATIVE_FILE_RESPONSE",
            "reason": "BODY_UNAVAILABLE",
            "error_type": "Error"
          },
          {
            "status": "BROWSER_NATIVE_COMPLETED",
            "received_bytes": 229,
            "owned_downloads": 1
          }
        ]
      }
    ],
    "si_errors": [],
    "missing": []
  },
  {
    "case": "tandf-02",
    "main_reason": "正文已通过来源、文件内容与论文身份核验。",
    "si_failed_items": [
      {
        "status": "INTERACTION_REQUIRED",
        "role": "SUPPLEMENT",
        "source_url": "https://www.tandfonline.com/action/downloadSupplement?doi=%5Bredacted%5D&file=%5Bredacted%5D",
        "error": "attachment_interaction_required",
        "error_type": "SupplementBrowserError",
        "reason": null,
        "diagnostics": [
          {
            "status": "HTTP_DELIVERY_FAILED",
            "error": "AcquisitionUnsafeUrlError"
          },
          {
            "status": "NATIVE_ATTACHMENT_RESPONSE",
            "http_status": 200,
            "content_type": "application/pdf;charset=UTF-8",
            "content_length": "2808687",
            "url": "https://www.tandfonline.com/action/downloadSupplement?doi=%5Bredacted%5D&file=%5Bredacted%5D"
          },
          {
            "status": "NATIVE_ATTACHMENT_NAVIGATION",
            "http_status": 200,
            "error_type": null,
            "error_code": null
          },
          {
            "status": "NATIVE_ATTACHMENT_PAGE",
            "challenge": "NONE",
            "content_type": "application/pdf",
            "title": "",
            "url": "https://www.tandfonline.com/action/downloadSupplement?doi=%5Bredacted%5D&file=%5Bredacted%5D",
            "page_retained": false
          },
          {
            "status": "BROWSER_NATIVE_PDF_RESPONSE",
            "reason": "VIEWER_PLACEHOLDER_OR_NON_PDF"
          },
          {
            "status": "BROWSER_NATIVE_VIEWER_SAVE",
            "reason": "OWNED_SAVE_CONTROL_NOT_CONFIRMED",
            "owned_page_only": true
          },
          {
            "status": "NATIVE_ATTACHMENT_RESPONSE",
            "http_status": 200,
            "content_type": "application/pdf;charset=UTF-8",
            "content_length": "2808687",
            "url": "https://www.tandfonline.com/action/downloadSupplement?doi=%5Bredacted%5D&file=%5Bredacted%5D"
          },
          {
            "status": "BROWSER_NATIVE_VIEWER_FETCH",
            "reason": "BODY_UNAVAILABLE",
            "error_type": "TimeoutError"
          },
          {
            "status": "BROWSER_PDF_VIEWER_MANUAL_SAVE_REQUIRED",
            "stage": "si_attachment_file",
            "page_retained": true,
            "needs_manual_check": true,
            "message": "附件已在独立 PDF 阅读页打开，但尚未取得可验证的保存文件。请在保留的附件页人工保存或完成验证后，继续或仅补取 SI。"
          }
        ]
      }
    ],
    "si_errors": [],
    "missing": []
  },
  {
    "case": "mdpi-01",
    "main_reason": "正文已通过来源、文件内容与论文身份核验。",
    "si_failed_items": [],
    "si_errors": [
      {
        "status": "PAGE_FAILED",
        "error": "AcquisitionUnsafeUrlError",
        "page": "about:blank"
      },
      {
        "status": "PAGE_FAILED",
        "error": "AcquisitionUnsafeUrlError",
        "page": "https://doi.org/10.3390/molecules29071518"
      },
      {
        "status": "BROWSER_PAGE_UNAVAILABLE",
        "error": "ValueError"
      }
    ],
    "missing": [
      "ref_3bbc415aebd154c6ad14"
    ]
  }
]
```

[Frozen references](../benchmarks/paper_si_acceptance_20261203/manifest.json), [per-case CSV](F:/AI4S/outputs/P20A_REPORT_20261203/per-paper.csv), [raw results](F:/AI4S/outputs/P20A_20261203/results.jsonl), [protocol/source hashes](F:/AI4S/outputs/P20A_20261203/protocol.json), [machine record](validation/paper-si-acceptance-20261203.json). The [verified package](F:/AI4S/outputs/P20A_REPORT_20261203/AN_main_and_SI_20papers.zip) contains 67 payloads / 265097743 bytes plus receipts and index; failed/unverified files are excluded. Roles: `{'SUPPLEMENT': 32, 'PEER_REVIEW': 2, 'SOURCE_DATA': 2, 'ARTICLE': 31}`. DOI-only diagnostics remain separate from verified-main association.

There are 31 distinct main-PDF payload hashes for the same twenty articles, not 31 papers. Byte-different acquisitions from the repeat phase remain separate; they are neither silently merged nor described as corruption. Preserve both cold and repeat provenance, with each attachment bound to its actual parent PDF and receipt.

Rehash actual artifacts/receipts, recheck formats and official size/MD5 where supplied, and verify attachment parent PDF SHA, sidecar SHA, article ID and DOI. Main failure is never evidence of SI absence. Failed, blocked and unrun cases remain in the denominator. Reuse the original Edge window; ordinary tabs stay background and real manual gates wait. Browser/network caches and authentication remain, including warmed reference pages; empty libraries do not imply cold network caches. Reuse does not imply zero retransmission or requests. Timing excludes recorded interaction waiting and cannot establish a general Internet speed multiplier.

The Windows window-inspection tool stopped because it could not reliably identify the current browser URL. No Windows UI automation was used afterward. The existing AN acceptance process continued; subsequent status came from its own records, without another browser or download controller.

Coverage is limited to listed official files, not exhaustive article completeness or expert gold. This all-positive set cannot measure absence classification or global precision. Reference-collection navigation, graphical-abstract and delayed-rendering errors were corrected before acceptance with evidence retained, without using AN SI recognition to create answers. The 100 MiB cap remains explicit; skipped files are not delivered. No model calls, frontend/production-library edits, release or commit.
