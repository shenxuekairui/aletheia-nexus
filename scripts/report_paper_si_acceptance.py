"""Audit completed main/SI acceptance, package real artifacts and render reports."""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from collections import Counter
from pathlib import Path

from si_benchmark_metrics import digest, match_references, score_discovery


def read(path):
    return json.loads(path.read_text("utf-8"))


def verify_item(item, case, main=None):
    from aletheia_nexus.workbench.supplements import _validate_attachment

    path, source = Path(item["path"]), Path(item["source_record"])
    if digest(path) != item["sha256"] or digest(source) != item["source_record_sha256"]:
        raise ValueError("retained_payload_or_receipt_hash_mismatch")
    receipt = read(source)
    if receipt["sha256"] != item["sha256"] or receipt["role"] != item["role"]:
        raise ValueError("receipt_payload_or_role_mismatch")
    if main:
        parent = receipt.get("parent", {})
        if any(
            parent.get(key) != main[value]
            for key, value in {
                "pdf_sha256": "pdf_sha256",
                "sidecar_sha256": "sidecar_sha256",
                "article_id": "article_id",
                "doi": "doi",
            }.items()
        ):
            raise ValueError("main_parent_association_mismatch")
    elif (
        receipt.get("doi") != case["doi"]
        or receipt.get("association_status") != "DOI_ONLY"
    ):
        raise ValueError("standalone_diagnostic_parent_mismatch")
    _validate_attachment(path, path.suffix.lower())
    with path.open("rb") as stream:
        md5 = hashlib.file_digest(stream, "md5").hexdigest()
    checked = {**item, "verified_md5": md5, "bytes": path.stat().st_size}
    for ref in case["reference"]["files"]:
        if not match_references([ref], [checked])["matched_reference_ids"]:
            continue
        if ref.get("md5") and md5 != ref["md5"].lower():
            raise ValueError("independent_official_md5_mismatch")
        if ref.get("size_bytes") is not None and checked["bytes"] != ref["size_bytes"]:
            raise ValueError("independent_official_size_mismatch")
    return checked


def audit_assessment(case, assessment):
    result = {**assessment, "verified_files": [], "audit_errors": []}
    main = assessment.get("main")
    if main:
        from aletheia_nexus.content.gate import validate_parser_input

        try:
            current = validate_parser_input(main["pdf_path"], requested_doi=case["doi"])
            if (
                current.pdf_sha256 != main["pdf_sha256"]
                or current.sidecar_sha256 != main["sidecar_sha256"]
            ):
                raise ValueError("retained_main_or_sidecar_changed")
        except Exception as exc:
            result["audit_errors"].append({"type": type(exc).__name__, "stage": "main"})
            result["main_status"] = "INTEGRITY_AUDIT_FAILED"
            return result
    for item in assessment.get("verified_files", []):
        try:
            result["verified_files"].append(verify_item(item, case, main))
        except Exception as exc:
            result["audit_errors"].append(
                {
                    "type": type(exc).__name__,
                    "stage": "attachment",
                    "sha256": item.get("sha256"),
                }
            )
    result["delivery_score"] = score_discovery(case, result["verified_files"])
    result["listed_scope_pass"] = (
        result.get("main_status") == "VERIFIED"
        and not result["delivery_score"]["missing_reference_ids"]
        and not result["audit_errors"]
    )
    return result


