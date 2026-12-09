# 前端重写分支合并：2026-12-03

[English](FRONTEND_MERGE_20261203.en.md)

按用户要求，将 `feat/v0.8-frontend-rewrite` 的完整提交历史合入 `feat/si-independent-acquisition`，前端采用前者的完整实现。工作目录仍为 `F:/AI4S/worktrees/an-v082-storage`。

- 前端分支提交：`996dce175035e62c4dbf1a74a2e09fd485f25e9f`。
- 合并前的 SI 修复、测试、清单及证据文档先保存为本地提交 `c1777db479bd2858f1d5e88394720e0464a80ed8`；原 96 份未提交文件另有逐文件 SHA 与 ZIP 备份。
- 前端分支的全部新增、修改、删除和改名均已纳入，共核对 171 条路径（改名的两端分别计数）。57 个新前端/启动入口文件与源分支的 Git 内容完全一致，旧界面按源分支移除，214 个后端模块与 SI 检查点一致。共享消息表保留双方的新增解释。
- 版本采用前端分支的 `0.8.3.dev0`，保留 CSS 资源打包声明。新前端路由测试使用 NiceGUI 3.19 的 `builder_annotations`，因此将 UI 依赖下限从 3.18 对齐至 3.19。未改新前端源码或样式。
- 为保持已冻结清单的字节哈希，补充 `.gitattributes` 的新 SI 数据集规则，20 个 JSON/CSV 与合并前备份的原始字节一致。前端行为清单中有意使用的 Markdown 硬换行保留。

合并后回归使用前端工作树现有 NiceGUI 3.19 环境，并通过 `PYTHONPATH` 明确导入本工作树的合并代码：`4249 passed / 154 skipped，285.54 秒`。命令为 `python -m pytest -q --ignore=tests/workbench/web/smoke`；原浏览器冒烟断言另在固定 AN Edge 中执行，避免测试默认启动额外浏览器。

真实界面冒烟覆盖首页及八个导航页面、SPA 不整页重载、选材篮和模拟任务交互控制台，通过且浏览器错误断言为空。仅创建一个自有后台标签，结束后关闭该标签，保留原 AN 会话。它验证界面集成，不代表真实出版社下载或科学内容验收；本轮未重新运行出版社基准。

首次使用旧 NiceGUI 3.18 环境时收集测试失败、首次直接 CDP 连接超时均保留记录。后续使用 3.19 和已有 AN 有界 CDP relay 后通过。`ruff check src tests`、合并空白检查、前端一致性和后端保留审计均通过。

[机器记录](validation/frontend-merge-20261203.json) · [外部备份、回归日志与界面冒烟证据](F:/AI4S/outputs/AN_FRONTEND_MERGE_20261203)

本次为本地合并，不含远端推送或发布。运行整合界面需使用符合新依赖声明的环境（NiceGUI ≥3.19）。历史 SI 验收结果仍按原源码、清单和实测范围解释。
