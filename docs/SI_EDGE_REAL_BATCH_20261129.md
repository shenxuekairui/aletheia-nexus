# AN Edge 真实批量 SI 交付（2026-11-29）

[English](SI_EDGE_REAL_BATCH_20261129.en.md)

> 后续复核：[2026-11-30 完整性与自动等待报告](SI_COMPLETENESS_20261130.md) 发现并补回一份漏下的 PMC PDF，现为 11 篇、15 份文件；原 7 个交互状态并非全为验证码，另有 193 MB ZIP 仍未完成。以下保留原冻结批次口径，不将 `COMPLETED` 解释为穷尽整篇所有 SI。

**本轮达到真实批量保存文件：固定 20 篇 DOI 输入，11 篇取得 14 份 SI，共 16,269,479 字节。** 使用 AN 自身的 Edge 浏览器会话和产品共享服务；不是夹具文件、旧本地 PDF 导入或手工提供 SI URL。更早“没有最终保存文件”的记录已被本轮后续交付更新，但原失败回执继续保留。

## 实现与实际根因

1. 本机 DNS 将部分公开域名解析到 `198.18.*`，原生 HTTP 的安全检查拒绝访问。旧命名浏览器还曾遇代理连接失败。使用新的 AN Edge 命名会话和显式本次直连，保持 Windows 代理与旧登录会话不变；未放宽原生 DNS/SSRF 检查。
2. 官方 ACS、AIP、Royal Society、Taylor & Francis 的 Figshare 清单原先仅支持原生 HTTP。在已授权 AN 浏览器中增加固定公开 API 的 GET 导航，使用官方 `resource_doi` 筛选及记录 ID，复用原有父文 DOI、题名、门户、附件 DOI、公开状态、文件大小/MD5 校验。不读取账号 API，不开放任意仓库来源。
3. Edge 的下载事件可能只报告最终 S3 URL，而未再次触发 Playwright 路由回调；原逻辑因此把已下载文件当作不属于任务。现在仅对**清单确认的准确文件 ID、名称、出版社存储桶及所属框架**关联该事件，仍需真实完成、大小、格式、MD5 和 SHA-256 校验后才能登记。
4. SI CLI 默认 Edge，增加 `--direct-connection`。公开 HTTP 仍为默认；显式 `--browser` 后才启用会话。原正文关联 SI 入口与独立 SI 共用该路线，不建立另一套下载器。MCP 授权仍保持原公开 HTTP 范围。

