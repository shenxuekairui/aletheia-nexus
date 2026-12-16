# SI 跨出版社测试集：20 篇

[English](README.en.md)

状态：**2026-12-03 已完成发现、真实下载及复用的分阶段基准**。实际取得 33 SI + 2 源数据；完整结果、失败及限制见 [报告](../../docs/archive/SI_MODULES_BENCHMARK_20261203.md)。初始清单和原始失败记录保留；当前使用 [manifest.r2.json](manifest.r2.json) 与 [inventory.r2.csv](inventory.r2.csv)。RSC 一条旧地址 404 的现行官方入口复核另见 [reference_review_20261203.json](reference_review_20261203.json)。

20 篇均有独立核实的 SI，覆盖 10 家出版社，每家 2 篇。修订清单共 **33 份 SI、2 份源数据**；另列 **2 份审稿文件**，默认不纳入发现或下载评分。按交付文件计数；ZIP 算一个文件，内部图表、工作表及包内文件不拆计。

勘误：Royal Society 一篇题名的复数词尾修正见 [metadata_errata.json](metadata_errata.json)；原参考采集器漏记 PLOS 第一篇的四份 SI，独立复核官方 Supporting information 后由 1 更正为 5，见 [reference_errata.json](reference_errata.json)。20 个 DOI 不变，两版引擎使用同一修订清单重新评分，不把参考答案错误归为引擎改进。

后续实测说明：Royal 的原题名也出现在第三方 DOI 元数据中，因此最初“抄录错误”的解释不充分；R2 使用官方仓库题名作为发现测试输入。DOI-only 获取仍不输入题名，需引擎自行从精确父 DOI 的官方记录核对，不能通过修改测试输入掩盖该能力缺口。

## 逐篇数量

