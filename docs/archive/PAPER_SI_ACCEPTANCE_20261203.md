# 新 20 篇正文与 SI 联合验收：2026-12-03

[English](PAPER_SI_ACCEPTANCE_20261203.en.md)

当前引擎的独立样本验收，20 新 DOI、10 家出版社各 2 篇，34 SI + 2 源数据，另 2 审稿文件不评分。参考文件在获取前独立核对并冻结；输入引擎的只有 DOI。引擎版本 `b3f7c6d7461384cfe302697605546d6c2d10f8d91de7307f40f85489625bd9a6`，全程不修改生产代码，未按成败换样。

报告状态：**最终报告**；运行状态 `FINISHED`，已记录同库复测 20/20。以下首轮计分使用全部 20 篇；未完成的复测不冒充通过。

验收结论：**ACCEPTANCE_NOT_MET**。正文验证 **20/20**；正文与全部已列 SI 同时成功 **18/20**；严格流程完成 **16/20**。联合路线实际交付已列附件 **34/36**；正文失败后的独立 SI 诊断另取得 **0** 个参考文件，不计作联动成功。有效复用 **7/20**；文件/来源/父文关联审计错误 **0**。

已列参考发现 35/36。复测中内容与原文库一致且参考齐全的案例 8；内容一致不等于复用路径或回执一致。同库复测是再次提交新任务，不是复用原 checkpoint 的恢复入口；原任务恢复入口没有由本轮单独验收。新的获取回执与原回执不同时分别保留，不能称为原文件损坏，也不能称为稳定复用通过。

| 案例 | 出版社 | 正文 | SI 状态 | 联合参考交付 | 独立 SI 诊断 | 复用核验 |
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

首轮两个明确缺口分别位于不同模块：Elsevier-02 的 MP4 已发现，实际返回 `200 video/mp4`，随后是 `206` 分段媒体响应，但 30 秒内没有形成 AN 所属的完成下载，因此不能把视频可播放当成文件已保存；这份文件约 1.89 MB，没有触及 100 MiB 上限。MDPI-01 的正文已经验证，但 SI 来源检查出现 `about:blank`、DOI 入口的 URL 守卫错误和 `BROWSER_PAGE_UNAVAILABLE`，没有进入附件交付；证据指向正文与 SI 的来源页衔接，根因仍待下一轮模块调查，不能归因为没有 SI。

Royal-01 与 T&F-02 的全部已列参考文件已取得，但严格状态为 PARTIAL：前者正确拒绝仅含外部托管说明的额外 ZIP，后者有另一附件入口返回 INTERACTION_REQUIRED。不能把额外入口失败算成已列参考遗漏，也不能把严格状态改成 COMPLETED。这些失败和对应原始诊断全部保留。下一轮优化应依次处理通用内嵌媒体交付、正文到 SI 的可靠来源上下文、同库新任务的身份与来源复用；本次验收没有实施这些改动。

本次时间记录（含已完成行，秒）：

| Mode | Recorded | Wall seconds | Interaction wait seconds | Active seconds |
|---|---:|---:|---:|---:|
| cold | 20 | 1981.87 | 881.10 | 1100.78 |
| diagnostic | 0 | 0.00 | 0.00 | 0.00 |
| warm | 20 | 4749.80 | 3907.00 | 842.81 |

失败与部分完成的原始原因：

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

证据：[冻结清单](../benchmarks/paper_si_acceptance_20261203/manifest.json)、[逐篇 CSV](F:/AI4S/outputs/P20A_REPORT_20261203/per-paper.csv)、[原始结果](F:/AI4S/outputs/P20A_20261203/results.jsonl)、[输入及源码哈希](F:/AI4S/outputs/P20A_20261203/protocol.json)、[机器记录](validation/paper-si-acceptance-20261203.json)。[真实文件包](F:/AI4S/outputs/P20A_REPORT_20261203/AN_main_and_SI_20papers.zip)共 67 个文件、265097743 字节，含正文/附件来源回执与索引，不包含失败或未验证文件；角色为 `{'SUPPLEMENT': 32, 'PEER_REVIEW': 2, 'SOURCE_DATA': 2, 'ARTICLE': 31}`。正文失败时的附件按 DOI_ONLY 诊断单列。

包内有 31 份不同 SHA 的正文文件，对应的是同一批 20 篇论文，不是 31 篇；复测重新取得的字节不同版本分别保留，不擅自合并，也不把 SHA 差异称为内容损坏。首轮与复测的已验证来源记录均保留，附件各自绑定实际取得的父正文与回执。

逐文件重新核验 SHA、格式及来源回执；已知官方 MD5/大小再独立核对，关联附件必须同时匹配父正文 PDF、sidecar、文章 ID 和 DOI。正文未取得时，SI 状态为未执行或独立诊断，不误报没有 SI。静态页面、官方仓库、动态 CDN、直接 ZIP、RAR、视频和文本数据均按冻结清单保留原分母。

全部使用固定 AN Edge human-handoff，普通标签后台，真实门禁保持等待。浏览器、网络缓存及认证保留；空文库仅指初始文献存储为空，参考采集会预热页面。活动耗时排除交互等待，但不是可推广的冷网络速度基准。复用成功不保证没有页面请求或镜像重传。

Windows 窗口核对工具因无法可靠识别当前浏览器 URL 而停止；之后没有再使用 Windows UI 自动化操作浏览器。既有 AN 验收任务继续运行，后续状态来自该进程的记录，未另外启动浏览器或下载控制器。

结果仅证明已列官方清单的覆盖；全文章穷尽完整性 UNCONFIRMED，参考为助手复核而非专家金标准。全正例集不能测无 SI 分类正确率或全网精确率。旧 linkinghub 导航错误、图形摘要误列及延迟加载造成的参考采集问题均在正式验收前修正并保留证据，没有用 AN 识别结果生成答案。单文件默认 100 MiB，超限仍单列，未将跳过算作下载。没有模型调用、前端或生产文库修改、发布或提交。
