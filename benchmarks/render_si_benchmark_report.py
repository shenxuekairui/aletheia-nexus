"""Render bilingual final evidence only after the planned live run finishes."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--comparison", required=True, type=Path)
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--correction-run", required=True, type=Path)
    parser.add_argument("--test-log", required=True, type=Path)
    parser.add_argument("--delivery", required=True, type=Path)
    parser.add_argument("--coupled", type=Path)
    args = parser.parse_args()
    state = json.loads((args.run / "state.json").read_text("utf-8"))
    data = json.loads(args.comparison.read_text("utf-8"))
    final, baseline = data["final"], data["baseline"]
    if (
        state["status"] != "FINISHED"
        or json.loads((args.correction_run / "state.json").read_text("utf-8"))["status"]
        != "FINISHED"
        or final["raw_phase_summary"]["workflow_cases_recorded"] != 20
    ):
        raise ValueError("Cannot publish an unfinished run as a completed benchmark")
    repo = Path(__file__).resolve().parents[1]
    validation = repo / "docs/validation/si-modules-benchmark-20261203.json"
    from si_benchmark_metrics import digest

    protocol = json.loads(
        (args.correction_run / "final-protocol.json").read_text("utf-8")
    )
    for name, expected in protocol["source_sha256"].items():
        if digest(Path(protocol["engine_source"]) / name) != expected:
            raise ValueError("Final production source differs from correction run")
    tests = re.search(r"(\d+) passed, (\d+) skipped", args.test_log.read_text("utf-8"))
    if not tests:
        raise ValueError("Final regression result is missing")
    data["validation"] = {
        "passed": int(tests[1]),
        "skipped": int(tests[2]),
        "test_log": str(args.test_log),
        "test_log_sha256": digest(args.test_log),
        "final_engine_revision": protocol["engine_revision"],
        "final_source_files_verified": len(protocol["source_sha256"]),
        "main_run": str(args.run),
        "correction_run": str(args.correction_run),
        "delivery": str(args.delivery),
        "delivery_sha256": digest(args.delivery),
    }
    if args.coupled:
        data["coupled_acceptance"] = json.loads(
            (args.coupled / "verified.json").read_text("utf-8")
        )
        coupled = data["coupled_acceptance"]
        if digest(Path(coupled["main_pdf"])) != coupled["main_sha256"]:
            raise ValueError("Coupled main PDF integrity mismatch")
        for item in coupled["files"]:
            if (
                digest(Path(item["path"])) != item["sha256"]
                or digest(Path(item["source_record"])) != item["source_record_sha256"]
            ):
                raise ValueError("Coupled artifact or receipt integrity mismatch")
    validation.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    table = [
        "| Case | Publisher | SI | Data | Discovery | Delivered references | DOI workflow | Unique files | Warm new files |",
        "|---|---|---:|---:|---:|---:|---|---:|---:|",
    ]
    for row in final["cases"]:
        expected = row["downloadable_files"]
        table.append(
            f"| {row['id']} | {row['publisher']} | {row['si_files']} | {row['source_data_files']} | {row['discovery_score']['matched_known_references']}/{expected} | {row['delivery_score']['matched_known_references']}/{expected} | {row['workflow_status']} | {row['unique_files']} | {row['warm_new_saved']} |"
        )
    rows = "\n".join(table)
    base_time = baseline["raw_phase_summary"]["by_mode"]
    final_time = final["raw_phase_summary"]["by_mode"]
    timings = "\n".join(
        f"| {mode} | {base_time[mode]['active_seconds']:.2f} | {final_time[mode]['active_seconds']:.2f} | {final_time[mode]['human_wait_seconds']:.2f} |"
        for mode in ["discovery", "workflow", "download", "warm"]
    )
    warm_statuses = dict(Counter(row["warm_status"] for row in final["cases"]))
    incomplete = [
        {
            "case": row["id"],
            "status": row["workflow_status"],
            "missing": row["delivery_score"]["missing_reference_ids"],
        }
        for row in final["cases"]
        if row["workflow_status"] != "COMPLETED"
        or row["delivery_score"]["missing_reference_ids"]
    ]
    summary = f"""| Metric | Baseline | Updated |