| 编号 | 出版社 | DOI / 官方文章 | SI | 源数据 | 审稿文件（排除） |
|---|---|---|---:|---:|---:|
| nature-01 | Springer Nature | [10.1038/s41467-025-56189-y](https://www.nature.com/articles/s41467-025-56189-y) | 1 | 1 | 1 |
| nature-02 | Springer Nature | [10.1038/s41467-025-61356-2](https://www.nature.com/articles/s41467-025-61356-2) | 3 | 1 | 1 |
| rsc-01 | RSC | [10.1039/d5se00541h](https://pubs.rsc.org/en/content/articlelanding/2025/se/d5se00541h) | 1 | 0 | 0 |
| rsc-02 | RSC | [10.1039/d4ta08326a](https://pubs.rsc.org/en/content/articlelanding/2025/ta/d4ta08326a) | 1 | 0 | 0 |
| acs-01 | ACS | [10.1021/acs.nanolett.5c01235](https://pubs.acs.org/doi/10.1021/acs.nanolett.5c01235) | 1 | 0 | 0 |
| acs-02 | ACS | [10.1021/acssuschemeng.5c04687](https://pubs.acs.org/doi/10.1021/acssuschemeng.5c04687) | 1 | 0 | 0 |
| aip-01 | AIP | [10.1063/5.0310051](https://pubs.aip.org/aip/adv/article/16/11/115040/3409070/Nature-of-hydrogen-bond-and-its-lifetime-in-alkali) | 1 | 0 | 0 |
| aip-02 | AIP | [10.1063/5.0359709](https://pubs.aip.org/aip/jcp/article/165/17/174503/3408198/Ab-initio-based-intermolecular-potential-for) | 2 | 0 | 0 |
| wiley-01 | Wiley | [10.1002/anie.202522380](https://onlinelibrary.wiley.com/doi/10.1002/anie.202522380) | 1 | 0 | 0 |
| wiley-02 | Wiley | [10.1002/anie.202425402](https://onlinelibrary.wiley.com/doi/10.1002/anie.202425402) | 1 | 0 | 0 |
| elsevier-01 | Elsevier | [10.1016/j.jpowsour.2026.241587](https://www.sciencedirect.com/science/article/pii/S0378775326023372) | 1 | 0 | 0 |
| elsevier-02 | Elsevier | [10.1016/j.nxener.2026.101057](https://www.sciencedirect.com/science/article/pii/S2949821X26005478) | 1 | 0 | 0 |
| royal-01 | Royal Society | [10.1098/rsos.242151](https://royalsocietypublishing.org/doi/10.1098/rsos.242151) | 6 | 0 | 0 |
| royal-02 | Royal Society | [10.1098/rsbl.2025.0319](https://royalsocietypublishing.org/doi/10.1098/rsbl.2025.0319) | 2 | 0 | 0 |
| tandf-01 | Taylor & Francis | [10.1080/14686996.2025.2502324](https://www.tandfonline.com/doi/full/10.1080/14686996.2025.2502324) | 1 | 0 | 0 |
| tandf-02 | Taylor & Francis | [10.1080/00032719.2026.2733498](https://www.tandfonline.com/doi/full/10.1080/00032719.2026.2733498) | 1 | 0 | 0 |
| plos-01 | PLOS | [10.1371/journal.pone.0315974](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0315974) | 5 | 0 | 0 |
| plos-02 | PLOS | [10.1371/journal.pone.0320227](https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0320227) | 1 | 0 | 0 |
| mdpi-01 | MDPI | [10.3390/s26144528](https://www.mdpi.com/1424-8220/26/14/4528) | 1 | 0 | 0 |
| mdpi-02 | MDPI | [10.3390/batteries11060205](https://www.mdpi.com/2313-0105/11/6/205) | 1 | 0 | 0 |
| **总计** | **10 家 / 20 篇** | | **33** | **2** | **2** |

报告摘要文件计数均为 0，单独字段仍保留在机器清单。

## 页面与文件覆盖

- Nature：CDN 附件、多份 SI、源数据、审稿文件的角色区分。
- RSC：旧附件路径与新版无扩展名 PDF 下载入口。
- ACS、AIP、Royal Society、Taylor & Francis：文章入口和官方 Figshare 记录；含一篇 6 文件、多种格式的清单。
- Wiley：Supporting Information 表格、带 DOI 与文件名查询参数的 DOCX 下载。
- Elsevier：动态文章页与 `mmc` CDN 附件。
- PLOS：编号 Supporting Information、用查询参数区分文件。
- MDPI：`/s1` 入口直接交付 ZIP；已观察响应文件名，取消参考采集中的下载，ZIP 内部文件不另计。

清单覆盖 PDF、DOCX、XLSX、ZIP、TIF；格式判断以实际文件字节验证为准，官方标注或链接后缀本身不等于文件验证。

## 文件与参考依据

- [manifest.r2.json](manifest.r2.json)：当前 DOI、题名、页面类型、文件链接、角色、数量及官方证据。原 [manifest.json](manifest.json) 和 [manifest.r1.json](manifest.r1.json) 保留。
- [inventory.r2.csv](inventory.r2.csv)：当前逐篇数量；原 [inventory.csv](inventory.csv) 保留。
- [selection.json](selection.json)：评估前固定的 20 篇选择，不根据 AN 成败换样。
- [reference_annotations.json](reference_annotations.json)：RSC 与 Wiley 官方页面的独立复核记录。
- [freeze.json](freeze.json)：冻结时间、来源哈希及版本。
- [audit.json](audit.json)：离线完整性、新颖性范围及“未运行基准”状态。

参考由助手独立检查官方页面或精确父 DOI 的官方仓库记录得到；AN 发现的额外候选须再从官方来源独立复核，不直接转成参考答案。不标为人工或专家金标准。15 份仓库文件有官方精确大小和 MD5；其余 22 份（含 2 份审稿文件）精确大小未知。Wiley、RSC 近似页面大小不冒充精确字节。未知大小文件在实际传输时仍受 100 MiB 上限约束。

新颖性审计仅覆盖冻结版本 `1f15c6c` 的 `benchmarks`、`docs/validation`、`tests`，20 个 DOI 均无匹配；不声称查遍外部历史。当前 R2 SHA-256：`3e9b082c59768918a72133e85dfa088750a6a95de74a5a48add7555b2e0ad4e7`；原始清单哈希在 `freeze.json` 中保留。

## 基准口径

1. 发现模块：只输入 DOI、标题和文章地址，参考文件 URL 仅供评分；报告已知参考文件召回及遗漏。
2. 完整流程：每篇独立空文库、只输入 DOI；再重复运行同一文库，核验复用文件和来源回执的哈希。
3. 下载模块：明确输入已知官方附件链接与关联证据，验证真实文件、大小、哈希和格式；与发现能力分别计分。
4. 全部复用固定 AN Edge `human-handoff`，不清认证；等待验证码或登录，不自动关页跳过。默认上限 100 MiB，超限单独记状态。空文库不等于浏览器和网络冷缓存。

未记录的、失败的和等待中的案例保留在 20 篇分母中；额外发现候选需独立复核，不直接算误报。只衡量所列官方清单的已知参考覆盖，不推断整篇文章绝无遗漏。本集全部为正例，不能单独衡量“未发现 SI”的正确性、真实超大文件策略或假阳性率；这些需另补受控集。

运行工具为 `scripts/benchmark_si_modules.py`；原始结果和代码哈希按轮次保存。仅优化 SI 及其必需的共享浏览器传输机制，前端和生产文库未改动，没有模型调用。普通标签在后台创建；只有真实人工验证才显示页面。最终结果以独立基准报告为准。
