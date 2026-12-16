# 溯光（Aletheia Nexus）使用说明书

[English](USER_MANUAL.en.md) · 中文为主文档，英文逐节对照。

本手册对应 **v0.9.0**，包含图形工作台、自然语言 CLI 和本地 stdio MCP。
正式发行身份以 [GitHub Releases](https://github.com/shenxuekairui/aletheia-nexus/releases)及
[PyPI 项目页](https://pypi.org/project/aletheia-nexus/)为准；源码中的版本号不代表包已上传。

普通使用优先查看 [工作台手册](WORKBENCH_USER_GUIDE.md)、
[自然语言与 MCP 指南](V08_ENTRYPOINTS.md)及 [v0.8 科研任务指南](V08_USER_GUIDE.md)。
`research run/export/revise`、DeepSeek 配置、自定义字段、原页核对、结果复用和修订均走同一科研引擎。
新建自然语言任务和工作台任务默认先读后组装；既有任务省略策略时保持原直接提取行为。
v0.8 的历史资料包括[科研验收记录](archive/V08_ACCEPTANCE.md)、
[十篇论文对照](V08_TEN_PAPER_COMPARISON.md)、[整合发布检查](archive/V08_RELEASE_ACCEPTANCE.md)和
[发布说明](archive/RELEASE_NOTES_v0.8.1.md)。科研结论仍需回到原文核对。

### Windows 安装包首次使用

安装前核对 [GitHub Releases](https://github.com/shenxuekairui/aletheia-nexus/releases) 中同版本安装包的 SHA-256。首次安装选空目录，文库、索引和工作区保存在程序目录之外。安装后从开始菜单打开“溯光（Aletheia Nexus）”。工作台可使用本机兼容的 Edge 或 Chrome，无需另装 Python。登录或验证由本人在专用浏览器中完成。

在“获取论文 → 本地 PDF 导入”选择文件，提交后到“任务中心”查看逐份结果。导入成功后，在“文献库”打开论文并解析，再到“科研检索”查找一个词并跳回原页。
已有正文时，在“文献库”选中论文，点击“联网补抓 SI”。只需要附件时，在“获取论文 → 独立 SI 获取池”输入 DOI。
重试前在“任务中心”查看缺件与来源提示。

在“研究任务”选择本地模式，程序会整理原文材料，供你核对。任务显示“材料已准备”时，可在任务详情下载 Markdown 报告。报告可能含有原文片段和本机路径，分享前请检查。本地备料不提取字段，也不产生模型调用费用。需要 AI 分析时，请另选相应模式，核对发送范围和费用后再授权。

若要使用随包命令行，在安装目录打开 PowerShell 并运行 `.\aletheia-nexus.cmd doctor`。MCP 需单独安装 Python 版。

### Python 工作台启动

已安装带 `ui` 的 Python 包后运行以下命令。从源码使用时，先在项目根目录执行 `python -m pip install -e ".[ui,mcp]"`。

```powershell
aletheia-nexus ui
```

访问 `http://127.0.0.1:8080`；关闭服务后重新运行启动命令，无需重新安装。
省略工作区或文库参数时，优先读取用户保存位置，否则使用用户主目录中的 `.aletheia-nexus/workbench` 和 `.aletheia-nexus/library`，不依赖启动目录、不要求管理员权限。
索引仍为 JSON，默认在文库的 `.an-workbench`，可用 `--library-state-dir` 单独指定。
在“设置 → 三类目录与迁移”中可打开目录、选择新位置、保留原数据迁移或使用空目录；路径配置独立于工作区保存。
升级后先检查三个目录。若原有数据未显示，可用 `--library`、`--library-state-dir` 或 `--workspace` 指定原位置。只有需要搬移数据时才选择空目录作为迁移目标。详细步骤见[数据存储管理](WORKBENCH_USER_GUIDE.md#数据存储管理)。MCP 省略路径时使用相同配置。

下文保留从 **v0.7.2** 延续的获取、核验、解析和本地文库 CLI，面向需要获取、核验、整理和解析文献的研究人员。
AN 提供从 DOI/书目输入，到本地 PDF 与来源记录，再到可检索、可导出的结构化内容的工作流。
支持无 DOI 文献、本地登记、PDF 补充材料、跨文献检索及按结果导出。
首次使用请先看 [README](../README.md#快速开始)，日常操作见[工作台手册](WORKBENCH_USER_GUIDE.md)。
[0.7.2 工作流程](archive/V072_RESEARCH_WORKFLOW.md)、[v0.7.2 发布说明](archive/RELEASE_NOTES_v0.7.2.md)和第 10 节保留当时的操作及验收记录。

AN 尽可能使用公开路径、已授权的官方 API 和用户自己的浏览器会话获取文件；只有 PDF 结构、论文身份和正文角色通过检查，才标记为 `VERIFIED`。AN 不提供订阅权限，也不会代替用户输入密码、MFA 或验证码。

解析后请核对数值、单位、指标与实验条件，尤其要回到原页查看图内的小字和化学式。
`PARSED` 表示解析已完成，科研数据仍需逐项核实。v0.7.2 的样本与量化结果见[历史科研验收说明](archive/V072_PRACTICAL_ACCEPTANCE.md)。

## 1. 环境与安装

使用 Windows 安装包可跳过本节。单独安装 Python 版需要 Python 3.11 或更高版本。以下示例在 Windows PowerShell 中创建独立环境。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install aletheia-nexus
aletheia-nexus doctor
aletheia-nexus acquire 10.1371/journal.pone.0310216 --public-only --output-dir downloads/first-paper
```

`--public-only` 仅使用公开渠道，可输入单篇 DOI 或每篇均含 DOI 的清单，无需浏览器依赖。请查看每篇的核验状态。脚本需要在任一篇未核验时返回非零退出码，可加 `--fail-on-unverified`。

只安装基础 CLI 后若需交互式获取，运行 `python -m pip install "aletheia-nexus[browser]"`，再用 `aletheia-nexus doctor` 检查本机浏览器是否可用。开发者从仓库根目录执行 `python -m pip install -e ".[dev,browser]"`。如果 PyPI 项目页尚未显示目标版本，不要误以为仅有 GitHub Release 就代表上传成功。正式使用时可将输出目录放在仓库外，以便代码与下载文件分开管理。需要联网访问 DOI、元数据服务和出版社；机构授权仍由出版社和当前账号决定。浏览器使用独立的持久配置目录，可能包含登录状态，应像账号资料一样保护，不要提交或分享。

## 2. 准备文献清单

批量命令支持以下三种输入：

- `.txt`：每行一个 DOI；空行与 `#` 开头的注释行跳过。
- `.json`：DOI 字符串或书目对象组成的列表；对象至少提供 `doi` 或 `title`。
- `.csv`：`doi` / `title` 列；同样可增加 `authors`、`journal`、`year`、`volume`、`issue`、`pages`、`cnki_id`。JSON 作者是列表，CSV 作者用英文分号分隔。

推荐为困难论文提供准确标题。标题可帮助 AN 区分正文、补充材料以及网页指向的错误论文；特别是 PDF 内未印 DOI、标题文字提取错乱、或需要导入已有文件时。

分类输入还支持 `folder`（输出根目录内的相对文件夹）、`filename`（可选自定义名称）、`tags`（JSON 列表或 CSV 英文分号分隔）。默认文件名为“年份-期刊-标题”，末尾保留身份和内容短码；缺失字段省略，不虚构，不批量改名旧文件。使用 `aletheia-nexus library DIR --folder 分类 --tag 标签` 查看，`aletheia-nexus library tag PAPER.pdf --add 已阅读` 修改独立标签。标签不会改写获取或解析证据，损坏的标签会警告而不会隐藏论文。详见[分类输入示例](../examples/classified-papers.json)。

```json
[
  {"doi": "10.1021/example", "title": "The Exact Article Title"},
  "10.1038/example"
]
```

真实 DOI-only 输入可参考仓库里的 [`benchmarks/user_20260923_20_with_titles.json`](../benchmarks/user_20260923_20_with_titles.json)（仅 2 篇附显式标题）；如需可重复的获取层测试，请用 [`benchmarks/user_20260923_20_frozen.json`](../benchmarks/user_20260923_20_frozen.json)。`publisher` 是基准记录字段，`year` 会保留为书目约束，均不作为访问凭据。DOI 会标准化；书目请求按全部约束去重及恢复，不会把同 DOI 不同题名合并。保留完全重复项用 `--keep-duplicates`。详情见 [`benchmarks/README.md`](../benchmarks/README.md)。

## 3. 最常用的批量运行方式

批量获取按顺序处理论文。公开渠道或已获授权的 API 可以直接交付正文时，无需操作浏览器。需要机构登录、MFA 或验证码时，请在溯光专用窗口中完成操作，并保留目标论文页供程序复查。未传 `--interaction-timeout` 时，人工等待没有预设时限。

通常无需配置调试端口：直接执行 `aletheia-nexus acquire dois.json --output-dir downloads/my-batch` 即可。默认普通启动模式使用 AN 独立配置、跟随系统代理设置，并在客户端结束后保留窗口与认证；需要绕过浏览器代理时显式使用 `--direct-connection`。任务结束后可手动关闭该 AN 窗口；下次运行复用同一配置。需要程序托管窗口生命周期时使用 `--browser-launch-mode managed`。以下 CDP 示例保留给明确需要接管本地端口的用户。

```powershell
aletheia-nexus acquire dois.json `
  --output-dir downloads/my-batch `
  --cdp-endpoint http://127.0.0.1:9222 `
  --cdp-navigate
```

当指定的本机调试端点尚未运行时，CLI 默认自动启动 AN 专用 Edge/Chrome，使用持久配置目录，逐篇打开页面。同一个浏览器会话会复用有效的 cookie 与机构认证状态；AN 不会读取、打印或写入 cookie 值。`--cdp-navigate` 表示批量任务逐篇导航；不加时会优先尝试接管当前已打开的匹配论文标签。专用浏览器默认跟随系统代理设置，系统没有代理时自然直连。`--direct-connection` 显式绕过浏览器代理，`--browser-use-system-proxy` 显式选择系统模式；两者不能同时使用。选项只影响新启动的 AN 浏览器；附加到已运行的外部 CDP 浏览器时，网络设置仍由该浏览器决定。

Windows 上若 AN 自带的 Playwright 浏览器反复遇到验证、但普通 Edge 能打开同一篇论文，可先用**单篇 DOI**试下面的独立 Edge 路径（仅在信任当前系统代理时保留最后一个参数）：

```powershell
aletheia-nexus acquire 10.1039/D6TA02244H `
  --output-dir downloads/edge-check `
  --profile my-institution `
  --cdp-endpoint http://127.0.0.1:9222 `
  --cdp-navigate `
  --browser-use-system-proxy `
  --interaction-timeout 180
```

AN 会在该本机端口未被占用时启动独立 Edge，不修改日常 Edge；若端口已有浏览器，则会附加到现有会话，运行前务必确认那是你期望的 AN 浏览器。调试端口只应绑定本机，使用完毕关闭该专用浏览器。这个方式不会绕过验证码或保证出版社放行。

持久下载应使用 Chromium/Edge/Chrome >=155：152–154 有历史下载对象的上游崩溃缺陷，AN 会拒绝开始下载，不清理配置或历史。Windows / Linux x64 可运行 `aletheia-nexus browser-install` 部署官方 Chrome for Testing 到 AN 独立目录，安装版无需源码仓库；旧脚本仍兼容。Windows 默认优先 >=155 的稳定版 Edge/Chrome，否则选择独立运行时，headless 也支持。`--executable-path PATH` 可指定修复版，不与 `--channel` 或 CDP 混用。批量默认配置名 `human-handoff`，目录为用户主目录的 `.aletheia-nexus/browser-profiles/`。隔离不同机构、账号或浏览器引擎时使用不同 `--profile NAME`，自定位置用 `--profile-root DIR`。CDP 已有浏览器时，**单改 `--profile` 不会切换实际配置**。不要上传专用配置。新启动会话默认跟随系统代理；显式 `--direct-connection` 选择直连，但不改变已有外部 CDP 会话网络。一次任务内不自动切换模式；普通启动发现现有 AN 窗口模式不同会报错，需要先关闭该专用窗口再应用新模式，或显式沿用原模式。系统模式不冻结用户在操作系统中修改的代理/VPN 设置。

如需无人值守运行（不等待人工登录或验证码）：

```powershell
aletheia-nexus acquire dois.txt `
  --output-dir downloads/unattended `
  --non-interactive
```

`--non-interactive` **不会禁用浏览器或官方 API**：已经有效的授权会话仍可能被复用，也可能自动打开浏览器；它只禁止等待人工操作。无人值守不等于绕过登录。遇到需要账号、订阅或验证的站点，AN 会记录相应状态；若站点未给出可识别的访问提示，也可能是 `EXHAUSTED`，需要查看报告诊断。若上层脚本要求每个输入条目都验证成功，请再加 `--fail-on-unverified`。

当 OpenAlex 候选包含 PMC 记录时，AN 会先查询 PMC Article Datasets 的官方 AWS 公共数据桶，并优先验证其中的 PDF。该路径适配了 PMC 于 2026 年 8 月完成的数据分发迁移，不抓取 PMC 文章网页，也不依赖已下线的旧 OA Web Service。若文章不属于可自动获取的数据集、没有 PDF、已撤回，或元数据 DOI 不一致，AN 不会把该对象当作候选。

常规获取流程还支持按需 Crossref 资源补充：原有公开、官方接口、出版社浏览器和适用的知网路线未取得论文后，才检查 Crossref 登记的全文链接及主资源地址。优先复用本篇已经取得的元数据；尚未查询且允许自动元数据时，最多新增一次 Crossref 请求，之前失败的元数据查询不在此重复。已成功、待登录/验证码、已发起下载或保留待核验文件时不启动补充。仅尝试未访问过的新地址，最多 4 条，并共享剩余浏览器路线限额；不会替换原候选或改变原路线顺序。XML/纯文本接口、仅用于相似性检查的地址不作为 PDF 候选；链接存在不代表开放获取，仍执行原有访问交互与正文核验。`--public-only` 保持原公开获取流程，不额外启动此浏览器补充。

### 常用开关

| 参数 | 用途 |
| --- | --- |
| `--output-dir DIR` | 保存 PDF、逐篇记录、检查点和批次报告。 |
| `--cdp-endpoint URL` | 连接本机 AN 浏览器调试端点。 |
| `--cdp-navigate` | 为批次逐篇导航，不强行复用当前标签。 |
| `--profile NAME` / `--profile-root DIR` | 隔离并保存特定机构或账号的浏览器状态。 |
| `--no-start-browser-if-needed` | 本机 CDP 端点不可用时不自动启动 Edge/Chrome。 |
| `--browser-use-system-proxy` | 显式跟随操作系统代理设置，也是新启动浏览器的默认行为；不修改系统设置。 |
| `--direct-connection` | 显式绕过浏览器代理；别名 `--browser-direct-connection`。与系统模式选项互斥，任务内保持选定模式。 |
| `--interaction-timeout N` | 最多等待人工登录/验证 N 秒；省略则持续等待。 |
| `--stop-on-interaction` | 当前 DOI 仍需交互时停止整批；默认继续后续 DOI。 |
| `--non-interactive` | 无人值守，不等待人工登录或验证码。 |
| `--no-resume` | 重新尝试本次输入，保留检查点中其他论文的记录。 |
| `--local-pdf DOI=PATH` | 导入已有 PDF，并重新执行完整验证。可重复传入。 |
| `--manual-ieee-fallback` | 交互式终端中 IEEE 自动获取失败时，才提示输入用户自行保存的本地 PDF 路径。 |
| `--keep-unverified` | 保留未通过正文身份验证的 PDF，便于诊断。 |
| `--fail-on-unverified` | 任意输入条目未 `VERIFIED` 时以非零状态退出，包括无 DOI 和无效输入。 |
| `--unpaywall-email EMAIL` | 为适用的开放获取发现服务提供联系邮箱。 |
| `--cnki` / `--no-cnki` | 启用或关闭 CNKI 浏览器 Provider；默认启用。 |
| `--cnki-all-titles` | 对所有未获取文献尝试 CNKI，包括登记元数据仅有英文标题的论文。 |
| `--cnki-max-results N` | CNKI 标题/作者匹配时检查的最大结果数；默认 20。 |
| `--no-cnki-refresh-retry` | 关闭 CNKI 默认的一次恢复性刷新；其他来源不增加自动刷新。活动下载、权限不足、身份冲突及人工认证不盲目重试。 |
| `--browser-launch-mode auto/normal/managed` | 默认 `auto`：可见浏览器普通启动，headless 仍托管；`normal` 明确选择普通启动。 |
| `--source auto/cnki/exclude_cnki` | 自动分流、CNKI-only 或排除 CNKI Provider；默认 auto。 |

续传同时核对 PDF 和获取 sidecar 的哈希。旧检查点若没有 sidecar 哈希会重新获取，不冒充已验证完成；重复获得相同且已验证的 PDF 时保留首次获取记录，避免破坏既有解析证据。记录损坏或身份冲突时不会悄悄覆盖。

所有参数可运行 `aletheia-nexus acquire --help` 查看；旧 `benchmarks/batch_v06_download.py` 保留兼容入口。遇到慢站点可以适度增大 `--base-timeout`、`--request-timeout`、`--max-source-routes` 和 `--max-pdf-candidates`；预算增加会延长批次运行时间，不能创造未获得的订阅权限。

## 4. 登录与机构选择

1. AN 打开论文或 PDF 的可见浏览器页面。
2. 若出现机构选择、登录、MFA 或验证码，用户在该浏览器内完成。
3. AN 只观察页面，不在等待循环中主动刷新。验证提示消失后须连续数次保持可用状态；AN 优先读取浏览器已收到的 PDF/下载，必要时才对同一目标作一次受限重试，然后继续后续论文。

Elsevier 等站点可能按网络 IP 自动推荐机构。即使 AN 复用同一浏览器配置，出版社仍可能重新选择机构。若自动选中的机构没有该期刊权限，请在网站提供的入口切换至有权限的机构；AN 不修改系统代理或伪造机构身份。切换成功后的 cookie 可能被复用，但不保证永久有效。

若没有订阅，可关闭当前验证页，或在启动时设置 `--interaction-timeout N`。当前条目可能保留 `INTERACTION_REQUIRED`，默认继续后续条目。尚未完成登录时，不能仅据此认定 `ENTITLEMENT_REQUIRED`。

`Ctrl+C` 会中断整个命令。批量获取会逐篇更新 `batch-report.json`。中断后请先核对报告中已记录的条目，再用原输出目录与检查点续跑。当前正在处理的条目可能还没有写入。

IEEE DOI 也进入同一浏览器流程。出现已记住的 “Access Through …” 机构按钮时，AN 会尝试点击、等待约 5 秒并重试 PDF；账号密码、MFA 和其他人工验证仍由用户完成。所有文件都受同样的正文验证规则约束。

### CNKI（中国知网）

公开来源和适用的官方接口失败后，浏览器 Provider 会对元数据标题含中文的论文尝试 CNKI。它先复用 Crossref/DataCite 已解析的标题与作者，按标题检索并用作者辅助排序，打开详情页时捕获新标签，只选择明确的 PDF 下载控件；CAJ 链接不会作为 PDF 保存。下载结果仍须通过统一的 PDF 结构和 DOI/标题身份校验，成功文件的 sidecar 会记录 `cnki_authenticated_browser`、来源页和 SHA-256，但不记录 cookie 或凭据。

默认配置不会让每篇外文文献都访问 CNKI。需要显式扩大范围或完全关闭时，可在 Python API 中设置：

```python
BrowserAccessConfig(
    cnki_enabled=True,
    cnki_search_all_titles=True,  # 默认 False，仅自动处理中文标题
    cnki_max_results=5,
)
```

若出现知网滑块或验证码，AN 不代答、不模拟拖动；可见浏览器会等待用户操作，并通过 `interaction_callback` 报告 `CAPTCHA`。超时或禁用交互时结果为 `INTERACTION_REQUIRED`。是否能够下载 PDF 仍取决于当前校园网、机构 VPN、登录会话与订阅范围；只有 CAJ 或无 PDF 权限时不会伪装成成功。

也可通过 `python benchmarks/download_cnki.py --doi "10.16560/j.cnki.gzhx.20230412"` 直接运行 CNKI，或用 `--title "论文标题" --author "作者"` 按标题获取。标题模式会从详情页或 PDF 首页解析真实 DOI；缺少唯一 DOI 时不生成假标识符。默认在可见浏览器中等待人工认证完成，再自动继续。API、批量参数、错误状态和离线验证说明见 [CNKI 自动化获取](CNKI_AUTOMATION.md)。

CNKI 默认在修复版浏览器中原生点击真实 PDF 控件，捕获附件或 PDF 响应，保留页面脚本、网络栈与机构状态。`--cnki-context-request` 可显式选择同 Cookie 的 HTTP 请求；它不等同于浏览器原生网络栈，也不用于绕过认证。机构 IP 自动登录过渡页不会仅因标题而要求个人登录。直接 CNKI CLI 可重复 `--doi` 批量获取，共用一个会话；整批结果返回后交互模式默认保持窗口，关闭窗口或 Ctrl+C 后退出，其间不会重新下载。`--no-keep-browser-open` 恢复自动清理。非交互模式和临时 Python API 正常清理自己持有的资源。

知网文献默认间隔 **5 秒**：同一浏览器会话中，从上一篇知网获取结束计时，下一篇只补足剩余等待时间；首篇、本地 PDF 导入和断点复用不额外等待，其他来源不受此设置影响。统一 CLI 和知网专用脚本均可用 `--cnki-paper-interval 10` 调为 10 秒，`0` 关闭文献间隔；Python API 对应 `BrowserAccessConfig(cnki_paper_interval=10)`，批次需复用 `BrowserSession`。参数必须是有限非负数。

失败的获取同样计入间隔；尚未触发下载时的浏览器上下文重连也须等待。已触发下载的事务不会靠重连或批次重试重复执行。

若检测到知网页面的明确“操作过于频繁”提示，或下载 HTTP 请求返回 429，本会话停止后续知网专用获取并记录 `CNKI_RATE_LIMITED`，不会按文献间隔自动重试；待限制解除后另行启动新的运行。5 秒是 AN 的默认节奏设置，不是知网公布的通用下载限额。

## 5. 断点续跑与文件核验

每次批次会在输出目录写入：

```text
downloads/my-batch/
  <年份-期刊-标题>--<身份短码>-<文件哈希短码>.pdf
  json/
    batch-checkpoint.json
    batch-report.json
    <年份-期刊-标题>--<身份短码>-<文件哈希短码>.acquisition.json
```

文件名中的缺失书目字段会省略；缺题名时回退到标识符。指定 `folder` 时，PDF 保存在该分类目录，获取记录和独立标签 JSON 保存在分类目录的 `json/` 中；批次报告和检查点默认保存在输出根目录的 `json/` 中。显式指定 `--report` 或 `--checkpoint` 时仍使用指定路径。旧文件不会批量搬移或改名：解析、文献库和续跑兼容旧位置，已有旧检查点继续原地使用。

再次执行相同命令时，AN 只直接复用 PDF 与来源记录均存在、且各自 SHA-256 与检查点一致的 `VERIFIED` 文件。旧检查点若缺来源哈希会重新获取，其他未成功状态也会重新尝试。不要手工把未核验 PDF 改名冒充成功文件；检查点不会因此信任它。成功 PDF 的 `.acquisition.json` 保存来源、PDF 结构、DOI/标题匹配与正文/附件判断，但会对短期签名 URL 脱敏。检查点不保存 cookie、token、URL 或异常消息。

`batch-report.json` 的 `items` 给出每篇 `status`、`verified_path`、是否 `resumed` 和安全诊断；`status_counts` 是当前这一次运行的统计。若要把多个独立复测合并成一个语料结果，应按 DOI 去重并保留每次运行的报告，不要将单篇复测冒充为一次完整批次。

默认退出码 `0` 只表示批次正常处理结束，**不表示全部论文都已 `VERIFIED`**。退出码 `2` 表示至少一篇出现 `RUNNER_ERROR`，`3` 表示配置为遇到交互就暂停而批次已暂停，`4` 表示使用了 `--fail-on-unverified` 且有任意输入条目未达到 `VERIFIED`，包括无效 DOI；`RUNNER_ERROR` 和暂停状态仍分别优先返回 `2`、`3`。应逐项查看报告，不能仅凭进程退出码或文件名判断文献已核验，更不能据此认定科学内容正确。

### 如何理解状态

| 状态 | 含义与下一步 |
| --- | --- |
| `VERIFIED` | 有可解析 PDF，目标论文身份及正文角色通过验证。 |
| `INTERACTION_REQUIRED` / `AUTH_REQUIRED` | 需要或未完成用户登录、机构认证、MFA、验证码等；完成后续跑。 |
| `ENTITLEMENT_REQUIRED` | 出版社明确显示当前会话缺少正文授权；换有权限的合法账号后再试。 |
| `ACCESS_DENIED` | 站点拒绝访问或明确封锁请求；检查网站状态与正常访问条件。 |
| `EXHAUSTED` | 已尝试路径但没有验证成功，不等同于无权限；查看 `diagnostics`。 |
| `BROWSER_UNAVAILABLE` | 浏览器未启动、无法连接或调试连接超时。 |
| `UNSAFE_URL` / `INVALID_DOI` | URL 不符合安全约束，或 DOI 输入无效。 |
| `RUNNER_ERROR` / `ERROR` | 程序或单篇流程异常；保留报告并复现。 |
| `DEFERRED` | 按配置在交互节点停止后尚未处理的后续 DOI。 |

`RETRIEVED_UNVERIFIED`、`SUPPLEMENT`、`INVALID_PDF` 等可能出现在逐篇诊断中；它们不是成功文件。尤其是同一 DOI 的免费补充材料不能替代正文。AN 的首页标题规则允许处理 PDF 提取器连写标题的情况；若只在后续页面找到目标 DOI，且首页没有匹配标题，也不会标记 `VERIFIED`。

## 6. 已有 PDF 与官方 API

合法取得 PDF 后，可以用 `--local-pdf "DOI=C:\path\paper.pdf"` 导入。AN 复制原件，重新核验，不修改来源文件。若 PDF 不印 DOI，建议在 JSON/CSV 输入中同时提供准确 `title`；否则身份信息不足可能返回未验证状态。

Elsevier 官方 Article Retrieval API 是可选路径。凭据只通过环境变量提供，不写入命令行、仓库或报告：

```text
ELSEVIER_API_KEY
ELSEVIER_INST_TOKEN      # 可选
ELSEVIER_BEARER_TOKEN    # 可选
```

没有密钥时仍可运行公开路径与已授权的浏览器路径。`--no-elsevier-api` 可关闭 API 自动发现。AN 不尝试绕过订阅、CAPTCHA 或访问控制。

## 7. v0.7 带来源内容解析

解析器接受已有 `.acquisition.json` 的 `VERIFIED` 正文，或通过 `import` 明确登记的本地 PDF。无 DOI 使用记录中的题名和本地身份；SI 必须关联独立的正文。运行前重新检查记录、角色、PDF SHA-256、可读性和页数。`--doi` 仅作可选的一致性检查，不虚构 DOI：

```powershell
aletheia-nexus parse downloads\paper.pdf --doi 10.1234/example
```

默认输出与 PDF 同目录、同文件名的 `.parsed.json`，原 PDF 与 `.acquisition.json` 保持不变。需要显式路径时使用 `--sidecar` 和 `--output`。已有输出默认视为冲突，不会静默覆盖；只有明确使用 `--overwrite` 才会替换。批处理或 CI 若不允许降级结果，可加 `--fail-on-partial`；输入门失败退出码为 `5`，`PARTIAL`/`FAILED` 在该选项下退出码为 `6`。

新输出 schema 为 `aletheia-nexus/parsed-document/v3`，旧 v2 继续可读；v3 增加可空 DOI、题名、身份依据、文档角色和 SI 父文档。未发布的 v1 草案不作为兼容承诺。规范工件包含路径无关的 source/parsed `artifact_id`、来源 DOI 与哈希、流水线/后端版本、配置与执行指纹、页面 MediaBox/CropBox/旋转、质量覆盖率、章节、合并段落、结构化引用、图表证据及表格单元。每个文本块使用统一的 `pdf-cropbox-display-bottom-left-normalized/v1` 页码/bbox 和文本 span；本机绝对路径不进入工件，安全的相对 locator 只用于重新核验且不参与身份计算。默认后端按 PDF 字形实际位置组织行，合并后的块框仍保守标为 `bbox_precision: estimated`。状态始终显式为 `PARSED`、`PARTIAL` 或 `FAILED`。

默认后端读取 PDF 原生文本与页面图像资源，不做隐式 OCR；扫描页或文本极少页面会明确输出 `PARTIAL` 与 `PAGE_WITHOUT_TEXT`/`SPARSE_TEXT`，不会伪造坐标。需要扫描页支持时安装 `aletheia-nexus[ocr]`、安装 Poppler/Tesseract，并使用 `--ocr`。可用 `--ocr-languages` 和 `--ocr-max-raster-pixels` 控制语言与单页内存预算；预算会在渲染前考虑 PDF `/UserUnit`，并在渲染后按实际像素再次检查。OCR 只在原生字符过少、乱码、图像主导或图像区域缺少文本锚点时触发；重叠读法一致时记录印证；符号、数字或乱码读法不一致时保留原生文本及独立的 `ocr-alternative`，两者均标为不确定，不把高文本相似度当成数字一致。引擎置信度和多引擎一致性分开记录；失败、超时或无资源会保留 native evidence，并给出稳定的机器可读降级原因。完整配置见[v0.7 OCR](archive/V07_OCR.md)。

解析流水线会合并同栏连续文本行、恢复章节语义与显式未解析引用；图表字段只陈述 `caption-observed`、`caption-and-region-observed` 或 `caption-and-cell-evidence-observed`，并始终写明 `interpretation_status: not-interpreted`。通用 OCR 不等于表格、公式或图表理解，专用解析器须通过区域接口接入。解析成功也不等于论文结论为真。

可用 `--max-pages`、`--max-blocks`、`--max-text-characters` 控制资源上限，或用 `--no-merge-paragraph-lines` 保留逐行块。达到上限时输出 `PARTIAL`，不会静默截断。解析结果可直接做带来源检索：

```powershell
aletheia-nexus search downloads\paper.parsed.json "experimental condition" `
  --section-type methods --verify-sources
```

每个命中包含章节、PDF 页、归一化 bbox 和原文；`--verify-sources` 会重新核对 PDF 与 acquisition sidecar 的 SHA-256。Python 调用方可使用 `ParsedArtifact.search()`、`section_text()`、`locate()` 和 `verify_local_sources()`。模块边界与自定义后端约束见[v0.7 架构](archive/V07_ARCHITECTURE.md)。

下游不需要重新解析 PDF。可从规范工件导出三种确定性派生视图：

```powershell
aletheia-nexus export downloads\paper.parsed.json --format markdown `
  --output downloads\paper.ai.md
aletheia-nexus export downloads\paper.parsed.json --format jsonl `
  --output downloads\paper.ai.jsonl
aletheia-nexus export downloads\paper.parsed.json --format chunks `
  --output downloads\paper.chunks.json --max-chars 6000
```

每个 chunk 都可独立追溯，显式带 source/parsed artifact ID、block/anchor/page 标识及 `block → anchor → page/bbox` 证据链。分块优先保留 section 与 table object 边界，并隔离 heading、caption、equation 和 reference。导出文件默认拒绝覆盖；即使显式使用 `--overwrite`，也只能替换已有派生输出，不能覆盖 canonical parsed artifact、原 PDF 或 acquisition sidecar。

公开回归使用 `benchmarks/v07_fixtures/` 中项目自编、Apache-2.0 可再分发的小型 PDF；运行 `python benchmarks/evaluate_v07_parser.py` 可复核输入门、逐页 gold 文本、锚点、章节、双栏顺序和图表证据。`benchmarks/v07_public_oa/` 另定义三篇按哈希冻结、按需下载的 OA 资格集。二者都不代表对所有出版社版式或科学语义的泛化质量。

## 8. 故障排查

- **浏览器连接超时**。普通启动请先在“设置 → 默认参数与环境诊断”检查浏览器，或运行 `aletheia-nexus doctor`。仅在显式指定 `--cdp-endpoint` 时检查所配置的本地调试端点。例如，使用端口 9222 时可查看 `http://127.0.0.1:9222/json/version`。
- **`TargetClosedError` 或配置目录被占用**。请先确认其他任务是否仍在使用同一专用窗口。任务结束后只关闭溯光专用窗口再试，或为新任务指定不同的 `--profile`。保留日常浏览器和原有配置目录。
- **Linux 普通启动未能建立连接：** 除配置占用外，还需检查是否有图形会话、浏览器依赖以及系统沙箱支持。Ubuntu 的 AppArmor 策略可能限制单独下载的浏览器；优先选择系统安装且版本受支持的 Chrome（`--channel chrome`），或由管理员按 [Chromium 官方说明](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md) 配置沙箱支持。不要用关闭沙箱的方式访问出版社或机构账户。
- **登录完成却未继续：** 确认返回到同一 AN 浏览器会话；若站点在新标签完成认证，AN 会检查新旧出版社标签和仍留空白的身份验证标签。若仍卡住，可安全中断并从检查点重跑，保留现场与报告用于复现。
- **ScienceDirect / RSC 验证页反复出现：** 等待期间 AN 不主动刷新网页；站点自身可能重定向或重建验证组件。检查页面是否仍显示验证码、是否已返回目标论文，以及当前机构是否有授权。AN 不会把短暂空白当作验证成功；重复验证或超时应记为需人工处理，避免连续对同一 PDF 地址发请求。不要通过增大重试次数来应对站点风控。
- **普通 Edge 能打开、AN Edge 却循环验证：** 核对两者的代理模式和网络出口。AN 默认跟随系统，检查是否显式选择了 `--direct-connection`，或仍附加在升级前的直连窗口上。模式不一致时先关闭该 AN 专用窗口再重新启动；不要在同一任务内来回切换代理。系统 VPN/TUN 路由与浏览器代理是不同层次，AN 不修改系统网络设置。
- **打开了 PDF 却显示 `SUPPLEMENT`：** 查看报告中的 `identity.evidence`、实际 PDF 首页及来源 URL。ACS 正文首页可能含“Supporting Information”导航文字，不能单凭该词判断为附件；当前规则结合首页标题与 Abstract 识别正文。
- **`EXHAUSTED`：** 先分清 403/挑战、没有 PDF 候选、标题不匹配和实际购买页。单纯增大重试次数通常不能解决订阅缺失。
- **机构自动选错：** 在出版社提供的机构选择界面切换；AN 不强制改写机构 cookie，也不保证按 IP 跳转的网站永久记住选择。

## 9. 开发验证与项目边界

```powershell
python -m pip install -e ".[dev,browser,ocr]"
python -m pip check
python -m ruff format --check src tests benchmarks
python -m ruff check src tests benchmarks
python -m compileall -q src benchmarks
python benchmarks/verify_frozen_benchmark.py
python benchmarks/evaluate_v07_parser.py
python -m pytest -q
python benchmarks/verify_v07_rc.py --browser-smoke --visible-browser-smoke --ocr-smoke --public-oa `
  --report qualification-report.json
```

这些脚本与单元测试不替代实际机构环境中的授权验证，也不证明解析器适配所有真实论文版式。AN 0.7 将获取与核验衔接到带来源锚点的原生文本优先解析，并提供可选选择性 OCR。v0.8 在其基础上提供 AI 辅助科研整理；模型输出、实验条件关联和科学主张仍须按来源核对，不能用工程验证代替科学验收。

v0.7 检查脚本会优先导入当前仓库的 `src`，避免复用环境时测到其他 checkout。`--browser-smoke` 需要 browser extra 和 Chromium；`--ocr-smoke` 需要 ocr extra、Poppler 与 Tesseract。缺少组件时应补齐环境后重跑，不能把跳过或 `PARTIAL` 写成通过。私有语料资格脚本要求非空输入且每篇都完成 `PARSED`；缺文件、哈希改变或部分解析会使检查失败。

当前工作区的 CNKI 书目核验采用 `cnki_bibliographic/v5`。完整的 PDF 题名、作者和出版信息匹配即可通过，输入带 DOI 时也不额外要求确认 DOI；明确的 DOI 或书目冲突仍拒绝。支持刊名结构匹配、前 3 页页边出版信息，以及受约束知网记录与 PDF 的 DOI/文章编号/连续页码交叉核验；不使用论文或刊名白名单。详见 [通用核验规则](CNKI_AUTOMATION.md#通用书目核验规则v5)。原有接入设计与历史结果见 [CNKI 接入设计](archive/CNKI_INTEGRATION_DESIGN.md) 和 [v3 验收报告](archive/CNKI_V3_INTEGRATION_REPORT.md)。原 DOI 路径兼容；无 DOI 使用 CNKI ID/书目身份，候选歧义不自动选第一条。未验证 PDF 默认隔离保存，不计为成功；后续搜索超时不会抹去已取得文件的事实。可通过 `--no-cnki-keep-unverified` 关闭保留。

## 10. 历史：v0.7.3 合并 main 前的发布检查

本节保留 v0.7.3 的原始检查要求和历史数字。v0.8 的结果见[整合发布检查](archive/V08_RELEASE_ACCEPTANCE.md)。
核对 v0.9.0 时，请分别查看 [GitHub Releases](https://github.com/shenxuekairui/aletheia-nexus/releases) 的发布文件和 [PyPI](https://pypi.org/project/aletheia-nexus/) 的包版本。准备记录、正式发布和公开安装验证应分别记录。

v0.7.3 的最终 PR 必须直接面向 `main`；不要把功能分支直接推送到
`main`，也不要把受版权保护的真实论文、机构配置、Cookie、令牌或带
签名参数的报告加入提交。维护者应留存最终提交 SHA、测试输出和私有
报告路径；代码门槛失败或缺证时不合并、不打稳定标签。

1. 在最终代码上运行第 9 节的 Ruff、编译、冻结基准、解析评测和完整
   测试。Python 3.11–3.14 都须通过；专用 job 还须运行真实 Chromium、
   Poppler + Tesseract 和 clean-wheel 安装验证。
2. 按已冻结的 [v0.7.3 科研门槛](archive/V073_FINAL_PLAN.md)完成原 75 项当前评分、
   原 52 项及 H/I/J/K 和最新 16 项保留、任务复核量、固定检索、证据导出
   和新封存集配对评测，逐项结论写入 [验收记录](archive/V073_ACCEPTANCE.md)。
   v0.7.2 的 24 篇回归、14 篇获取验证及首次成绩保留为历史证据，不能
   替代本版验收。输入哈希、逐篇状态和来源关系仍须核对；CropBox 外隐藏
   文本等变化须结合可见页解释。私有 PDF 与输出留在 Git 忽略目录；解析
   完成、锚点齐全或回归一致均不得写成“视觉内容或语义 100% 正确”。
3. 对 PMC 云路径至少完成一个公开 DOI 烟测，确认候选来自官方桶、元数据
   DOI 一致、最终 PDF 为 `VERIFIED` 正文且 sidecar 哈希匹配。外部服务烟测
   不能替代确定性测试，也不能解释为通用获取成功率。
4. 确认 `pyproject.toml` 版本为 `0.7.3`，更新发布说明和历史；从干净
   提交构建 sdist/wheel，执行依赖检查，并从 wheel 的全新临时环境验证
   `aletheia-nexus --version`、`doctor` 和核心导入。GitHub Release 本身不
   证明 PyPI 已上传，仍须检查项目页和全新安装。
5. 推送功能分支并更新现有 PR。在**最终提交**上等待 Python 3.11–3.14、
   Linux/Windows Chromium、OCR 和 package jobs 均为实际 `success`；
   `skipped`、取消或旧提交的绿色结果均不能替代。通过评审后由维护者合并
   PR，再对合并后的 `main` 提交打新的、不可变的 `v0.7.3` 标签并发布。
   不移动旧版本标签，不重复上传旧版本包；发布成功后再更新文档中的准备状态。

只有科研验收、实际使用链路和发布检查均通过，才宣布本版完成并结束
0.7 系列。非阻塞限制如实归档，不安排常规 0.7.4 功能版本。

旧版本的机构授权与发布证据继续按[版本与验收记录](RELEASE_HISTORY.md)
和[v0.7 前准备记录](archive/PRE_V07_READINESS.md)解释；不能把历史累计单篇复测、
单机构结果或本轮公开 PMC 烟测倒填成跨机构资格证明。
