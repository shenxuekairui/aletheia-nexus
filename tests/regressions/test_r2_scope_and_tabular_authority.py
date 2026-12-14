"""Comprehensive R2 regressions for P0 Scope-Consent Parity (3.A) and P1 Tabular Authority (3.B)."""

from __future__ import annotations

import json
import zipfile
from copy import deepcopy
from pathlib import Path

import pytest
from an_testkit.library import make_attachment, make_verified_paper
from an_testkit.r1_fixtures import build_r1_paper_pair, make_r1_xlsx_bytes
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.processing.contracts import digest
from aletheia_nexus.processing.engine import write_json
from aletheia_nexus.processing.materials import build_package, load_source
from aletheia_nexus.processing.native_table import (
    build_tabular_cell_index,
    read_native_xlsx,
)
from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.processing.results import (
    RESULT_SCHEMA,
    check_response,
    export_results,
    make_result,
    seal_result,
    verify_result,
    verify_tabular_sources_on_disk,
)
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.research import WorkbenchResearch
from aletheia_nexus.workbench.web.components.tabular_reader import (
    build_tabular_inspector_model,
)
from aletheia_nexus.workbench.web.presenters.research_presenter import ResearchPresenter


def _recording_provider(recorded: list[dict], *, answer_value: str | None = None):
    class Observer:
        identity = {"provider": "offline-r2-observer"}

        def generate(self, request, schema, images, budget, max_output_tokens):
            recorded.append(deepcopy(request))
            budget.reserve(0.0).update(status="completed", estimated_cost=0)
            doc = request["material"]["documents"][0]
            if answer_value is not None:
                quote = f"Measurements!B2={answer_value}"
                return {
                    "records": [
                        {
                            "id": "r1",
                            "subject": "Sample",
                            "stage": "measurement",
                            "fields": {
                                "finding": {
                                    "value": f"{answer_value} mV",
                                    "raw_value": answer_value,
                                    "unit": "mV",
                                    "status": "normalized",
                                    "nature": "reported",
                                    "context": "Measurements B2",
                                    "step_ids": [],
                                    "citations": [
                                        {
                                            "source_id": doc["id"],
                                            "page": 1,
                                            "block_id": None,
                                            "quote": quote,
                                        }
                                    ],
                                }
                            },
                            "steps": [],
                        }
                    ],
                    "claims": [],
                    "issues": [],
                    "requests": [],
                }
            blk = (doc.get("blocks") or [{}])[0]
            return {
                "records": [
                    {
                        "id": "r1",
                        "subject": "Alpha",
                        "stage": "measurement",
                        "fields": {
                            "finding": {
                                "value": "observed",
                                "raw_value": "observed",
                                "unit": None,
                                "status": "reported",
                                "nature": "reported",
                                "context": "observed",
                                "step_ids": [],
                                "citations": [
                                    {
                                        "source_id": doc["id"],
                                        "page": blk.get("page", 1),
                                        "block_id": blk.get("id"),
                                        "quote": blk.get("text") or "observed",
                                    }
                                ],
                            }
                        },
                        "steps": [],
                    }
                ],
                "claims": [],
                "issues": [],
                "requests": [],
            }

    return Observer()


