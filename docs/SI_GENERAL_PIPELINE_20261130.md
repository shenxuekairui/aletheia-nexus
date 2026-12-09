# 通用 SI 管线与正文联动验收（2026-11-30）

[English](SI_GENERAL_PIPELINE_20261130.en.md)

本轮目标是提高跨出版社的识别、交付、验证与复用能力。改动位于 `an-v082-storage`，HEAD 仍为 `5ac7db2`，源码增量尚未提交或发布。它续接并修正[固定窗口阶段记录](SI_FIXED_WINDOW_20261130.md)，不覆盖原失败记录。

## 共享流程

```mermaid
flowchart LR
    A[独立 DOI 获取 SI] --> C[核验论文身份与官方来源]
    B[已验证正文的下载任务] --> C
    C --> D[合并文章页、附件目录、结构化数据与官方仓库清单]
    D --> E[角色分类、去重、文件数与大小限制]
    E --> F[HTTP 或同一 AN Edge 会话交付]
    F --> G[格式、SHA、官方校验和与归档 CRC]
    G --> H[保存来源记录与附件]
    H --> I[关联正文及其来源记录哈希]
```

- **识别**：在现有显式链接与 Figshare/PMC 路线外，通用 HTML 识别支持锚点和按钮的 `data-download-url`、`data-download-href`、`data-href`、`data-url` 及嵌套文字；JSON-LD 支持论文关联的附件及一层 `encoding`/`DataDownload`；目录页按既有两页/一层上限扩展。短标签如 Supplement、Supplement 1 也可识别。不会执行网页脚本来猜下载地址；同行评审、源数据和报告摘要角色优先于模糊的 Supplement 标签。
- **下载**：正文和 SI 的已完成原生浏览器文件共用分块暂存与 SHA-256，采用 1 MiB 块，避免整文件读入后再复制。文件前置大小检查、传输字节限制、零字节拒绝、所属页面/框架/下载事件约束保留。
- **验证**：保留 DOI/题名/版本、官方来源、文件类型、官方大小/MD5（存在时）、SHA 和父文来源检查。ZIP、OOXML、OpenDocument 在既有成员数、声明大小、加密与格式门禁后增加内部 CRC 检查；不展开到文件系统或执行内容。绑定同 SHA 正文为其自身 SI 会被拒绝。
- **复用**：独立 SI 获取及默认关联只核查当前 DOI 的文件目录一次，避免列出全库并反复读取同一文件哈希。相同角色与内容继续去重，已有文件和回执不覆盖。
- **结果一致**：独立 SI 与正文关联 SI 共用状态汇总。清洁且未截断的空结果为 `SI_NOT_FOUND`（未发现 SI）；发现失败、截断、待人工处理和文件过大各自保留。正文有效且未发现 SI 的任务可正常完成，正文不会因为没有 SI 被误记失败。

## 正文和 SI 的真实联动

在空文库中以 DOI `10.1098/rspa.2024.0224` 启动正常 `AcquisitionService` 任务并启用 SI。同一固定 AN Edge `human-handoff` 窗口完成：

| 材料 | 实际字节 | 状态 |
| --- | ---: | --- |
| 正文 PDF | 3,315,884 | VERIFIED |
| SI PDF | 334,595 | 已验证并关联 |
| SI MP4 | 777,501 | 已验证并关联 |
| SI MP4 | 705,605 | 已验证并关联 |

整体及 SI 均为 `COMPLETED`，文库登记 1 篇 ARTICLE 和 3 份 SUPPLEMENT。三份附件的父文 PDF 与来源记录哈希均匹配，且附件 SHA 不等于正文 SHA。没有模型调用。文件包：`F:/AI4S/outputs/AN_SI_GENERAL_20261130/AN_Edge_main_and_3_SI_20261130.zip`，包含实际文件、来源记录和哈希清单，不含浏览器认证或工作区。