官方 API 对 `resource_doi` 的公开筛选参见 [Figshare 文档](https://docs.figshare.com/old_docs/api/articles/)。读取浏览器观察到的公开 JSON 文本并保留哈希与传输方式，不把 DOM 表示哈希冒充抓包取得的原始 HTTP 字节哈希。

## 固定批次及结果

从既有 67 篇回归清单，在执行前选择所有 ACS/AIP/Royal Society/Taylor & Francis 的 15 篇，再包含全部 5 篇历史疑难样本，共 20 篇。清单和产品源码哈希保存在机器记录。所有输入仅为 DOI；没有题名答案、SI URL、正文或旧缓存文件。使用新的空文库，Edge `si-bulk-edge-20261129`，单文件上限 100 MiB、每篇最多 20 个附件、请求超时 25 秒。没有模型调用或人工解验证码。

| 结果 | 篇数 | 含义 |
| --- | ---: | --- |
| COMPLETED | 10 | 本次发现并支持的附件均已交付 |
| PARTIAL | 1 | 已保存 1 份 SI；另一份 ZIP 超过 100 MiB 上限，未下载 |
| INTERACTION_REQUIRED | 7 | 准确官方文章页仍需人工验证，无文件交付 |
| FAILED | 1 | Springer 导航/观察未完成 |
| NOT_FOUND | 1 | MDPI 身份确认后未发现支持的明确 SI 链接 |

这批样本没有逐篇建立“确有 SI”的完整金标准；11/20 是实测交付观察，不是全部出版社 SI 的召回率。部分完成也不计为完整覆盖。

| 出版社 | 取得 SI 的论文数 | SI 文件数 |
| --- | ---: | ---: |
| ACS | 3 | 3 |
| AIP | 2 | 3 |
| Taylor & Francis | 1 | 2 |
| Wiley | 1 | 1 |
| Royal Society | 4 | 5 |

14 份均为 `SUPPLEMENT`，包括 PDF 6、DOCX 3、PNG 1、MP4 2、CSV 1、ZIP 1。逐份重新验证磁盘大小、SHA-256、来源记录和格式；13 份有官方清单 MD5/大小并全部匹配。Wiley `10.1002/cctc.202201687` 的 1,236,133 字节 PDF 来自确认父文 DOI 的官方文章页明确 SI 链接，记录本地 SHA-256，没有伪称存在官方 MD5。它是此前历史疑难样本的真实恢复。

所有文件仍为 `DOI_ONLY`、正文 `NOT_REQUESTED`，文库 ARTICLE 数为 0；没有正文伪造、自动解析或修改旧研究材料。ZIP 只验证目录/CRC，没有解压或执行。另用正式 CLI 对两篇 ACS/AIP 论文取得 3 份真实文件，作为入口预检，不加入 20 篇分母。

Royal Society `10.1098/rspb.2022.1062` 的额外 ZIP 为历史记录约 193 MB，超过本次 100 MiB 上限；本轮只声称 PDF 已交付，没有把它标为整篇完全成功。

## 回归、安装及剩余边界

最终全套、Edge 回归、隔离安装和重复补取结果见[机器验收记录](validation/si-edge-real-batch-20261129.json)。本轮浏览器实测及新增浏览器回归统一使用 Edge。最初 Edge 回归中，原测试把浏览器自身的 `edge://downloads-hub/` 当作新增用户标签页而失败；已按该准确内部页面区分，仍核对所有原有页未关闭、未导航及原页面标记不变。

- 全套：**4289 passed / 154 skipped，零失败**。
- Edge 浏览器验收：**18 passed**，含真实浏览器的清单、CDN 文件归属、PDF/PNG 与原生保存测试。
- 隔离安装包相关测试：**161 passed**；232 个 Python 模块与实测源码逐字节匹配。
- 11 篇成功取得 SI 的论文在新命名 Edge 会话重复补取，**14 份全部 REUSED、新保存 0 份**；原文件与来源记录哈希保持。
- wheel SHA-256：`3c78676be9437842fd4418aa2043fd57dd6fa46d37d24a5a2e68d7ff451879a9`。

批次下载完成后，第一版汇总脚本错误地假定每个来源都具有 Figshare MD5 字段，在 Wiley 官方文章页附件处报错。产品结果 JSON 和全部文件已经落盘且保留；修正后的独立核验分别处理两种来源，未改下载结果或伪造缺失字段。原脚本失败和前一轮原生下载关联失败均保留。

第一次在同名 Edge 会话重复补取时，本机 CDP WebSocket 已连接但现有页面初始化超时；未自动关闭等待验证页，也未覆盖已交付文件。此项及使用新命名 Edge 会话的后续复测均单独记录，不改变首轮批量交付数字。验证码、限流、浏览器连接和超大附件仍需按实况处理。

完整证据根：`F:/AI4S/outputs/AN_SI_BULK_REAL_20261129/`。主要文件为 `batch-manifest.json`、`batch-final/execution.json`、`result.json`、`verified-summary.json`、`SI_files.csv`、各次失败日志及开发 wheel。可交付文件包为 `AN_Edge_真实批量SI_11篇14文件.zip`，包含原文件、来源记录、哈希清单和固定批次输入，不含浏览器认证目录。

使用步骤与 CLI 示例见[工作台手册](WORKBENCH_USER_GUIDE.md#无需正文独立获取-si)。当前变更仍位于 `an-v082-storage` 工作树的 `feat/si-independent-acquisition`，基线 `5ac7db2`；开发包不等于已正式发布。