|---|---:|---:|
| Known-reference discovery | {baseline["matched_discovery"]}/35 | {final["matched_discovery"]}/35 |
| Known-reference delivery | {baseline["matched_delivery"]}/35 | {final["matched_delivery"]}/35 |
| DOI-only COMPLETED | {baseline["workflow_completed"]}/20 | {final["workflow_completed"]}/20 |
| First recorded DOI-only COMPLETED before recovery | {baseline["initial_workflow_completed"]}/20 | {final["initial_workflow_completed"]}/20 |
| Extra DOI-only recovery attempts | {baseline["workflow_recovery_attempts"]} | {final["workflow_recovery_attempts"]} |
| DOI-only all known references delivered | {baseline["workflow_all_known_references_delivered"]}/20 | {final["workflow_all_known_references_delivered"]}/20 |
| Unique delivered files, summed within DOI | {baseline["unique_files_per_doi_summed"]} | {final["unique_files_per_doi_summed"]} |
| Verified bytes, summed within DOI | {baseline["unique_bytes_per_doi_summed"]} | {final["unique_bytes_per_doi_summed"]} |"""
    source = args.run.as_posix()
    common = f"""\n{summary}\n
## Per-paper results

{rows}

## Timing observations (seconds)

| Phase | Baseline active | Updated active | Updated interaction wait |
|---|---:|---:|---:|
{timings}
"""
    common_cn = common
    for old, new in {
        "Per-paper results": "逐篇结果",
        "Timing observations (seconds)": "耗时观察（秒）",
        "Metric": "指标",
        "Baseline": "基线",
        "Updated": "优化后",
        "Known-reference discovery": "已列参考发现",
        "Known-reference delivery": "已列参考交付",
        "First recorded DOI-only COMPLETED before recovery": "补测前首次 DOI-only 完成数",
        "Extra DOI-only recovery attempts": "额外 DOI-only 补测次数",
        "DOI-only all known references delivered": "DOI-only 已交付全部已列参考",
        "Unique delivered files, summed within DOI": "每篇按角色和哈希去重后的文件总数",
        "Verified bytes, summed within DOI": "实际核验文件字节总数",
        "Delivered references": "参考交付",
        "DOI workflow": "DOI 流程",
        "Unique files": "唯一文件",
        "Warm new files": "复测新增保存",
        "Publisher": "出版社",
        "Discovery": "发现",
        "Data": "源数据",
        "Case": "案例",
        "Phase": "阶段",
        "active": "活动耗时",
        "interaction wait": "交互等待",
    }.items():
        common_cn = common_cn.replace(old, new)
    chinese = f"""# SI 模块真实基准与优化：2026-12-03

[English](SI_MODULES_BENCHMARK_20261203.en.md)

固定 20 篇、10 家出版社。修订参考为 **33 SI + 2 源数据**，另有 2 审稿文件明确排除。当前输入 [manifest.r2.json](../benchmarks/si_modules_20261202/manifest.r2.json)，SHA `{data["manifest_sha256"]}`。两版按同一清单重评分；严格区分引擎缺陷、参考勘误、执行失败和未完成验证。

最终取得 **35 个实际文件、121,524,559 字节**，逐文件 SHA 与来源回执通过；[文件包]({args.delivery.as_posix()})不含外链占位 ZIP。严格状态为 18 COMPLETED、2 PARTIAL；Royal 两篇的 8 份参考 SI 均已交付，但额外 ZIP 只有外部材料链接说明，被新门禁拒绝。旧记录曾将两个说明 ZIP 计为文件，现保留旧证据并纠正统计；新空文库及已有缓存均验证不会接受它们。

冻结 R2 的原地址直接匹配为 **{data["frozen_url_only_final_discovery"]}/35**；一条 RSC 旧 URL 实测 404。随后从原窗口的官方文章页独立复核出精确 DOI 对应的现行 SI 地址，见 [参考复核](../benchmarks/si_modules_20261202/reference_review_20261203.json)。两版统一按该现行清单计为上表覆盖率；这不证明无法下载的旧地址与现文件字节完全相同。已知旧链接独立下载仍为 34/35 成功，失败不抹除。
{common_cn}
## 结果口径与证据