该批次使用现有本机 CDP 端点，设置 `cdp_resume_existing_page=False`，以同窗口内自有临时标签处理新任务，没有启动新窗口。此前一次驱动上下文缺少接口、一次复用不匹配文章页的失败均保留在 `coupled-rspa/` 和 `coupled-rspa-live/`；成功证据在 `coupled-rspa-batch/`。真实运行源码快照在该目录 `protocol.json`；之后的通用角色优先级、阅读页流式暂存与提示修复由最终回归验证，不冒充在完全相同源码字节上重跑了公网任务。

## 控制条件下的性能证据

同一 17 文件样本库、复用 1 份现有 RSC SI，发现使用本地夹具，不计网络性能。暂存测试输入为 16 MiB，导入在内存计量之前完成：

| 指标 | 前一阶段安装包 | 当前源码 |
| --- | ---: | ---: |
| 文件正文 SHA 读取次数 | 35 | 1 |
| 用于 SHA 的读取字节 | 39,651,867 | 1,106,403 |
| 暂存 Python 峰值内存 | 16,911,115 | 2,363,065 |

记录位于 `benchmark-before-staging-only/`、`benchmark-after-staging-only/`。这是局部 I/O 和 Python 分配量的比较，不能推导公网吞吐、全库耗时或所有文件大小下的速度倍数。

## 固定窗口、等待与状态

修复了共用浏览器连接对“未列出、空 URL、无窗口、无 opener”的内部目标初始化卡住的问题：仅在有充分证据时用本机临时协议中继忽略该目标的附加事件，分离自己的调试会话，不关闭真实标签，不读取认证或更改代理。可见空白页、身份发生变化或证据不全的目标不被过滤。共享挑战等待现在先尝试将实际门禁页置前，再通知用户；仍需人工完成登录或 CAPTCHA。

AN 保持唤醒 helper 已在原会话运行，状态文件为 `F:/AI4S/outputs/AN_SI_FIXED_WINDOW_20261130/awake-state.json`。它定期维持 AN 页面的 DevTools 生命周期活动，不改 Edge 睡眠设置，不启动丢失的浏览器。命令 `aletheia-nexus browser-awake --profile human-handoff --stop-file <停止文件>`；创建停止文件即可退出 helper，浏览器保留。此能力仅在 helper 和原浏览器运行时有效，不是系统重启后永久生效的设置。

AIP `10.1063/5.0336439` 已在用户登录后确认文章身份，检查当前官方文章页及公开仓库路线，结果为 **未发现 SI**，没有附件错误。隐藏的 Supplementary Material 导航项本身不作为附件证据。它不再列为“无权限”。详细证据在 `AN_SI_FIXED_WINDOW_20261130/aip-confirmed-absence/`。

默认 **100 MiB / 104,857,600 字节** 上限保留；超限使用 `SKIPPED_TOO_LARGE`（文件过大，未下载），UI 和 CLI `--max-bytes` 可主动调高。193,367,083 字节的已知 Royal Society ZIP 默认未下载，不能计为交付。

## 验证与真实边界

最终全套 **4360 passed / 156 skipped**，针对性检查 **224 passed**，隔离安装包 **202 passed / 1 skipped**；详情及源码哈希见[机器记录](validation/si-general-pipeline-20261130.json)。开发 wheel 235 个 Python 模块与最终源码逐字节一致，独立安装目录验证不修改全局 Python。Ruff 检查及本次改动文件格式检查通过；全仓格式检查仍报告未改动的 `workbench/ui.py` 基线排版差异，未顺带重排。

此前真实取得的 **13 篇 17 份 SI / 19,272,732 字节**重新校验类型、哈希与来源，原文件和回执不变；四份 DOCX 和一份 ZIP 通过新增 CRC 检查。来源为 ACS、AIP、Taylor & Francis、Royal Society、Wiley、RSC、Elsevier。当前联动的三份 SI 已在这 17 份的唯一内容集合中，不重复计数。

没有建立全部出版社或全部 SI 的穷尽金标准。COMPLETED 表示本次支持范围内发现的文件处理完成；CRC/格式/身份核验不保证科学内容正确或语义完整。Springer 浏览器侧阻挡仍待处理，MDPI 仅为已检查路线未发现。旧失败和分阶段结果均保留；没有修改生产文库、认证状态、系统代理，也没有付费模型调用或正式发布。
