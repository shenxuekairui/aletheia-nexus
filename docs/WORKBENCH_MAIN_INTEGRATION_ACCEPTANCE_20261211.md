# 公开主线本地集成验收：2026-12-11

[English](WORKBENCH_MAIN_INTEGRATION_ACCEPTANCE_20261211.en.md) · [机器记录](validation/workbench-main-integration-20261211.json) · [证据索引](validation/workbench-main-integration-20261211-evidence.json)

## 1. 结论与基线

本地验收通过。用户已授权验收通过后推送公开 `public/main`；本记录是推送前快照，实际更新结果以另存的远端回读回执为准。内部仓库的本地 main 不变，不发布版本。

- 工作树：`F:\Codex\Home\worktrees\workbench-main-integration\aletheia-nexus`；`.codex` 下的别名为 junction，测试使用真实路径，保留符号链接保护。
- 集成分支：`integration/workbench-main-20261211`。
- 已获取并核对的公开主线：`e93b51b594a58d46d9c7aab9f9c03d10373d76ff`；本地 main 保持 `603813978b1d0ab8b43390a11f731165137f692d`。
- 源分支验收记录修正提交：`5e3c2c2a29c7f824ed6a62ed1edada0b29642671`，共集成 36 个主线尚未包含的源提交。
- 合并提交：`07b876f2802d7a2d5c48d26431925d486cc51897`；最终业务/测试基线：`af94a5513a58b356fdfaf67dd33747b4e890d3b6`，tree `b519991b11edd19128b41424cca6f047d996bd58`。本记录随后仅作为文档提交保存。

## 2. 集成范围与行为取舍

整合 SI 获取与浏览器隔离、共享无界面服务、schema/测试基础设施，以及工作台解析状态、任务诊断、标题规则/CAS 和来源消歧，同时保留主线 Windows 短路径快照、离线 HTML 报告与科学复核状态。

13 个冲突文件中，10 个在主线仅有格式变化，已以共同祖先 AST 对比确认；其余保留 Playwright 参数/结果映射和 CDP 默认参数、CNKI 页面关联与新标签完整等待预算，并将主线 SI 终止下载回退修复移到实际 services 实现。71 个格式变更文件经 AST 等价检查。

扩大浏览器回归后补齐：同页与嵌套 PDF 接续复用一个响应流捕获器，并消费已完成文件；无动作机构控件后使用明确可见的出版商登录入口，已进入认证或已有 PDF 控件时不重试；仅允许 PDF viewer 的两个内部资源前缀，仍拒绝私网、file://、浏览器设置页和伪装前缀；原生 Save 依据实际启动参数判定所有权，不能由 selectorEngines 推导共享 CDP 上下文归属。所有文件仍经 PDF、身份、角色、大小与路径校验。

测试夹具复用 an_testkit，精确覆盖 DOI 种子查询，保留 HTTP 403、挑战页保留、错误 CDN 文件拒绝、无关用户页及下载目录不变等断言。没有降低测试阈值或删除失败用例。

## 3. 最终验证

各组独立执行，不相加计数；失败与跳过没有计为通过。

| 检查 | passed | skipped | failed/errors | JUnit 时间 |
| --- | ---: | ---: | ---: | ---: |
| Python 3.11 | 4506 | 166 | 0 | 704.10s |
| Python 3.14 | 4498 | 172 | 0 | 532.52s |
| Browser | 158 | 0 | 0 | 935.70s |
| Real OCR | 2 | 0 | 0 | 18.10s |
| Clean wheel | 1210 | 87 | 0 | 95.40s |

浏览器组包含 5 项工作台 SPA 流程和 1 项 HTML 报告下载流程，以及原生下载、CDP 隔离与认证接续。依赖、ruff lint/格式、语法、冻结基准、解析资格、离线工作台、sdist/wheel 构建、twine、隔离 wheel 导入与 CLI 检查均通过。真实 OCR 验证保留输入与解析工件，覆盖缓存复用、独立新版本、旧工件不变以及混合图文读数/人工复核。

初次合并与工具脚本的失败记录保留为诊断历史，未冒充最终结果。临时进度脚本曾因入口路径及 Windows 多进程入口保护不足失败；最终全量运行使用标准 python -m pytest。详见证据索引和各组 JUnit/日志。

## 4. 边界与后续

本轮仅 Windows 本地验收，Linux 与 Python 3.12/3.13 矩阵留待后续 CI；Tesseract 仅 eng/osd，未验收 chi_sim 中文扫描。浏览器样例不证明真实出版商订阅权限或科学结论准确。

本机无符号链接创建权限，部分动态安全测试跳过；Python 3.14 复用环境缺少 pywintypes，部分 MCP 路径跳过，独立 Python 3.11 环境已覆盖 MCP。精简 wheel 不带 Pillow，相关可选测试在完整环境执行。逐项跳过原因保存在机器记录及 JUnit 中。真实 OCR 测试为进程临时配置 Poppler/Tesseract PATH，未修改全局 PATH。

旧付费调用原始工件未定位，已在此前中英文记录与 JSON 标为历史汇总；费用是 token 用量与配置单价估算，供应商结算及旧密钥扫描范围未独立确认。本轮付费模型调用为 0。

本地证据包：`F:\AI4S\outputs\WORKBENCH_MAIN_INTEGRATION_20261211\local-integration-evidence-final-20261211.zip`；SHA-256：`2fc3ad34e7c89ff9934c1c14d33a4549bcb446c66d8807695954ef66a2595047`。本地备选 PR 草稿在同一证据目录的 `PULL_REQUEST_DRAFT.md`。按新增用户授权，下一步正常快进推送公开 main，不强推或绕过分支保护。推送回执保存为同目录的 `public-main-push-receipt.json`；该回执不属于本推送前证据包。