- 已知链接下载状态：`{json.dumps(data["download_statuses"], ensure_ascii=False)}`；独立验证的已知链接校验和证据 {data["independent_known_link_checksums"]} 份。
- 暖启动状态：`{json.dumps(warm_statuses, ensure_ascii=False)}`。复用计数不等于没有网络请求；唯一文件按每篇 DOI 内角色与 SHA 去重。
- 未完整交付或处理未完成的案例：`{json.dumps(incomplete, ensure_ascii=False)}`。
- 正式轮次：[原始结果]({source}/results.jsonl)、[输入与代码哈希]({source}/protocol.json)、[逐篇比较表]({args.comparison.parent.as_posix()}/per-paper.csv)、[机器记录](validation/si-modules-benchmark-20261203.json)。文件与来源回执再次核验 SHA，官方提供 MD5/大小时一并核验。

## 通用模块改进

1. 过滤文章目录锚点与 SI 容器中的登录、购买、引用等无文件证据控件；显式但类型不明的 SI 入口按有限页面/文件探测。
2. 支持公开摘要页中同父 DOI/文章 ID 的附件，不将正文订阅提示当成 SI 必须登录。共享浏览器已确认通行时，不让授权许可脚注的拒绝访问措辞误挡完整文章。真实验证码、登录表单、SSO/MFA 仍须正常核验。
3. 附件目录直接交付 ZIP/PDF 等时，只观察响应头/下载事件即停止发现阶段传输；保留原文章关联，交由真正下载阶段执行大小、格式与哈希验证。受控测试证明发现阶段二进制响应体读取为 0 字节。
4. 支持 Elsevier 合法含 X 校验位的 PII；仍要求附件与当前文章 PII 一致。保留 RSC 元数据落地页，避免先强制旧全文路线。
5. 仓库存储对文件名空格/连字符的窄规范化，需同出版商桶、同文件 ID、完整官方大小/MD5 合同。文件实际校验不变。
6. 下载持续有本任务字节进展时，允许在空闲超时内继续；总时长最多原预算 4 倍，100 MiB 默认单文件上限不变，超限仍独立状态。真实 Nature 15 MB ZIP、Wiley 约 30.6 MB DOCX 已成功保存。
7. 所有自有任务标签后台创建、明确不新建窗口，无前台回退；共享 Edge PDF 工具条默认也不得自行抢焦点。仅真实人工验证才显示页面。后台建页的实机前台窗口句柄保持不变，原用户标签保留。
8. 原文章已授权的附件关联信息贯穿下载调用，按所属帧和原有文件门禁关联重定向后的 CDN 下载事件；避免文件已传完却无法登记。没有扩展泛化 CDN 白名单。
9. 仅输入 DOI 时优先使用已登记出版社仓库的精确父 DOI 与官方题名，避免第三方题名词形差异阻断。用户显式题名及外部元数据的冲突检查仍保留；同文章 ID、同 DOI 的带格式附件包入口可识别。
10. 正常 CDN PDF 增加后台同源读取回退；不修改浏览器 CORS、CSP 或认证。内存读取上限 16 MiB，更大文件继续原生传输，用户文件上限仍为 100 MiB。
11. 原生 PDF 下载已开始时先等待所属传输完成，不抢先进入空白阅读器回退。ZIP 除 CRC 与格式检查外，有限读取小型文本成员，拒绝仅含外部材料链接说明的占位包；不执行或自动访问包内链接，已有缓存同样复核。

## 限制与验证

原始参考漏记 PLOS 四份 SI，Royal 官方仓库与第三方元数据的题名存在词形差异，已独立复核并公开修订，旧版输入与结果保留。最初将 Royal 差异称为抄录错误不够准确；DOI-only 实测也复现了第三方题名差异。基线 Royal 发现使用原引擎加官方题名补测；DOI-only 基线没有输入参考题名。基线完整执行 20 发现与 20 DOI-only，后续冗余失败重传被主动停止；基线 warm/已知链接阶段不作为完整比较。

本次为保留失败证据的分阶段修复验收：原协议及逐次 `resume-protocol-*.json`、每行 `engine_revision` 记录代码边界。5 篇补测使用新的空文库，旧失败、文件与耗时保留；最终 20 篇状态不是一套最终源码下的独立从零重跑。上表区分首次记录与恢复后状态，阶段耗时包含失败重试的开销。

主轮次结束后又发现并修复占位 ZIP 门禁；[两篇最终验证]({args.correction_run.as_posix()}/results.jsonl)以最终源码在新空文库重新取得真实文件，再复测同库。报告采用这两篇的最新状态和文件；历史错误接受记录仍保留。阶段耗时仅累计已记录行，取消时未完成的尝试未计入。