def test_r2_p0_scope_manifest_blocks_cross_paper_pdf_tables_notes_and_notices(
    tmp_path: Path,
) -> None:
    """3.A: Only Paper A authorized -> any B PDF SI, CSV/TSV/XLSX, notes, or notices fail closed with 0 calls."""
    with workbench_app_context(tmp_path) as app:
        ctx = app.lease
        fx = build_r1_paper_pair(
            tmp_path / "fx",
            library=ctx.library,
            include_oversized=True,
            include_excluded=True,
        )
        a = fx["paper_a"]
        b = fx["paper_b"]
        ai = a["row"]["id"]
        bi = b["row"]["id"]
        ctx.research.parse([ai, bi], include_si=True)
        ctx.library.set_selection([ai], mode="replace")
        rp = ResearchPresenter(ctx, app.drafts)

        t_a_no_si = rp.build_local_plan(
            "Measure A article only",
            [ai],
            include_si=False,
            mode="parsed",
            extraction_strategy="direct",
        )
        t_a_si = rp.build_local_plan(
            "Measure A with SI",
            [ai],
            include_si=True,
            mode="parsed",
            extraction_strategy="direct",
        )
        t_b_si = rp.build_local_plan(
            "Measure B with SI",
            [bi],
            include_si=True,
            mode="parsed",
            extraction_strategy="direct",
        )

        recorded: list[dict] = []
        provider = _recording_provider(recorded)
        real_execute = ctx.research.execute
        ctx.research.execute = lambda t, *, consent=False, **kw: real_execute(
            t, consent=consent, provider=provider, **kw
        )

        # 1. Valid positive control: A_article (include_si=False)
        updated_a0 = rp.apply_plan_edits(
            deepcopy(t_a_no_si),
            extraction_strategy="direct",
            context_pages=1,
            basket_ids=[ai],
            include_si=False,
            mode="parsed",
        )
        snap_a0 = deepcopy(rp.confirmed_scope)
        assert snap_a0 is not None
        assert snap_a0["authorized_materials"][0]["attachments"] == []
        j0 = rp.submit_execute(
            updated_a0,
            content_consent=True,
            consent_grant=rp.issue_execute_consent_grant(
                updated_a0, scope_snapshot=snap_a0
            ),
            scope_snapshot=snap_a0,
            expected_scope_digest=snap_a0["scope_digest"],
            expected_scope_epoch=snap_a0["scope_epoch"],
            basket_ids=[ai],
            include_si=False,
            mode="parsed",
        )
        assert wait_job(ctx.jobs, j0["id"], timeout=30)["status"] == "COMPLETED"
        assert len(recorded) == 1
        req_a0 = json.dumps(recorded[0], ensure_ascii=False)
        assert a["markers"]["pdf_only"] in req_a0
        for forbidden in (
            a["markers"]["csv"],
            a["markers"]["tsv"],
            a["markers"]["xlsx_b2"],
            a["markers"]["pdf_si"],
            b["markers"]["pdf_only"],
            b["markers"]["csv"],
            b["markers"]["tsv"],
            b["markers"]["xlsx_b2"],
            b["markers"]["pdf_si"],
        ):
            assert forbidden not in req_a0

        # 2. Valid positive control: A_with_SI (include_si=True)
        recorded.clear()
        updated_a_si = rp.apply_plan_edits(
            deepcopy(t_a_si),
            extraction_strategy="direct",
            context_pages=1,
            basket_ids=[ai],
            include_si=True,
            mode="parsed",
        )
        snap_a_si = deepcopy(rp.confirmed_scope)
        assert snap_a_si is not None
        assert len(snap_a_si["authorized_materials"][0]["attachments"]) >= 5
        j1 = rp.submit_execute(
            updated_a_si,
            content_consent=True,
            consent_grant=rp.issue_execute_consent_grant(
                updated_a_si, scope_snapshot=snap_a_si
            ),
            scope_snapshot=snap_a_si,
            expected_scope_digest=snap_a_si["scope_digest"],
            expected_scope_epoch=snap_a_si["scope_epoch"],
            basket_ids=[ai],
            include_si=True,
            mode="parsed",
        )
        assert wait_job(ctx.jobs, j1["id"], timeout=30)["status"] == "COMPLETED"
        assert len(recorded) == 1
        req_a_si = json.dumps(recorded[0], ensure_ascii=False)
        for expected in (
            a["markers"]["pdf_only"],
            a["markers"]["csv"],
            a["markers"]["tsv"],
            a["markers"]["xlsx_b2"],
            a["markers"]["pdf_si"],
            a["markers"]["shared_csv"],
        ):
            assert expected in req_a_si
        for forbidden in (
            a["markers"]["excluded_role"],
            b["markers"]["pdf_only"],
            b["markers"]["csv"],
            b["markers"]["tsv"],
            b["markers"]["xlsx_b2"],
            b["markers"]["pdf_si"],
            b["markers"]["excluded_role"],
        ):
            assert forbidden not in req_a_si

        # 3. Build every adversarial payload targeting Paper A
        b_doc = t_b_si["documents"][0]
        b_csv_ts = next(
            t for t in b_doc["tabular_sources"] if t["source_format"] == "csv"
        )
        b_tsv_ts = next(
            t for t in b_doc["tabular_sources"] if t["source_format"] == "tsv"
        )
        b_xlsx_ts = next(
            t for t in b_doc["tabular_sources"] if t["source_format"] == "xlsx"
        )

        # Spoofed paper_id/source_id on Paper B's CSV/TSV/XLSX trying to masquerade as Paper A
        b_xlsx_spoofed = deepcopy(b_xlsx_ts)
        b_xlsx_spoofed["paper_id"] = ai
        b_xlsx_spoofed["source_id"] = ai

        case_a_plus_b_pdf_si = deepcopy(t_a_no_si)
        case_a_plus_b_pdf_si["documents"].extend(deepcopy(t_b_si["documents"][1:]))

        case_a_plus_b_csv = deepcopy(t_a_no_si)
        case_a_plus_b_csv["documents"][0]["tabular_sources"] = [deepcopy(b_csv_ts)]

        case_a_plus_b_tsv = deepcopy(t_a_no_si)
        case_a_plus_b_tsv["documents"][0]["tabular_sources"] = [deepcopy(b_tsv_ts)]

        case_a_plus_b_xlsx_spoofed = deepcopy(t_a_no_si)
        case_a_plus_b_xlsx_spoofed["documents"][0]["tabular_sources"] = [b_xlsx_spoofed]

        case_a_plus_b_all_tables = deepcopy(t_a_no_si)
        for key in ("notes", "tabular_sources", "table_notices"):
            if key in b_doc:
                case_a_plus_b_all_tables["documents"][0][key] = deepcopy(b_doc[key])

        case_a_plus_b_tab_notes_only = deepcopy(t_a_no_si)
        case_a_plus_b_tab_notes_only["documents"][0]["notes"] = deepcopy(b_doc["notes"])

        case_a_plus_b_plain_notes = deepcopy(t_a_si)
        case_a_plus_b_plain_notes["documents"][0]["notes"] = [
            *case_a_plus_b_plain_notes["documents"][0]["notes"],
            f"Injected foreign note: {b['markers']['csv']}",
        ]

        case_a_plus_b_fake_notice = deepcopy(t_a_si)
        case_a_plus_b_fake_notice["documents"][0]["table_notices"] = [
            {
                "paper_id": bi,
                "filename": "paper_b_fake_big.csv",
                "reason": "max_cells_exceeded",
                "available_sheets": ["paper_b_fake_big"],
                "detail": "injected notice",
            }
        ]

        adversarial_cases = [
            ("A_mismatch_si_off", deepcopy(t_a_si), False),
            ("A_plus_B_PDF_SI", case_a_plus_b_pdf_si, True),
            ("A_plus_B_CSV", case_a_plus_b_csv, True),
            ("A_plus_B_TSV", case_a_plus_b_tsv, True),
            ("A_plus_B_XLSX_spoofed_parent", case_a_plus_b_xlsx_spoofed, True),
            ("A_plus_B_all_tables", case_a_plus_b_all_tables, True),
            ("A_plus_B_tabular_notes_only", case_a_plus_b_tab_notes_only, True),
            ("A_plus_B_plain_notes", case_a_plus_b_plain_notes, True),
            ("A_plus_B_table_notice", case_a_plus_b_fake_notice, True),
        ]

        recorded.clear()
        for label, bad_task, include_si_flag in adversarial_cases:
            # 1) Presenter apply_plan_edits rejects immediately with ValueError
            with pytest.raises(ValueError):
                rp.apply_plan_edits(
                    deepcopy(bad_task),
                    extraction_strategy="direct",
                    context_pages=1,
                    basket_ids=[ai],
                    include_si=include_si_flag,
                    mode="parsed",
                )
            # 2) Presenter build_scope_snapshot rejects immediately with ValueError
            with pytest.raises(ValueError):
                rp.build_scope_snapshot(
                    deepcopy(bad_task),
                    basket_ids=[ai],
                    include_si=include_si_flag,
                )
            # 3) Direct WorkbenchResearch.execute with scope_binding rejects with ProcessingError
            forged_scope = {
                **(snap_a_si if include_si_flag else snap_a0),
                "include_si": include_si_flag,
                "basket_ids": [ai],
            }
            with pytest.raises(ProcessingError):
                real_execute(
                    deepcopy(bad_task),
                    consent=True,
                    provider=provider,
                    scope_binding=forged_scope,
                )
            # 4) Direct WorkbenchResearch.execute WITHOUT scope_binding ALSO blocks cross-paper SI/tables/tab-notes
            if label not in {"A_mismatch_si_off", "A_plus_B_plain_notes"}:
                with pytest.raises(ProcessingError):
                    real_execute(
                        deepcopy(bad_task),
                        consent=True,
                        provider=provider,
                    )
        assert recorded == [], (
            "Zero model calls allowed for any invalid/cross-paper task"
        )