def merge_payload(union, item, phase):
    """Deduplicate payload bytes while retaining distinct acquisition receipts."""
    key = (item["role"], item["sha256"])
    value = union.setdefault(key, {**item, "phase": phase, "source_records": []})
    if not any(
        r["sha256"] == item["source_record_sha256"] for r in value["source_records"]
    ):
        value["source_records"].append(
            {
                "path": item["source_record"],
                "sha256": item["source_record_sha256"],
                "phase": phase,
            }
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="Publish a clearly labeled progress report after all 20 cold cases, without claiming warm completion",
    )
    args = parser.parse_args()
    run_state = read(args.run / "state.json")
    if run_state["status"] != "FINISHED" and not args.allow_incomplete:
        raise ValueError("Cannot report unfinished acceptance as completed")
    manifest, protocol = read(args.manifest), read(args.run / "protocol.json")
    if digest(args.manifest) != protocol["manifest_sha256"]:
        raise ValueError("frozen_manifest_changed")
    for name, sha in protocol["source_sha256"].items():
        if digest(Path(protocol["source"]) / name) != sha:
            raise ValueError("production_engine_changed_after_acceptance")
    rows = [
        json.loads(line)
        for line in (args.run / "results.jsonl").read_text("utf-8").splitlines()
    ]
    indexed = {(r["case"], r["mode"]): r for r in rows}
    if len([r for r in rows if r["mode"] == "cold"]) != 20:
        raise ValueError("all_twenty_cold_cases_must_be_recorded")
    cases, artifacts = [], []
    for case in manifest["cases"]:
        directory = args.run / "cases" / case["id"]
        phases = {}
        for mode in ["cold", "diagnostic", "warm"]:
            path = directory / (mode + "-assessment.json")
            if path.exists():
                phases[mode] = audit_assessment(case, read(path))
            elif (case["id"], mode) in indexed:
                phases[mode] = indexed[case["id"], mode]
        cold = phases.get("cold", {})
        diagnostic = phases.get("diagnostic", {})
        warm = phases.get("warm", {})
        raw_path = directory / "cold.json"
        engine_row = (
            (read(raw_path).get("items") or [{}])[0] if raw_path.exists() else {}
        )
        failed_si = [
            {
                key: item.get(key)
                for key in (
                    "status",
                    "role",
                    "source_url",
                    "error",
                    "error_type",
                    "reason",
                    "diagnostics",
                )
            }
            for item in (engine_row.get("supplements") or {}).get("items", [])
            if item.get("status") not in {"SAVED", "REUSED"}
        ]
        refs = [r for r in case["reference"]["files"] if r["role"] != "PEER_REVIEW"]
        score = cold.get("delivery_score") or score_discovery(case, [])
        diagnostic_score = diagnostic.get("delivery_score")

        def payload_keys(value):
            return {(i["role"], i["sha256"]) for i in value.get("verified_files", [])}

        warm_payloads_same = bool(
            cold.get("listed_scope_pass")
            and warm.get("listed_scope_pass")
            and (cold.get("main") or {}).get("pdf_sha256")
            == (warm.get("main") or {}).get("pdf_sha256")
            and payload_keys(cold) == payload_keys(warm)
        )
        union = {}
        for mode, value in phases.items():
            for item in value.get("verified_files", []):
                merge_payload(union, item, mode)
            value_main = value.get("main")
            if (
                value_main
                and value.get("main_status") == "VERIFIED"
                and not any(e["stage"] == "main" for e in value.get("audit_errors", []))
            ):
                merge_payload(
                    union,
                    {
                        "role": "ARTICLE",
                        "path": value_main["pdf_path"],
                        "sha256": value_main["pdf_sha256"],
                        "source_record": value_main["sidecar_path"],
                        "source_record_sha256": value_main["sidecar_sha256"],
                        "bytes": Path(value_main["pdf_path"]).stat().st_size,
                    },
                    mode,
                )
        artifacts.extend(
            {
                **f,
                "case": case["id"],
                "doi": case["doi"],
                "publisher": case["publisher"],
            }
            for f in union.values()
        )
        cases.append(
            {
                "id": case["id"],
                "doi": case["doi"],
                "publisher": case["publisher"],
                **case["reference_counts"],
                "main_status": cold.get("main_status") or cold.get("status", "NOT_RUN"),
                "si_status": cold.get("si_status", "NOT_RUN"),
                "joint_listed_scope_pass": cold.get("listed_scope_pass", False),
                "strict_workflow_complete": cold.get("main_status") == "VERIFIED"
                and cold.get("si_status") == "COMPLETED",
                "si_discovery_score": cold.get("si_discovery_score"),
                "si_delivery_score": score,
                "diagnostic_si_status": diagnostic.get("status", "NOT_REQUIRED"),
                "diagnostic_si_delivery_score": diagnostic_score,
                "warm_main_status": warm.get("main_status")
                or warm.get("status", "NOT_RUN"),
                "warm_si_status": warm.get("si_status", "NOT_RUN"),
                "warm_reuse_valid": indexed.get((case["id"], "warm"), {}).get(
                    "warm_reuse_valid", False
                ),
                "warm_listed_scope_pass": warm.get("listed_scope_pass", False),
                "warm_payloads_unchanged": warm_payloads_same,
                "audit_errors": [
                    e
                    for value in phases.values()
                    for e in value.get("audit_errors", [])
                ],
                "cold_active_seconds": indexed.get((case["id"], "cold"), {}).get(
                    "active_seconds"
                ),
                "warm_active_seconds": indexed.get((case["id"], "warm"), {}).get(
                    "active_seconds"
                ),
                "artifact_count": len(union),
                "expected_targets": len(refs),
                "engine_main_status": engine_row.get("status"),
                "main_reason": engine_row.get("reason"),
                "main_reason_code": engine_row.get("reason_code"),
                "si_failed_items": failed_si,
                "si_errors": (engine_row.get("supplements") or {}).get("errors", []),
            }
        )
    expected = sum(c["downloadable_files"] for c in cases)
    coupled = sum(c["si_delivery_score"]["matched_known_references"] for c in cases)
    diagnostic = sum(
        (c["diagnostic_si_delivery_score"] or {}).get("matched_known_references", 0)
        for c in cases
    )
    result = {
        "dataset": manifest["name"],
        "manifest_sha256": protocol["manifest_sha256"],
        "engine_revision": protocol["engine_revision"],
        "production_modules": len(protocol["source_sha256"]),
        "planned_cases": 20,
        "main_verified": sum(c["main_status"] == "VERIFIED" for c in cases),
        "joint_listed_scope_pass": sum(c["joint_listed_scope_pass"] for c in cases),
        "strict_workflow_completed": sum(c["strict_workflow_complete"] for c in cases),
        "known_reference_targets": expected,
        "si_reference_discovered": sum(
            (c.get("si_discovery_score") or {}).get("matched_known_references", 0)
            for c in cases
        ),
        "coupled_reference_files_delivered": coupled,
        "diagnostic_only_reference_files_delivered": diagnostic,
        "warm_validated_reuse_cases": sum(c["warm_reuse_valid"] for c in cases),
        "warm_payload_unchanged_cases": sum(
            c["warm_payloads_unchanged"] for c in cases
        ),
        "audit_failures": sum(len(c["audit_errors"]) for c in cases),
        "cases": cases,
        "raw_summary": read(args.run / "summary.json"),
        "limits": manifest["limits"],
        "reference_authority": "Assistant-independent official sources, not expert gold; article completeness unconfirmed",
        "run_status": run_state["status"],
        "warm_cases_recorded": sum(r["mode"] == "warm" for r in rows),
        "report_is_final": run_state["status"] == "FINISHED",
    }
    result["acceptance"] = (
        "LISTED_SCOPE_PASS"
        if result["joint_listed_scope_pass"] == 20
        and result["warm_validated_reuse_cases"] == 20
        and not result["audit_failures"]
        else "ACCEPTANCE_NOT_MET"
    )
    if not result["report_is_final"]:
        result["acceptance"] = (
            "PRIMARY_ACCEPTANCE_NOT_MET_WARM_IN_PROGRESS"
            if result["joint_listed_scope_pass"] < 20
            else "PRIMARY_SCOPE_PASS_WARM_IN_PROGRESS"
        )
    args.output.mkdir(parents=True, exist_ok=True)
    package = args.output / "AN_main_and_SI_20papers.zip"
    index = {
        "scope": "Verified main articles, coupled SI and separately marked DOI-only diagnostics; failed/unverified payloads excluded",
        "manifest_sha256": protocol["manifest_sha256"],
        "files": [],
    }
    for item in artifacts:
        item["archive_path"] = (
            f"{item['case']}/{item['role']}-{item['sha256'][:16]}{Path(item['path']).suffix.lower()}"
        )
        for receipt in item["source_records"]:
            receipt["archive_path"] = (
                item["case"] + "/sources/" + receipt["sha256"] + ".json"
            )
        index["files"].append(item)
    if not package.exists():
        with zipfile.ZipFile(package, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            for item in artifacts:
                archive.write(item["path"], item["archive_path"])
                for receipt in item["source_records"]:
                    archive.write(receipt["path"], receipt["archive_path"])
            archive.writestr(
                "index.json", json.dumps(index, ensure_ascii=False, indent=2)
            )
        with zipfile.ZipFile(package) as archive:
            if archive.testzip() is not None:
                raise ValueError("delivery_package_crc_failed")
    else:
        with zipfile.ZipFile(package) as archive:
            old = json.loads(archive.read("index.json"))
            if old != index:
                raise ValueError("existing_delivery_package_has_different_artifacts")
    result["delivery"] = {
        "package": str(package),
        "sha256": digest(package),
        "files": len(artifacts),
        "bytes": sum(i["bytes"] for i in artifacts),
        "roles": dict(Counter(i["role"] for i in artifacts)),
    }
    (args.output / "artifact-index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    (args.output / "acceptance.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    import csv

    fields = [
        "id",
        "publisher",
        "doi",
        "si_files",
        "source_data_files",
        "main_status",
        "si_status",
        "joint_listed_scope_pass",
        "strict_workflow_complete",
        "delivered",
        "expected_targets",
        "diagnostic_si_status",
        "diagnostic_delivered",
        "warm_main_status",
        "warm_si_status",
        "warm_reuse_valid",
    ]
    with (args.output / "per-paper.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for c in cases:
            writer.writerow(
                {
                    **{key: c[key] for key in fields if key in c},
                    "delivered": c["si_delivery_score"]["matched_known_references"],
                    "diagnostic_delivered": (
                        c["diagnostic_si_delivery_score"] or {}
                    ).get("matched_known_references", 0),
                }
            )
    table = [
        "| 案例 | 出版社 | 正文 | SI 状态 | 联合参考交付 | 独立 SI 诊断 | 复用核验 |",
        "|---|---|---|---|---:|---|---|",
    ]
    for c in cases:
        table.append(
            f"| {c['id']} | {c['publisher']} | {c['main_status']} | {c['si_status']} | {c['si_delivery_score']['matched_known_references']}/{c['expected_targets']} | {c['diagnostic_si_status']} | {c['warm_reuse_valid']} |"
        )
    findings = [
        {
            "case": c["id"],
            "main_reason": c["main_reason"],
            "si_failed_items": c["si_failed_items"],
            "si_errors": c["si_errors"],
            "missing": c["si_delivery_score"]["missing_reference_ids"],
        }
        for c in cases
        if c["si_failed_items"] or c["si_errors"] or not c["joint_listed_scope_pass"]
    ]
    result["findings"] = findings
    (args.output / "acceptance.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    repo = Path(__file__).resolve().parents[1]
    article_payloads = result["delivery"]["roles"].get("ARTICLE", 0)
    timing = result["raw_summary"]["timing_by_mode"]
    timing_table = [
        "| Mode | Recorded | Wall seconds | Interaction wait seconds | Active seconds |",
        "|---|---:|---:|---:|---:|",
        *[
            f"| {mode} | {values['rows']} | {values['wall_seconds']:.2f} | {values['interaction_wait_seconds']:.2f} | {values['active_seconds']:.2f} |"
            for mode, values in timing.items()
        ],
    ]
    body = f"""# 新 20 篇正文与 SI 联合验收：2026-12-03

[English](PAPER_SI_ACCEPTANCE_20261203.en.md)

当前引擎的独立样本验收，20 新 DOI、10 家出版社各 2 篇，34 SI + 2 源数据，另 2 审稿文件不评分。参考文件在获取前独立核对并冻结；输入引擎的只有 DOI。引擎版本 `{protocol["engine_revision"]}`，全程不修改生产代码，未按成败换样。

报告状态：**{"最终报告" if result["report_is_final"] else "阶段报告：首轮已完成，同库复测尚未完成"}**；运行状态 `{result["run_status"]}`，已记录同库复测 {result["warm_cases_recorded"]}/20。以下首轮计分使用全部 20 篇；未完成的复测不冒充通过。

验收结论：**{result["acceptance"]}**。正文验证 **{result["main_verified"]}/20**；正文与全部已列 SI 同时成功 **{result["joint_listed_scope_pass"]}/20**；严格流程完成 **{result["strict_workflow_completed"]}/20**。联合路线实际交付已列附件 **{coupled}/{expected}**；正文失败后的独立 SI 诊断另取得 **{diagnostic}** 个参考文件，不计作联动成功。有效复用 **{result["warm_validated_reuse_cases"]}/20**；文件/来源/父文关联审计错误 **{result["audit_failures"]}**。

已列参考发现 {result["si_reference_discovered"]}/{expected}。复测中内容与原文库一致且参考齐全的案例 {result["warm_payload_unchanged_cases"]}；内容一致不等于复用路径或回执一致。同库复测是再次提交新任务，不是复用原 checkpoint 的恢复入口；原任务恢复入口没有由本轮单独验收。新的获取回执与原回执不同时分别保留，不能称为原文件损坏，也不能称为稳定复用通过。

{chr(10).join(table)}

首轮两个明确缺口分别位于不同模块：Elsevier-02 的 MP4 已发现，实际返回 `200 video/mp4`，随后是 `206` 分段媒体响应，但 30 秒内没有形成 AN 所属的完成下载，因此不能把视频可播放当成文件已保存；这份文件约 1.89 MB，没有触及 100 MiB 上限。MDPI-01 的正文已经验证，但 SI 来源检查出现 `about:blank`、DOI 入口的 URL 守卫错误和 `BROWSER_PAGE_UNAVAILABLE`，没有进入附件交付；证据指向正文与 SI 的来源页衔接，根因仍待下一轮模块调查，不能归因为没有 SI。

Royal-01 与 T&F-02 的全部已列参考文件已取得，但严格状态为 PARTIAL：前者正确拒绝仅含外部托管说明的额外 ZIP，后者有另一附件入口返回 INTERACTION_REQUIRED。不能把额外入口失败算成已列参考遗漏，也不能把严格状态改成 COMPLETED。这些失败和对应原始诊断全部保留。下一轮优化应依次处理通用内嵌媒体交付、正文到 SI 的可靠来源上下文、同库新任务的身份与来源复用；本次验收没有实施这些改动。

本次时间记录（含已完成行，秒）：

{chr(10).join(timing_table)}

失败与部分完成的原始原因：

```json
{json.dumps(findings, ensure_ascii=False, indent=2)}
```

证据：[冻结清单](../benchmarks/paper_si_acceptance_20261203/manifest.json)、[逐篇 CSV]({(args.output / "per-paper.csv").as_posix()})、[原始结果]({(args.run / "results.jsonl").as_posix()})、[输入及源码哈希]({(args.run / "protocol.json").as_posix()})、[机器记录](validation/paper-si-acceptance-20261203.json)。[真实文件包]({package.as_posix()})共 {len(artifacts)} 个文件、{result["delivery"]["bytes"]} 字节，含正文/附件来源回执与索引，不包含失败或未验证文件；角色为 `{result["delivery"]["roles"]}`。正文失败时的附件按 DOI_ONLY 诊断单列。

包内有 {article_payloads} 份不同 SHA 的正文文件，对应的是同一批 20 篇论文，不是 {article_payloads} 篇；复测重新取得的字节不同版本分别保留，不擅自合并，也不把 SHA 差异称为内容损坏。首轮与复测的已验证来源记录均保留，附件各自绑定实际取得的父正文与回执。

逐文件重新核验 SHA、格式及来源回执；已知官方 MD5/大小再独立核对，关联附件必须同时匹配父正文 PDF、sidecar、文章 ID 和 DOI。正文未取得时，SI 状态为未执行或独立诊断，不误报没有 SI。静态页面、官方仓库、动态 CDN、直接 ZIP、RAR、视频和文本数据均按冻结清单保留原分母。

全部使用固定 AN Edge human-handoff，普通标签后台，真实门禁保持等待。浏览器、网络缓存及认证保留；空文库仅指初始文献存储为空，参考采集会预热页面。活动耗时排除交互等待，但不是可推广的冷网络速度基准。复用成功不保证没有页面请求或镜像重传。

Windows 窗口核对工具因无法可靠识别当前浏览器 URL 而停止；之后没有再使用 Windows UI 自动化操作浏览器。既有 AN 验收任务继续运行，后续状态来自该进程的记录，未另外启动浏览器或下载控制器。

结果仅证明已列官方清单的覆盖；全文章穷尽完整性 UNCONFIRMED，参考为助手复核而非专家金标准。全正例集不能测无 SI 分类正确率或全网精确率。旧 linkinghub 导航错误、图形摘要误列及延迟加载造成的参考采集问题均在正式验收前修正并保留证据，没有用 AN 识别结果生成答案。单文件默认 100 MiB，超限仍单列，未将跳过算作下载。没有模型调用、前端或生产文库修改、发布或提交。
"""
    (repo / "docs/PAPER_SI_ACCEPTANCE_20261203.md").write_text(body, "utf-8")
    english = f"""# Independent main-paper and SI acceptance: 2026-12-03

[中文](PAPER_SI_ACCEPTANCE_20261203.md)

Twenty new DOI across ten publishers; 34 SI and 2 source-data targets, plus 2 peer-review references excluded from scoring. Independently collected official references were frozen before testing; the engine receives DOI only. Fixed production revision `{protocol["engine_revision"]}`; no engine changes or outcome-based replacements.

Report status: **{"FINAL" if result["report_is_final"] else "PROGRESS: all cold cases finished, warm repeats incomplete"}**. Run state `{result["run_status"]}`; warm rows recorded {result["warm_cases_recorded"]}/20. Unfinished repeats are not counted as passed.

Verdict: **{result["acceptance"]}**. Main VERIFIED {result["main_verified"]}/20; joint listed-reference pass {result["joint_listed_scope_pass"]}/20; strict complete {result["strict_workflow_completed"]}/20. Coupled reference delivery {coupled}/{expected}; diagnostic-only SI after main failure {diagnostic}, never counted as coupled success. Validated warm reuse {result["warm_validated_reuse_cases"]}/20; integrity/parent audit errors {result["audit_failures"]}.

Reference discovery {result["si_reference_discovered"]}/{expected}. Complete listed-reference repeats with unchanged payload content: {result["warm_payload_unchanged_cases"]}. Same bytes do not establish unchanged locations/receipts. Warm repeats submit a new task into the same library; the original checkpoint recovery entry is not independently tested. Distinct acquisition receipts are retained, not misreported as corruption or stable reuse.

{chr(10).join(table).replace("案例", "Case").replace("出版社", "Publisher").replace("正文", "Main").replace("SI 状态", "SI status").replace("联合参考交付", "Coupled reference delivery").replace("独立 SI 诊断", "SI-only diagnostic").replace("复用核验", "Warm integrity")}

Two cold reference misses concern different modules. Elsevier-02's MP4 was discovered and returned `200 video/mp4` followed by `206` range responses, but no owned download completed in 30 seconds. Playback is not verified file delivery; the approximately 1.89 MB video is below the 100 MiB cap. MDPI-01's main article was verified, while SI source inspection failed on `about:blank`/DOI-entry URL guards and `BROWSER_PAGE_UNAVAILABLE`, before attachment transfer. This suggests a main-to-SI page-context issue; the root cause remains unconfirmed and is not evidence of SI absence.

Royal-01 and T&F-02 delivered every listed reference but remain strict PARTIAL. Royal correctly rejected an additional ZIP containing only external-hosting notes; another T&F attachment entry returned INTERACTION_REQUIRED. Neither means a listed-reference miss or strict COMPLETED. A subsequent module-focused round should address generic inline-media transfer, reliable main-to-SI source context, and identity/provenance reuse for new same-library tasks. Those changes were not implemented during this acceptance.

Timing for recorded rows, in seconds:

{chr(10).join(timing_table)}

Raw cold findings and diagnostics:

```json
{json.dumps(findings, ensure_ascii=False, indent=2)}
```

[Frozen references](../benchmarks/paper_si_acceptance_20261203/manifest.json), [per-case CSV]({(args.output / "per-paper.csv").as_posix()}), [raw results]({(args.run / "results.jsonl").as_posix()}), [protocol/source hashes]({(args.run / "protocol.json").as_posix()}), [machine record](validation/paper-si-acceptance-20261203.json). The [verified package]({package.as_posix()}) contains {len(artifacts)} payloads / {result["delivery"]["bytes"]} bytes plus receipts and index; failed/unverified files are excluded. Roles: `{result["delivery"]["roles"]}`. DOI-only diagnostics remain separate from verified-main association.

There are {article_payloads} distinct main-PDF payload hashes for the same twenty articles, not {article_payloads} papers. Byte-different acquisitions from the repeat phase remain separate; they are neither silently merged nor described as corruption. Preserve both cold and repeat provenance, with each attachment bound to its actual parent PDF and receipt.

Rehash actual artifacts/receipts, recheck formats and official size/MD5 where supplied, and verify attachment parent PDF SHA, sidecar SHA, article ID and DOI. Main failure is never evidence of SI absence. Failed, blocked and unrun cases remain in the denominator. Reuse the original Edge window; ordinary tabs stay background and real manual gates wait. Browser/network caches and authentication remain, including warmed reference pages; empty libraries do not imply cold network caches. Reuse does not imply zero retransmission or requests. Timing excludes recorded interaction waiting and cannot establish a general Internet speed multiplier.

The Windows window-inspection tool stopped because it could not reliably identify the current browser URL. No Windows UI automation was used afterward. The existing AN acceptance process continued; subsequent status came from its own records, without another browser or download controller.

Coverage is limited to listed official files, not exhaustive article completeness or expert gold. This all-positive set cannot measure absence classification or global precision. Reference-collection navigation, graphical-abstract and delayed-rendering errors were corrected before acceptance with evidence retained, without using AN SI recognition to create answers. The 100 MiB cap remains explicit; skipped files are not delivered. No model calls, frontend/production-library edits, release or commit.
"""
    (repo / "docs/PAPER_SI_ACCEPTANCE_20261203.en.md").write_text(english, "utf-8")
    (repo / "docs/validation/paper-si-acceptance-20261203.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    print(
        json.dumps(
            {
                key: result[key]
                for key in [
                    "acceptance",
                    "main_verified",
                    "joint_listed_scope_pass",
                    "known_reference_targets",
                    "coupled_reference_files_delivered",
                    "diagnostic_only_reference_files_delivered",
                    "warm_validated_reuse_cases",
                    "audit_failures",
                    "delivery",
                ]
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