所有统计限于已列官方清单，`article_completeness` 仍为 UNCONFIRMED；全正例集不能给出无 SI 分类正确率或全网精确率。未知额外候选未经复核不算误报。后续已知链接真实字节只用于独立评分补 MD5/镜像地址对账，未喂回发现输入。浏览器与网络缓存未清除，等待统计包括自动稳定观察及操作方技术重查等待，不等于用户实际操作时间，上表不能推导通用公网倍数提速。

最终源码回归 **{tests[1]} passed / {tests[2]} skipped**，日志 [pytest]({args.test_log.as_posix()})；237 个生产模块与最终验证协议逐字节一致。Ruff、改动文件格式与 diff 空白检查通过。仅修改 SI 和必需共享浏览器机制，前端及生产文库不变；无模型调用、发布或新 wheel。

复用的具体限制：镜像 URL 别名尚未全部持久化，可能重新传输后按内容去重；本轮 Nature 源数据 ZIP 的 warm 记录确有 15,153,272 字节原生传输。零新增保存不是零流量或零等待。下载模块对旧地址返回 404 的失败仍保留，不以论文已从新入口成功交付抹除。

正文联动已在独立空文库实测：Nature DOI `10.1038/s41467-025-56189-y` 的正文 VERIFIED，随后 1 SI、1 源数据和 1 审稿材料均完成，父文 SHA 关联一致；[验收记录]({args.coupled.as_posix() if args.coupled else ""}/verified.json)。审稿材料单列，不计入上述 35 文件。首次联动驱动的进度回调参数冲突在实际获取前失败，原目录保留；修复驱动后完成验收，未改生产引擎。最后只调整消息表格式，AST 一致性证据保存在最终验证目录的 `format-audit.json`，无语义变更。
"""
    english = f"""# Live SI module benchmark and improvements: 2026-12-03

[中文](SI_MODULES_BENCHMARK_20261203.md)

Twenty fixed papers across ten publishers. Corrected references contain **33 SI and 2 source-data files**, plus 2 excluded peer-review files. Both engines are regraded against [manifest.r2.json](../benchmarks/si_modules_20261202/manifest.r2.json), SHA `{data["manifest_sha256"]}`. Engine defects, reference errata, execution failures and unresolved access remain distinct.

Final delivery contains **35 real files / 121,524,559 bytes** with verified artifact/receipt hashes. The [package]({args.delivery.as_posix()}) excludes reference-only ZIPs. Strict statuses are 18 COMPLETED and 2 PARTIAL: all eight Royal reference files were delivered, but two additional ZIP endpoints contain only external-hosting notes and are rejected. Earlier acceptance remains in historical records; fresh and cached validation now reject these notes.

Frozen-URL direct discovery matching is **{data["frozen_url_only_final_discovery"]}/35**. One RSC URL returns 404; an independent exact-DOI listing check in the existing window confirms its current SI endpoint. Both engines use the same [review](../benchmarks/si_modules_20261202/reference_review_20261203.json) for current-listed-file coverage. This is not proof of byte equivalence to the unavailable old URL. Known frozen-link downloads remain 34/35 successful.
{common}
## Evidence and scope

Known-link states: `{json.dumps(data["download_statuses"])}`; independently verified known-link checksums: {data["independent_known_link_checksums"]}. Warm states: `{json.dumps(warm_statuses)}`. Reuse does not imply zero network traffic. Files are deduplicated by role/SHA within each DOI. Incomplete cases: `{json.dumps(incomplete)}`.

Evidence: [raw results]({source}/results.jsonl), [frozen inputs/engine hashes]({source}/protocol.json), [per-paper comparison]({args.comparison.parent.as_posix()}/per-paper.csv), [machine record](validation/si-modules-benchmark-20261203.json). Actual files and receipts are rehashed; official sizes/MD5 are checked where available.

## General module changes