def test_r2_p0_same_byte_different_parent_binding_and_stale_races_and_advanced_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3.A: Same attachment bytes bound to different parents are judged per-parent; races fail closed; advanced edits work."""
    with workbench_app_context(tmp_path) as app:
        ctx = app.lease
        paper_a = make_verified_paper(
            ctx.library, doi="10.5555/r2.same.a", title="Paper A SameBytes", pages=2
        )
        paper_b = make_verified_paper(
            ctx.library, doi="10.5555/r2.same.b", title="Paper B SameBytes"
        )
        paper_c = make_verified_paper(
            ctx.library, doi="10.5555/r2.same.c", title="Paper C NoAttachment"
        )
        identical_bytes = b"sample,value\nShared_Standard,148.62\n"
        make_attachment(
            paper_a,
            suffix=".csv",
            role="SOURCE_DATA",
            filename="shared_ref.csv",
            content=identical_bytes,
            library=ctx.library,
        )
        make_attachment(
            paper_b,
            suffix=".csv",
            role="SOURCE_DATA",
            filename="shared_ref.csv",
            content=identical_bytes,
            library=ctx.library,
        )
        ctx.research.parse(
            [paper_a["id"], paper_b["id"], paper_c["id"]], include_si=True
        )
        rp = ResearchPresenter(ctx, app.drafts)

        plan_a = rp.build_local_plan(
            "Analyze A",
            [paper_a["id"]],
            include_si=True,
            mode="parsed",
            extraction_strategy="direct",
        )
        plan_b = rp.build_local_plan(
            "Analyze B",
            [paper_b["id"]],
            include_si=True,
            mode="parsed",
            extraction_strategy="direct",
        )
        plan_c = rp.build_local_plan(
            "Analyze C",
            [paper_c["id"]],
            include_si=True,
            mode="parsed",
            extraction_strategy="direct",
        )

        a_ts = plan_a["documents"][0]["tabular_sources"][0]
        b_ts = plan_b["documents"][0]["tabular_sources"][0]
        assert a_ts["attachment_sha256"] == b_ts["attachment_sha256"]
        assert a_ts["receipt_sha256"] != b_ts["receipt_sha256"]
        assert a_ts["attachment_id"] != b_ts["attachment_id"]

        # 1. Legitimate A with A's shared_ref.csv -> ALLOWED (plus legitimate advanced edits!)
        edited_a = deepcopy(plan_a)
        edited_a["objective"] = "Updated advanced objective for A"
        edited_a["documents"][0]["pages"] = [1]
        edited_a["fields"].append(
            {
                "id": "extra_note",
                "label": "Extra",
                "type": "string",
                "description": "Extra metric",
            }
        )
        edited_a["budget"]["max_cost"] = 1.25
        saved_a = rp.apply_plan_edits(
            edited_a,
            extraction_strategy="source_first",
            context_pages=2,
            query="Shared_Standard",
            rules=["Keep units verbatim"],
            basket_ids=[paper_a["id"]],
            include_si=True,
            mode="parsed",
        )
        assert saved_a["objective"] == "Updated advanced objective for A"
        assert saved_a["extraction_strategy"] == "source_first"
        assert saved_a["context_pages"] == 2
        assert saved_a["documents"][0]["pages"] == [1]
        assert len(saved_a["fields"]) == 2

        # 2. Unauthorized: Paper A task injected with Paper B's same-byte attachment -> REJECTED!
        injected_b_into_a = deepcopy(plan_a)
        spoofed_b_ts = deepcopy(b_ts)
        spoofed_b_ts["paper_id"] = paper_a["id"]
        spoofed_b_ts["source_id"] = paper_a["id"]
        injected_b_into_a["documents"][0]["tabular_sources"] = [spoofed_b_ts]
        with pytest.raises(ValueError):
            rp.apply_plan_edits(
                injected_b_into_a,
                extraction_strategy="direct",
                context_pages=1,
                basket_ids=[paper_a["id"]],
                include_si=True,
                mode="parsed",
            )
        with pytest.raises(ProcessingError):
            load_source(
                injected_b_into_a["documents"][0], ctx.research.workspace, "parsed"
            )

        # 3. Unauthorized: Paper C (which has NO attachment) injected with Paper B's attachment -> REJECTED!
        injected_b_into_c = deepcopy(plan_c)
        injected_b_into_c["documents"][0]["tabular_sources"] = [deepcopy(b_ts)]
        injected_b_into_c["documents"][0]["notes"] = deepcopy(
            plan_b["documents"][0]["notes"]
        )
        with pytest.raises(ValueError):
            rp.apply_plan_edits(
                injected_b_into_c,
                extraction_strategy="direct",
                context_pages=1,
                basket_ids=[paper_c["id"]],
                include_si=True,
                mode="parsed",
            )

        # 4. Stale / cloned / refreshed / cost-changed / async race checks -> 0 calls
        recorded: list[dict] = []
        provider = _recording_provider(recorded)
        real_exec = ctx.research.execute
        ctx.research.execute = lambda t, *, consent=False, **kw: real_exec(
            t, consent=consent, provider=provider, **kw
        )

        # Cost cap change invalidates previous scope digest & grant
        snap_before = deepcopy(rp.confirmed_scope)
        grant_before = rp.issue_execute_consent_grant(
            saved_a, scope_snapshot=snap_before
        )
        cost_changed = deepcopy(saved_a)
        cost_changed["budget"]["max_cost"] = 9.99
        with pytest.raises(ValueError):
            rp.submit_execute(
                cost_changed,
                content_consent=True,
                consent_grant=grant_before,
                scope_snapshot=snap_before,
                expected_scope_digest=snap_before["scope_digest"],
                expected_scope_epoch=snap_before["scope_epoch"],
                basket_ids=[paper_a["id"]],
                include_si=True,
                mode="parsed",
            )

        # Reloading poisoned draft with B's table under A's basket marks draft stale/unconfirmed
        rp.save_draft(
            {
                "goal": "Analyze A",
                "include_si": True,
                "mode": "parsed",
                "task": injected_b_into_a,
                "document_ids": [paper_a["id"]],
            }
        )
        reloaded = rp.load_draft(
            known_doc_ids={paper_a["id"], paper_b["id"], paper_c["id"]}
        )
        assert reloaded["scope_unconfirmed"] is True
        assert reloaded["task_stale"] is True
        assert rp.confirmed_scope is None
        with pytest.raises(ValueError):
            rp.submit_execute(reloaded["task"], content_consent=True)

        # Cloning poisoned task marks draft unconfirmed
        cloned = rp.prepare_cloned_draft(
            injected_b_into_a, basket_ids=[paper_a["id"]], include_si=True
        )
        assert cloned["scope_unconfirmed"] is True
        assert cloned["task_stale"] is True

        # Stale async remote plan race rejected
        monkeypatch.setattr(
            ctx.research,
            "plan",
            lambda goal, ids, **kw: {"task": deepcopy(plan_a), "status": "COMPLETED"},
        )
        ep = rp.scope_epoch
        pgrant = rp.issue_plan_consent_grant(
            "Analyze A", [paper_a["id"]], include_si=True
        )
        pjob = rp.submit_remote_plan(
            "Analyze A",
            [paper_a["id"]],
            include_si=True,
            planning_consent=True,
            consent_grant=pgrant,
            expected_scope_epoch=ep,
        )
        done_p = wait_job(ctx.jobs, pjob["id"], timeout=30)
        rp.bump_scope_epoch()
        with pytest.raises(ValueError):
            rp.load_planned_task(done_p, basket_ids=[paper_a["id"]], include_si=True)
        assert recorded == []

        # Multi-round extra-page request stays strictly within authorized Paper A scope
        multi_calls: list[dict] = []

        class _TwoRoundProvider:
            identity = {"provider": "offline-r2-multi-round"}

            def generate(self, request, schema, images, budget, max_output_tokens):
                multi_calls.append(deepcopy(request))
                budget.reserve(0.0).update(status="completed", estimated_cost=0)
                doc = request["material"]["documents"][0]
                if len(multi_calls) == 1:
                    return {
                        "records": [],
                        "claims": [],
                        "issues": [],
                        "requests": [
                            {
                                "source_id": doc["id"],
                                "pages": [2],
                                "reason": "Inspect page 2 detail",
                            }
                        ],
                    }
                blk = (doc.get("blocks") or [{}])[0]
                return {
                    "records": [
                        {
                            "id": "r1",
                            "subject": "Alpha",
                            "stage": "round2",
                            "fields": {
                                "finding": {
                                    "value": "verified",
                                    "raw_value": "verified",
                                    "unit": None,
                                    "status": "reported",
                                    "nature": "reported",
                                    "context": "round2",
                                    "step_ids": [],
                                    "citations": [
                                        {
                                            "source_id": doc["id"],
                                            "page": blk.get("page", 1),
                                            "block_id": blk.get("id"),
                                            "quote": blk.get("text", "Alpha")[:40],
                                        }
                                    ],
                                }
                            },
                            "steps": [],
                        }
                    ],
                    "claims": [],
                    "issues": [],
                    "requests": [],
                }

        t_mr = deepcopy(plan_a)
        t_mr["documents"][0]["pages"] = [1]
        t_mr["budget"]["max_calls"] = 4
        t_mr["budget"]["max_supplement_rounds"] = 2
        snap_mr = rp.build_scope_snapshot(
            t_mr, basket_ids=[paper_a["id"]], include_si=True
        )
        grant_mr = rp.issue_execute_consent_grant(t_mr, scope_snapshot=snap_mr)
        extra_grant_mr = rp.issue_extra_pages_consent_grant(
            t_mr, scope_snapshot=snap_mr
        )
        res_mr = real_exec(
            t_mr,
            consent=True,
            allow_extra_pages=True,
            extra_pages_grant=extra_grant_mr,
            provider=_TwoRoundProvider(),
            scope_binding=snap_mr,
            consent_grant=grant_mr,
        )
        assert res_mr["status"] == "COMPLETED"
        assert len(multi_calls) == 2
        for req in multi_calls:
            req_dump = json.dumps(req, ensure_ascii=False)
            assert paper_b["id"] not in req_dump
            assert "Paper B" not in req_dump


@pytest.mark.parametrize(
    "actual_val,wrong_val",
    [
        ("245.17", "913.26"),
        ("148.62", "774.09"),
    ],
)
def test_r2_p1_tabular_authority_all_four_layers_and_unseen_values(
    tmp_path: Path, actual_val: str, wrong_val: str
) -> None:
    """3.B: Defense-in-depth across plan edit, execute, verify_result, inspector, revise v2, reopen, and exports."""
    with workbench_app_context(tmp_path) as app:
        ctx = app.lease
        ws = ctx.research
        paper = make_verified_paper(
            ctx.library,
            doi=f"10.5555/r2.tab.{actual_val.replace('.', '_')}",
            title=f"Tabular Authority Study {actual_val}",
        )
        xlsx_bytes = make_r1_xlsx_bytes(
            [
                (
                    "Measurements",
                    [
                        ["Sample", "Overpotential_mV", "Marker"],
                        ["Alpha_Core", float(actual_val), f"MARKER_{actual_val}"],
                    ],
                )
            ]
        )
        att = make_attachment(
            paper,
            suffix=".xlsx",
            role="SOURCE_DATA",
            filename="measurements.xlsx",
            content=xlsx_bytes,
            library=ctx.library,
        )
        pid = paper["id"]
        ws.parse([pid], include_si=True)
        ctx.library.set_selection([pid], mode="replace")
        rp = ResearchPresenter(ctx, app.drafts)
        orig_plan = rp.build_local_plan(
            "Read Measurements B2",
            [pid],
            include_si=True,
            mode="parsed",
            extraction_strategy="direct",
        )
        xlsx_path = Path(att["path"])
        assert (
            build_tabular_cell_index(read_native_xlsx(xlsx_path))["Measurements!B2"][
                "literal_value"
            ]
            == actual_val
        )

        def _execute_and_get_result(
            task_obj: dict, snap_obj: dict, answer: str
        ) -> Path:
            calls: list[dict] = []
            prev = set(ws.workspace.glob("research/runs/**/*.result.json"))
            res = ws.execute(
                task_obj,
                consent=True,
                provider=_recording_provider(calls, answer_value=answer),
                scope_binding=snap_obj,
                consent_grant=rp.issue_execute_consent_grant(
                    task_obj, scope_snapshot=snap_obj
                ),
            )
            assert res["status"] == "COMPLETED"
            assert len(calls) == 1
            created = sorted(
                set(ws.workspace.glob("research/runs/**/*.result.json")) - prev
            )
            assert len(created) == 1
            return created[0]

        # --- Case 1: Original accurate value -> tabular-cell-located, 定位一致, scientific not-verified ---
        t1 = deepcopy(orig_plan)
        t1["objective"] += " case1"
        u1 = rp.apply_plan_edits(
            t1,
            extraction_strategy="direct",
            context_pages=1,
            basket_ids=[pid],
            include_si=True,
            mode="parsed",
        )
        p1 = _execute_and_get_result(u1, deepcopy(rp.confirmed_scope), actual_val)
        r1 = json.loads(p1.read_text("utf-8"))
        cit1 = r1["validation"]["citations"][0]
        assert cit1["reading"] == "tabular-cell-located"
        assert cit1["literal_value"] == actual_val
        assert cit1["scientific_support"] == "not-verified"
        info1 = ws.citation_document(p1, pid, citation=cit1)
        assert info1["ok"] is True
        assert info1["verification_status"] == "verified"
        assert info1["cell_index"]["Measurements!B2"]["literal_value"] == actual_val
        panel1 = build_tabular_inspector_model(info1, citation=cit1)
        assert panel1["locator_badge"] == "定位一致"
        assert panel1["needs_review"] is False
        assert panel1["warning_reasons"] == []
        assert panel1["scientific_support"] == "not-verified"

        # --- Case 2: Model-only wrong value -> tabular-cell-mismatch, 待核对, carries into v2 & exports ---
        t2 = deepcopy(orig_plan)
        t2["objective"] += " case2"
        u2 = rp.apply_plan_edits(
            t2,
            extraction_strategy="direct",
            context_pages=1,
            basket_ids=[pid],
            include_si=True,
            mode="parsed",
        )
        p2 = _execute_and_get_result(u2, deepcopy(rp.confirmed_scope), wrong_val)
        p2_bytes = p2.read_bytes()
        r2 = json.loads(p2_bytes.decode("utf-8"))
        cit2 = r2["validation"]["citations"][0]
        assert cit2["reading"] == "tabular-cell-mismatch"
        assert cit2["literal_value"] == actual_val
        assert cit2["scientific_support"] == "not-verified"
        info2 = ws.citation_document(p2, pid, citation=cit2)
        assert info2["ok"] is False
        assert info2["verification_status"] == "value_mismatch"
        assert info2["cell_index"]["Measurements!B2"]["literal_value"] == actual_val
        panel2 = build_tabular_inspector_model(info2, citation=cit2)
        assert panel2["locator_badge"] == "待核对"
        assert panel2["needs_review"] is True
        assert panel2["warning_reasons"]
        joined_w2 = " ".join(panel2["warning_reasons"])
        assert wrong_val in joined_w2 and actual_val in joined_w2
        assert panel2["cited_literal_value"] == wrong_val
        assert panel2["cell_detail"]["literal_value"] == actual_val

        # Revise Case 2 -> v2 retains mismatch & v1 immutable
        rep2 = deepcopy(r2["response"]["records"][0])
        rep2["fields"]["finding"]["context"] = "Independent reviewer noted mismatch"
        rev2 = ws.revise(
            str(p2),
            {"record_id": "r1"},
            rep2,
            reason="Flag workbook conflict",
            author="Reviewer",
            confirm=False,
            human=True,
        )
        assert p2.read_bytes() == p2_bytes
        v2 = ws.read_result(rev2["result"])
        assert v2["artifact_id"] != r2["artifact_id"]
        assert v2["validation"]["citations"][0]["reading"] == "tabular-cell-mismatch"
        assert v2["validation"]["citations"][0]["literal_value"] == actual_val
        assert v2["validation"]["scientific_support"] == "not-verified"

        # --- Case 3 Layer 1: Forged task JSON cells & notes (actual_val -> wrong_val) REJECTED with 0 calls ---
        t3 = deepcopy(orig_plan)
        t3["objective"] += " case3"
        doc3 = t3["documents"][0]
        xlsx_ts3 = next(
            t for t in doc3["tabular_sources"] if t["source_format"] == "xlsx"
        )
        cell3 = next(
            c
            for c in xlsx_ts3["cells"]
            if c["sheet"] == "Measurements" and c["cell"] == "B2"
        )
        cell3["literal"] = wrong_val
        cell3["literal_value"] = wrong_val
        doc3["notes"] = [n.replace(actual_val, wrong_val) for n in doc3["notes"]]

        with pytest.raises(ValueError):
            rp.apply_plan_edits(
                deepcopy(t3),
                extraction_strategy="direct",
                context_pages=1,
                basket_ids=[pid],
                include_si=True,
                mode="parsed",
            )
        zero_calls: list[dict] = []
        with pytest.raises(ProcessingError):
            ws.execute(
                deepcopy(t3),
                consent=True,
                provider=_recording_provider(zero_calls, answer_value=wrong_val),
            )
        with pytest.raises(ProcessingError, match="tabular_source_content_mismatch"):
            load_source(doc3, ws.workspace, "parsed")
        assert zero_calls == []

        # Also reject note-only tampering (cells untouched, note forged)
        t3_note_only = deepcopy(orig_plan)
        t3_note_only["documents"][0]["notes"] = [
            n.replace(actual_val, wrong_val)
            for n in t3_note_only["documents"][0]["notes"]
        ]
        with pytest.raises(ValueError):
            rp.apply_plan_edits(
                deepcopy(t3_note_only),
                extraction_strategy="direct",
                context_pages=1,
                basket_ids=[pid],
                include_si=True,
                mode="parsed",
            )
        with pytest.raises(ProcessingError, match="tabular_note_content_mismatch"):
            load_source(t3_note_only["documents"][0], ws.workspace, "parsed")

        # --- Case 3 Layers 2, 3, 4: Pre-crafted legacy flawed result (sealed pre-fix with forged cell_index=wrong_val) ---
        clean_src = load_source(orig_plan["documents"][0], ws.workspace, "parsed")
        clean_pkg, _ = build_package(orig_plan, [clean_src])
        forged_pkg = deepcopy(clean_pkg)
        forged_ts = next(
            t
            for t in forged_pkg["documents"][0]["tabular_sources"]
            if t["source_format"] == "xlsx"
        )
        forged_ts["cell_index"]["Measurements!B2"]["literal"] = wrong_val
        forged_ts["cell_index"]["Measurements!B2"]["literal_value"] = wrong_val
        forged_pkg["documents"][0]["notes"] = [
            n.replace(actual_val, wrong_val)
            for n in forged_pkg["documents"][0]["notes"]
        ]
        forged_resp = {
            "records": [
                {
                    "id": "r1",
                    "subject": "Alpha_Core",
                    "stage": "measurement",
                    "fields": {
                        "finding": {
                            "value": f"{wrong_val} mV",
                            "raw_value": wrong_val,
                            "unit": "mV",
                            "status": "normalized",
                            "nature": "reported",
                            "context": "Measurements B2",
                            "step_ids": [],
                            "citations": [
                                {
                                    "source_id": pid,
                                    "page": 1,
                                    "block_id": None,
                                    "quote": f"{xlsx_path.name}!Measurements!B2={wrong_val}",
                                }
                            ],
                        }
                    },
                    "steps": [],
                }
            ],
            "claims": [],
            "issues": [],
            "requests": [],
        }

        # Layer 2a: Direct check_response / make_result on forged package MUST still check live disk -> tabular-cell-mismatch!
        live_checked = check_response(forged_resp, orig_plan, forged_pkg)
        assert live_checked["citations"][0]["reading"] == "tabular-cell-mismatch"
        assert live_checked["citations"][0]["literal_value"] == actual_val
        assert live_checked["record_states"]["r1"] == "review_required"

        fresh_from_forged = make_result(
            orig_plan, forged_pkg, {"provider": "offline-test"}, forged_resp
        )
        assert (
            fresh_from_forged["validation"]["citations"][0]["reading"]
            == "tabular-cell-mismatch"
        )
        assert (
            fresh_from_forged["validation"]["citations"][0]["literal_value"]
            == actual_val
        )

        # Layer 2b: Simulate a historical result sealed BEFORE our fix (stored validation used forged cell_index)
        stored_only_val = check_response(
            forged_resp, orig_plan, forged_pkg, authoritative_disk=False
        )
        assert stored_only_val["citations"][0]["reading"] == "tabular-cell-located"
        assert stored_only_val["citations"][0]["literal_value"] == wrong_val
        flawed_v1 = seal_result(
            {
                "schema": RESULT_SCHEMA,
                "task": deepcopy(t3),
                "package": forged_pkg,
                "provider": {"provider": "pre-fix-legacy"},
                "response": forged_resp,
                "comparison": False,
                "history": [],
                "validation": stored_only_val,
            }
        )
        flawed_path = (
            ws.workspace / "research" / "runs" / "legacy_flawed" / f"{pid}.result.json"
        )
        write_json(flawed_path, flawed_v1)
        flawed_v1_bytes = flawed_path.read_bytes()

        # verify_result(verify_disk=True) & verify_tabular_sources_on_disk fail closed on the flawed result
        disk_rep = verify_tabular_sources_on_disk(flawed_v1)
        assert disk_rep["ok"] is False
        assert disk_rep["state"] == "review_required"
        assert any(a["status"] == "value_mismatch" for a in disk_rep["attachments"])
        assert any(
            c["reading"] == "tabular-cell-mismatch" for c in disk_rep["citations"]
        )
        with pytest.raises(ProcessingError, match="tabular_source_verification_failed"):
            verify_result(flawed_v1, verify_disk=True)

        # Layer 3: citation_document & build_tabular_inspector_model catch the pre-fix flawed result!
        flawed_cit = flawed_v1["validation"]["citations"][0]
        flawed_info = ws.citation_document(str(flawed_path), pid, citation=flawed_cit)
        assert flawed_info["verification_status"] == "value_mismatch"
        assert flawed_info["ok"] is False
        assert (
            flawed_info["cell_index"]["Measurements!B2"]["literal_value"] == actual_val
        )
        flawed_panel = build_tabular_inspector_model(flawed_info, citation=flawed_cit)
        assert flawed_panel["locator_badge"] == "待核对"
        assert flawed_panel["needs_review"] is True
        assert flawed_panel["warning_reasons"]
        assert flawed_panel["cited_literal_value"] == wrong_val
        assert flawed_panel["cell_detail"]["literal_value"] == actual_val
        assert flawed_panel["scientific_support"] == "not-verified"

        # Layer 4: Revising the legacy flawed v1 creates v2 with LIVE re-verified tabular-cell-mismatch (v1 immutable!)
        rev_rep = deepcopy(flawed_v1["response"]["records"][0])
        rev_rep["fields"]["finding"]["context"] = "Audited against original workbook"
        rev_out = ws.revise(
            str(flawed_path),
            {"record_id": "r1"},
            rev_rep,
            reason="Verify legacy flawed tabular citation",
            author="Auditor",
            confirm=False,
            human=True,
        )
        assert flawed_path.read_bytes() == flawed_v1_bytes, (
            "v1 bytes must stay immutable"
        )
        v2_flawed = ws.read_result(rev_out["result"])
        assert v2_flawed["artifact_id"] != flawed_v1["artifact_id"]
        assert (
            v2_flawed["validation"]["citations"][0]["reading"]
            == "tabular-cell-mismatch"
        )
        assert v2_flawed["validation"]["citations"][0]["literal_value"] == actual_val
        assert v2_flawed["validation"]["record_states"]["r1"] == "review_required"
        assert v2_flawed["validation"]["scientific_support"] == "not-verified"

        # Export v2 AND legacy flawed v1: both flag mismatch & real workbook value while keeping raw answer & valid ZIP
        exp_v2 = ws.export([rev_out["result"]], name=f"复核-{actual_val}")
        assert exp_v2["warnings"], "Export must warn about tabular mismatch"
        with zipfile.ZipFile(exp_v2["native_bundle"]) as zf:
            assert zf.testzip() is None
            assert any(
                zf.read(n) == Path(rev_out["result"]).read_bytes()
                for n in zf.namelist()
                if n.endswith("result.json")
            )
            assert any(n.endswith("history.json") for n in zf.namelist())
        exp_dir = Path(exp_v2["directory"])
        md_text = (exp_dir / "report.md").read_text(encoding="utf-8-sig")
        csv_text = (exp_dir / "table.csv").read_text(encoding="utf-8-sig")
        jsonl_text = (exp_dir / "records.jsonl").read_text(encoding="utf-8-sig")
        assert (
            wrong_val in md_text
            and actual_val in md_text
            and "tabular-cell-mismatch" in md_text
        )
        assert (
            wrong_val in csv_text
            and actual_val in csv_text
            and "tabular-cell-mismatch" in csv_text
        )
        assert (
            wrong_val in jsonl_text
            and actual_val in jsonl_text
            and "tabular-cell-mismatch" in jsonl_text
        )

        # Direct export of untouched legacy flawed v1 ALSO downgrades export-view reading to tabular-cell-mismatch
        exp_v1_dir = tmp_path / f"direct_export_v1_{actual_val.replace('.', '_')}"
        export_results([flawed_v1], flawed_v1["task"], exp_v1_dir)
        v1_md = (exp_v1_dir / "report.md").read_text(encoding="utf-8-sig")
        assert "tabular-cell-mismatch" in v1_md
        assert "tabular-cell-located" not in v1_md
        assert actual_val in v1_md
        assert flawed_path.read_bytes() == flawed_v1_bytes

        # Reopen in a brand-new WorkbenchResearch instance (simulating restart)
        reopened_ws = WorkbenchResearch(
            LibraryService(ctx.library.root), tmp_path / "ws"
        )
        try:
            reopened_v2 = reopened_ws.read_result(rev_out["result"])
            assert (
                reopened_v2["validation"]["citations"][0]["reading"]
                == "tabular-cell-mismatch"
            )
            assert (
                reopened_v2["validation"]["citations"][0]["literal_value"] == actual_val
            )
            reopened_info = reopened_ws.citation_document(
                rev_out["result"],
                pid,
                citation=reopened_v2["validation"]["citations"][0],
            )
            assert reopened_info["verification_status"] == "value_mismatch"
            assert (
                reopened_info["cell_index"]["Measurements!B2"]["literal_value"]
                == actual_val
            )
        finally:
            reopened_ws.close()


def test_r2_pre_s2_3a4e79e_historical_compatibility_preserved(tmp_path: Path) -> None:
    """3.B: Pre-S2 3a4e79e notes-only tabular result remains readable, revisable, and exportable untouched."""
    lib = LibraryService(tmp_path / "lib")
    fx = build_r1_paper_pair(tmp_path / "fx", library=lib, include_excluded=False)
    paper_a = fx["paper_a"]["row"]
    att_xlsx = fx["paper_a"]["attachments"]["xlsx"]
    xlsx_name = Path(att_xlsx["path"]).name

    ws = WorkbenchResearch(lib, tmp_path / "ws")
    try:
        assert ws.parse([paper_a["id"]], include_si=False)["status"] == "COMPLETED"
        task = ws.local_plan("Read B2", [paper_a["id"]], include_si=True, mode="parsed")
        doc = next(d for d in task["documents"] if d["id"] == paper_a["id"])
        doc_legacy = {
            k: v
            for k, v in doc.items()
            if k not in {"tabular_sources", "table_notices"}
        }
        doc_legacy["notes"] = [
            n
            for n in (doc.get("notes") or [])
            if xlsx_name in n and n.startswith("Tabular SI coordinate evidence")
        ]
        legacy_task = {**deepcopy(task), "documents": [doc_legacy]}
        legacy_task["id"] = digest({k: v for k, v in legacy_task.items() if k != "id"})

        pkg, _ = build_package(
            legacy_task, [load_source(doc_legacy, ws.workspace, "parsed")]
        )
        for d in pkg["documents"]:
            d.pop("tabular_sources", None)
            d.pop("table_notices", None)

        quote = f"{xlsx_name}!Measurements!B2=245.17"
        resp = {
            "records": [
                {
                    "id": "r_3a",
                    "subject": "Alpha_Core",
                    "stage": "measurement",
                    "fields": {
                        "finding": {
                            "value": "245.17 mV",
                            "raw_value": "245.17",
                            "unit": "mV",
                            "status": "normalized",
                            "nature": "reported",
                            "context": "pre-S2 3a4e79e",
                            "step_ids": [],
                            "citations": [
                                {
                                    "source_id": doc_legacy["id"],
                                    "page": 1,
                                    "block_id": None,
                                    "quote": quote,
                                }
                            ],
                        }
                    },
                    "steps": [],
                }
            ],
            "claims": [],
            "issues": [],
            "requests": [],
        }
        modern = make_result(legacy_task, pkg, {"provider": "offline"}, resp)
        mc = modern["validation"]["citations"][0]
        legacy_res = seal_result(
            {
                "schema": RESULT_SCHEMA,
                "task": legacy_task,
                "package": pkg,
                "provider": {"provider": "offline"},
                "response": resp,
                "comparison": False,
                "history": [],
                "validation": {
                    "record_states": {"r_3a": "review_required"},
                    "citations": [
                        {
                            "source_id": mc["source_id"],
                            "block_id": None,
                            "page": 1,
                            "quote": quote,
                            "source_artifact_id": mc["source_artifact_id"],
                            "parsed_artifact_id": mc["parsed_artifact_id"],
                            "pdf_sha256": mc["pdf_sha256"],
                            "bbox": None,
                            "reading": "page-unverified",
                            "support": "not-verified",
                        }
                    ],
                    "scientific_support": "not-verified",
                    "absence_scope": "supplied_material_only",
                },
            }
        )
        legacy_path = ws.workspace / "research" / "runs" / "legacy_3a" / "r.result.json"
        write_json(legacy_path, legacy_res)
        before_bytes = legacy_path.read_bytes()

        verify_result(legacy_res)
        loaded = ws.read_result(str(legacy_path))
        assert loaded["artifact_id"] == legacy_res["artifact_id"]
        rev = ws.revise(
            str(legacy_path),
            {"record_id": "r_3a"},
            deepcopy(resp["records"][0]),
            reason="Confirm pre-S2 compatibility",
            author="Reviewer",
            confirm=False,
            human=True,
        )
        assert Path(rev["result"]).is_file()
        assert legacy_path.read_bytes() == before_bytes
    finally:
        ws.close()