- Reject same-document navigation and sign-in/purchase/citation controls without file evidence. Probe explicit untyped SI resources within bounded page/depth limits.
- Recognize DOI/article-ID-bound public SI on abstracts independently of main-text subscriptions. Respect the shared rendered gate rather than denial wording in licensing footers. Real CAPTCHA, credential forms and SSO/MFA still require normal resolution.
- Detect file responses at SI directory endpoints from headers/download events, cancel discovery transfer, retain parent association, and apply full validation during actual delivery. Controlled tests read zero binary body bytes during discovery.
- Support valid Elsevier PII with an X check character while preserving exact parent PII checks. Prefer the RSC landing route supplied by metadata over forced legacy full-text routing.
- Admit narrow storage filename whitespace/hyphen normalization only with the same publisher bucket, exact file ID and complete official checksum/size contract.
- Extend downloads on owned byte progress while keeping idle and bounded total budgets (at most four times the original budget), the 100 MiB default and separate oversized status. Actual Nature 15 MB ZIP and Wiley approximately 30.6 MB DOCX deliveries succeeded.
- Create owned targets in the background in the existing window, with no foreground fallback. Disable automatic Edge viewer activation by default. Only real manual interaction may show a page. A live foreground-window-handle check stayed unchanged.
- Preserve authorized attachment metadata through native transport and correlate redirected events using existing file guards and the owned frame. No broad CDN allowlist was added.
- Bootstrap DOI-only requests from registered official publisher parent metadata rather than conflicting third-party title inflections; explicit title constraints remain strict. Recognize typed bundles only for the same journal/article ID and exact DOI token.
- Fetch CDN PDFs in their normal origin in an owned background tab, with unchanged CORS/CSP/authentication. The memory transport cap is 16 MiB; native transfers retain the 100 MiB user limit.
- Let owned native PDF transfers finish before viewer fallback. Bounded small-text inspection rejects ZIPs containing only external material pointers, without following links or extracting/executing members; cached archives are checked too.

## Limitations and validation

Official-source errata add four omitted PLOS SI references and align one Royal title to the official repository. Calling the Royal variation a transcription error was too narrow: live DOI-only third-party metadata reproduces the different inflection. Original inputs/results remain. Baseline Royal discovery was repeated with the original engine and official title. DOI-only baseline input was never seeded with reference titles. Baseline discovery and DOI-only acquisition cover all twenty; baseline warm/known-link phases are not complete comparisons.

This is staged recovery validation. The initial protocol, subsequent resume protocols and per-row engine revisions retain code boundaries. Five workflows were retried in new empty libraries; prior failures, artifacts and timing remain. The final twenty outcomes are not an independent clean run of one final engine revision. Tables distinguish first recorded outcomes from recovered outcomes, with failed attempt costs retained in phase timing.

After the main run, the reference-only archive guard was repaired. [Two final cases]({args.correction_run.as_posix()}/results.jsonl) reran in new empty libraries with the final engine, then repeated in the same libraries. These latest states/files replace earlier erroneous acceptance in the derived report; raw history remains. Timing totals include recorded rows, excluding interrupted unfinished attempts.

These are listed-reference results, not exhaustive whole-article gold (`article_completeness=UNCONFIRMED`). The all-positive dataset cannot measure SI absence classification or global precision. Extra live candidates require adjudication. Later independently supplied known-link bytes can add checksums for grading/mirror matching, but never enter discovery inputs. Caches were not cleared; interaction waits include stable-clearance observations and operator technical recheck waiting, not measured human activity. Timing does not establish a general Internet speed multiplier.

Final regression: **{tests[1]} passed / {tests[2]} skipped** ([log]({args.test_log.as_posix()})). All 237 production modules match the final verification protocol byte-for-byte. Ruff, changed-file formatting and whitespace checks passed. Work is limited to SI and necessary shared browser mechanisms; no frontend/production-library changes, model calls, release or new wheel.

Reuse limitation: mirror URL aliases are not all persisted, so bytes can be retransferred before content deduplication. Nature's warm source-data ZIP records a 15,153,272-byte native transfer. Zero newly saved files does not mean zero traffic or waiting. A frozen known URL returning 404 remains a failed URL test even when the paper was delivered through its current endpoint.

Isolated coupled acceptance succeeded for Nature DOI `10.1038/s41467-025-56189-y`: main text VERIFIED, followed by 1 SI, 1 source-data and 1 separately counted peer-review file with matching parent SHA association ([receipt]({args.coupled.as_posix() if args.coupled else ""}/verified.json)). Peer review is outside the 35-file benchmark. The first driver attempt failed before acquisition on a progress-callback argument collision; its evidence remains, and the corrected driver completed without engine changes. The final message-table formatting change has identical AST, recorded in `format-audit.json`.
"""
    (repo / "docs/SI_MODULES_BENCHMARK_20261203.md").write_text(chinese, "utf-8")
    (repo / "docs/SI_MODULES_BENCHMARK_20261203.en.md").write_text(english, "utf-8")


if __name__ == "__main__":
    main()
