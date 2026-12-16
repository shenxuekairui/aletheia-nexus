"""Pure unit tests for LibraryPresenter query parsing, grouping, and table rows."""

from __future__ import annotations

import pytest
from an_testkit.pdf import write_pdf
from an_testkit.workbench import wait_job, workbench_app_context

from aletheia_nexus.workbench.web.presenters.library_presenter import (
    LibraryPresenter,
    marked_library_ids,
)


def test_query_param_roundtrip():
    params = LibraryPresenter.parse_query_params(
        {
            "q": "entropy",
            "folder": "alloys/hea",
            "tag": "DFT,XRD",
            "tag_mode": "or",
            "collection": "核心",
            "parsed": "PARSED",
            "untranslated": "1",
            "view": "默认视图",
            "source_view": "1",
        }
    )
    assert params["query"] == "entropy"
    assert params["folder"] == "alloys/hea"
    assert params["tags"] == ["DFT", "XRD"]
    assert params["tag_mode"] == "OR"
    assert params["collection"] == "核心"
    assert params["parsed"] == "PARSED"
    assert params["untranslated"] is True
    assert params["view"] == "默认视图"
    assert params["source_view"] is True

    qs = LibraryPresenter.serialize_query_params(
        params, view=params["view"], source_view=params["source_view"]
    )
    assert "q=entropy" in qs
    assert "tag=DFT" in qs and "tag=XRD" in qs
    assert "tag_mode=OR" in qs
    assert "source_view=1" in qs


def test_folder_tree_includes_parent_categories_with_descendant_counts(tmp_path):
    with workbench_app_context(tmp_path) as app_ctx:
        tree = LibraryPresenter(app_ctx.lease).filter_tree(
            [
                {"folder": "催化/电还原/论文甲"},
                {"folder": "催化/电还原/论文乙"},
                {"folder": "催化/电还原"},
                {"folder": "催化/电还原旁支/论文丙"},
                {"folder": "光谱/论文丁"},
                {"folder": ""},
            ]
        )
    assert tree["all_count"] == 6
    assert [(node["value"], node["count"]) for node in tree["folders"]] == [
        ("", 1),
        ("催化", 4),
        ("光谱", 1),
    ]
    catalysis = tree["folders"][1]
    assert [(node["name"], node["count"]) for node in catalysis["children"]] == [
        ("电还原", 3),
        ("电还原旁支", 1),
    ]
    reduction = catalysis["children"][0]
    assert reduction["value"] == "催化/电还原"
    assert [node["value"] for node in reduction["children"]] == [
        "催化/电还原/论文乙",
        "催化/电还原/论文甲",
    ]


def test_parent_folder_filter_includes_descendants_without_prefix_siblings(tmp_path):
    with workbench_app_context(tmp_path) as app_ctx:
        for name, folder in (
            ("Reduction", "催化/电还原/论文甲"),
            ("Other", "催化/电还原旁支/论文乙"),
        ):
            pdf = tmp_path / f"{name}.pdf"
            write_pdf(pdf, title=name)
            app_ctx.lease.library.import_pdf(pdf, title=name, folder=folder)
        presenter = LibraryPresenter(app_ctx.lease)
        result = presenter.query({"folder": "催化/电还原"})
        assert result["counts"]["matched_sources"] == 1
        assert result["matched_rows"][0]["title_original"] == "Reduction"
        assert presenter.query({"folder": "催化"})["counts"]["matched_sources"] == 2


def test_folder_tree_normalizes_slashes_and_whitespace(tmp_path):
    with workbench_app_context(tmp_path) as app_ctx:
        tree = LibraryPresenter(app_ctx.lease).filter_tree(
            [
                {"folder": "/催化//电还原/"},
                {"folder": "\\催化\\电还原\\论文甲"},
                {"folder": "   "},
            ]
        )
    assert tree["all_count"] == 3
    assert [(node["value"], node["count"]) for node in tree["folders"]] == [
        ("", 1),
        ("催化", 2),
    ]
    catalysis = tree["folders"][1]
    assert [(node["name"], node["count"]) for node in catalysis["children"]] == [
        ("电还原", 2),
    ]
    reduction = catalysis["children"][0]
    assert [node["value"] for node in reduction["children"]] == ["催化/电还原/论文甲"]


def test_marked_library_ids_rejects_client_spoofed_ids():
    visible = [{"id": "d1", "member_ids": ["d1", "d2"]}]
    assert marked_library_ids([{"id": "d1"}], visible) == ["d1", "d2"]
    with pytest.raises(ValueError):
        marked_library_ids([], visible)
    with pytest.raises(ValueError):
        marked_library_ids([{"id": "forged-id"}], visible)


def test_library_presenter_query_and_six_dim_badges(tmp_path):
    p1 = tmp_path / "a.pdf"
    write_pdf(p1)

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        item = ctx.library.import_pdf(
            p1,
            title="High Entropy Catalyst",
            doi="10.1000/hea.1",
            tags=["HEA", "DFT"],
        )
        ctx.library.update_metadata(item["id"], year=2025, journal="Nat. Catal.")
        ctx.library.save_collection("催化", [item["id"]])

        presenter = LibraryPresenter(app_ctx.lease)
        res = presenter.query({"query": "", "folder": None, "tags": []})
        assert res["counts"]["matched_papers"] == 1
        row = res["grid_rows"][0]
        assert row["source_badge"]["text"] == "正文 · 本地声明身份"
        assert row["si_badge"]["text"] == "SI · 未请求"
        assert row["parse_badge"]["text"] == "解析 · 未解析"
        assert row["source_badge"]["tone"] == "neutral"
        assert res["tree"]["collections"] == [{"name": "催化", "count": 1}]

        from aletheia_nexus.workbench.web.presenters.library_presenter import (
            library_table_row,
        )

        verified_row = library_table_row(
            {
                **item,
                "integrity": "verified",
                "identity_basis": "acquisition_verified",
                "parse_status": "PARSED",
                "si_count": 2,
            },
            "Verified Alloy",
        )
        assert verified_row["source_badge"]["tone"] == "source"
        assert verified_row["si_badge"]["tone"] == "supplement"
        assert verified_row["parse_badge"]["tone"] == "parse"
        assert (
            len(
                {
                    verified_row["source_badge"]["tone"],
                    verified_row["si_badge"]["tone"],
                    verified_row["parse_badge"]["tone"],
                }
            )
            == 3
        )


def test_selection_column_locked_and_view_title_modes():
    from aletheia_nexus.workbench.web.components.ag_table import (
        SELECTION_COLUMN,
        metadata_column_state,
    )
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        COLUMNS,
        build_library_columns,
        view_title,
    )

    cols = build_library_columns(["title_original", "title_zh", "tags"])
    controls = [c for c in cols if c.get("checkboxSelection")]
    assert len(controls) == 1
    assert controls[0]["colId"] == SELECTION_COLUMN
    assert controls[0]["headerName"] == ""
    assert controls[0]["lockVisible"] is True
    assert controls[0]["headerCheckboxSelectionCurrentPageOnly"] is True

    saved = [
        {"colId": SELECTION_COLUMN, "hide": True},
        {"colId": "title_original", "width": 321},
    ]
    assert metadata_column_state(saved, set(COLUMNS)) == [
        {"colId": "title_original", "width": 321}
    ]

    row = {"title_original": "Orig", "title_zh": "中文", "custom_name": "短名"}
    assert view_title(row, {"title_mode": "bilingual"}) == "中文\nOrig"
    assert view_title(row, {"title_mode": "custom"}) == "短名"
    assert view_title(row, {"title_mode": "zh"}) == "中文"
    assert view_title(row, {"title_mode": "original"}) == "Orig"


def test_paper_query_param_locate_and_cross_page_merged_untranslated_candidates(
    tmp_path,
):
    params = LibraryPresenter.parse_query_params({"paper": "paper_abc", "q": "test"})
    assert params["paper"] == "paper_abc"
    qs = LibraryPresenter.serialize_query_params(params, paper=params["paper"])
    assert "paper=paper_abc" in qs

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        from aletheia_nexus.workbench.web.presenters.translation_presenter import (
            TranslationPresenter,
        )

        # 6 real PDFs: Chinese original, manual confirmed, machine translated,
        # plus 3 untranslated across 2 folders.
        expected_needing: list[str] = []
        for idx in range(6):
            p = tmp_path / f"paper_{idx}.pdf"
            write_pdf(p, width=200 + idx, height=300)
            if idx == 0:
                item = ctx.library.import_pdf(
                    p, title="中文原题无需翻译", folder="催化"
                )
            elif idx == 1:
                item = ctx.library.import_pdf(
                    p, title="Manual English Protected", folder="催化"
                )
                ctx.translation.edit(item["id"], "Manual-EN", confirmed=True)
            elif idx == 2:
                item = ctx.library.import_pdf(
                    p, title="Already Translated Study", folder="催化"
                )
                ctx.library.update_metadata(
                    item["id"],
                    title_zh="已有机器译名研究",
                    translation={"source": "model", "confirmed": False},
                )
            else:
                folder = "催化" if idx == 3 else "电化学"
                item = ctx.library.import_pdf(
                    p, title=f"Untranslated Catalyst {idx}", folder=folder
                )
                expected_needing.append(item["id"])

        presenter = LibraryPresenter(app_ctx.lease)
        res = presenter.query({})
        cand = res["untranslated_candidates"]
        assert cand["paper_count"] == 3
        assert cand["source_count"] == 3
        assert set(cand["member_ids"]) == set(expected_needing)

        # Candidate set matches TranslationPresenter default estimate 1:1
        tp = TranslationPresenter(app_ctx.lease)
        est = tp.estimate_batch(cand["member_ids"])
        assert set(est["eligible_ids"]) == set(expected_needing)

        # Locate paper in current filter, filtered-out, and missing
        target_id = expected_needing[-1]
        loc_hit = presenter.locate_paper_in_result(target_id, res)
        assert loc_hit["found"] is True and loc_hit["in_current_filter"] is True

        filtered_res = presenter.query({"folder": "催化"})
        loc_hidden = presenter.locate_paper_in_result(target_id, filtered_res)
        assert loc_hidden["found"] is True and loc_hidden["in_current_filter"] is False

        loc_missing = presenter.locate_paper_in_result("paper_nonexistent", res)
        assert loc_missing["found"] is False

    # Cross-page (>50) AG Grid locate check via 55-entry in-memory visible_groups
    paged_result = {
        "visible_groups": [
            {
                "id": f"p_{i}",
                "catalog_key": f"cat_{i}",
                "member_ids": [f"p_{i}"],
                "all_member_ids": [f"p_{i}"],
            }
            for i in range(55)
        ],
        "grid_rows": [
            {"id": f"p_{i}", "_view_row_key": f'["cat_{i}",["p_{i}"]]'}
            for i in range(55)
        ],
        "all_rows": [
            {"id": f"p_{i}", "title_original": f"Paper {i}", "title_zh": ""}
            for i in range(55)
        ],
    }
    loc_page2 = LibraryPresenter.locate_paper_in_result("p_54", paged_result)
    assert loc_page2["found"] is True and loc_page2["in_current_filter"] is True
    assert loc_page2["group_index"] >= 50  # On page 2!

    # Merged catalog group with 2 sources (1 needing translation, 1 already translated)
    merged_groups = [
        {
            "id": "s1",
            "catalog_key": "catalog_merged_1",
            "member_ids": ["s1", "s2"],
            "matched_variants": [
                {"id": "s1", "title_original": "Catalyst A", "title_zh": ""},
                {
                    "id": "s2",
                    "title_original": "Catalyst A",
                    "title_zh": "催化剂甲",
                    "translation": {"source": "model", "confirmed": False},
                },
            ],
        },
        {
            "id": "s3",
            "catalog_key": "catalog_merged_2",
            "member_ids": ["s3", "s4"],
            "matched_variants": [
                {"id": "s3", "title_original": "Catalyst B", "title_zh": ""},
                {"id": "s4", "title_original": "Catalyst B", "title_zh": ""},
            ],
        },
    ]
    merged_cand = LibraryPresenter.untranslated_candidates(merged_groups)
    assert merged_cand["paper_count"] == 2
    assert merged_cand["source_count"] == 3
    assert merged_cand["member_ids"] == ["s1", "s3", "s4"]


def test_locate_paper_distinguishes_filtered_out_sibling_and_mixed_group_candidates():
    # Merged group where s1 matched current filter (member_ids=["s1"]),
    # while sibling s2 was excluded by active filter (only in all_member_ids).
    result = {
        "visible_groups": [
            {
                "id": "s1",
                "catalog_key": "cat_1",
                "member_ids": ["s1"],
                "all_member_ids": ["s1", "s2"],
                "matched_variants": [
                    {"id": "s1", "title_original": "Catalyst A", "title_zh": ""},
                ],
            }
        ],
        "grid_rows": [{"id": "s1", "_view_row_key": '["cat_1",["s1"]]'}],
        "all_rows": [
            {"id": "s1", "title_original": "Catalyst A", "title_zh": ""},
            {
                "id": "s2",
                "title_original": "Catalyst A",
                "title_zh": "人工译名",
                "translation": {"source": "manual", "confirmed": True},
            },
        ],
    }

    loc_s1 = LibraryPresenter.locate_paper_in_result("s1", result)
    assert loc_s1["found"] is True and loc_s1["in_current_filter"] is True

    # s2 is in same catalog group as s1, but filtered out -> MUST report in_current_filter=False
    loc_s2 = LibraryPresenter.locate_paper_in_result("s2", result)
    assert loc_s2["found"] is True
    assert loc_s2["in_current_filter"] is False
    assert loc_s2["same_group_visible"] is True

    # Mixed group with s1 (untranslated) + s2 (manual) both in current filter:
    # candidate set must contain ONLY s1 so dialog never drags s2 into scope
    mixed_groups = [
        {
            "id": "s1",
            "catalog_key": "cat_1",
            "member_ids": ["s1", "s2"],
            "all_member_ids": ["s1", "s2"],
            "matched_variants": [
                {"id": "s1", "title_original": "Catalyst A", "title_zh": ""},
                {
                    "id": "s2",
                    "title_original": "Catalyst A",
                    "title_zh": "人工译名",
                    "translation": {"source": "manual", "confirmed": True},
                },
            ],
        }
    ]
    cand = LibraryPresenter.untranslated_candidates(mixed_groups)
    assert cand["paper_count"] == 1
    assert cand["source_count"] == 1
    assert cand["member_ids"] == ["s1"]


def test_scoped_untranslated_selection_preserved_across_reopen_and_cleared_on_uncheck():
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        resolve_selected_member_ids,
        resolve_selected_rows,
    )

    visible_groups = [
        {
            "id": "s1",
            "catalog_key": "cat_mixed",
            "member_ids": ["s1", "s2"],
            "all_member_ids": ["s1", "s2"],
            "is_catalog_group": True,
            "matched_variants": [
                {"id": "s1", "title_original": "Catalyst A", "title_zh": ""},
                {
                    "id": "s2",
                    "title_original": "Catalyst A",
                    "title_zh": "人工译名",
                    "translation": {"source": "manual", "confirmed": True},
                },
            ],
        },
        {
            "id": "s3",
            "catalog_key": "cat_plain",
            "member_ids": ["s3", "s4"],
            "all_member_ids": ["s3", "s4"],
            "is_catalog_group": True,
            "matched_variants": [
                {
                    "id": "s3",
                    "title_original": "Catalyst B",
                    "title_zh": "机器译名",
                    "translation": {"source": "model", "confirmed": False},
                },
                {
                    "id": "s4",
                    "title_original": "Catalyst B",
                    "title_zh": "人工译名二",
                    "translation": {"source": "manual", "confirmed": True},
                },
            ],
        },
    ]

    cand = LibraryPresenter.untranslated_candidates(visible_groups)
    assert cand["paper_count"] == 1
    assert cand["source_count"] == 1
    assert cand["member_ids"] == ["s1"]
    row_key = cand["row_keys"][0]
    assert cand["member_ids_by_row_key"] == {row_key: ["s1"]}

    selected_rows = [{"id": "s1", "_view_row_key": row_key, "member_ids": ["s1", "s2"]}]
    # Reopening from selection dock keeps exact narrowed scope ["s1"], excluding manual sibling "s2"
    assert resolve_selected_member_ids(
        selected_rows,
        visible_groups,
        scoped_member_ids_by_row_key=cand["member_ids_by_row_key"],
    ) == ["s1"]
    narrowed_rows = resolve_selected_rows(
        selected_rows,
        visible_groups,
        scoped_member_ids_by_row_key=cand["member_ids_by_row_key"],
    )
    assert narrowed_rows[0]["member_ids"] == ["s1"]
    assert narrowed_rows[0]["is_catalog_group"] is False

    # Adding another manually checked row resolves row 1 narrowly and row 2 at full group scope
    combined = selected_rows + [{"id": "s3", "member_ids": ["s3", "s4"]}]
    assert resolve_selected_member_ids(
        combined,
        visible_groups,
        scoped_member_ids_by_row_key=cand["member_ids_by_row_key"],
    ) == ["s1", "s3", "s4"]

    # Once row 1's scope is cleared (e.g. unchecked and manually re-checked), full group applies
    assert resolve_selected_member_ids(
        selected_rows, visible_groups, scoped_member_ids_by_row_key={}
    ) == ["s1", "s2"]


def test_prune_scoped_selection_for_current_page_preserves_other_pages():
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        prune_scoped_selection_for_keys,
        resolve_selected_member_ids,
    )

    page1_key = '["cat_p1",["s1","s2"]]'
    page2_key = '["cat_p2",["s51"]]'
    scoped = {page1_key: ["s1"], page2_key: ["s51"]}

    # Selecting all on page 2 only clears page 2's keys; page 1's narrowed scope stays intact
    after_p2 = prune_scoped_selection_for_keys(scoped, [page2_key])
    assert after_p2 == {page1_key: ["s1"]}

    visible_groups = [
        {"id": "s1", "catalog_key": "cat_p1", "member_ids": ["s1", "s2"]},
        {"id": "s51", "catalog_key": "cat_p2", "member_ids": ["s51"]},
    ]
    selected_rows = [
        {"id": "s1", "_view_row_key": page1_key},
        {"id": "s51", "_view_row_key": page2_key},
    ]
    assert resolve_selected_member_ids(
        selected_rows, visible_groups, scoped_member_ids_by_row_key=after_p2
    ) == ["s1", "s51"]

    # Selecting all on page 1 clears page 1's key while preserving page 2's key
    after_p1 = prune_scoped_selection_for_keys(scoped, [page1_key])
    assert after_p1 == {page2_key: ["s51"]}


def test_library_presenter_si_reconciliation_semantics_and_missing_jobs_guard(tmp_path):
    import json
    from types import SimpleNamespace

    from aletheia_nexus.workbench.supplement_inventory import (
        candidate_id,
        reconcile_delivery,
        reconcile_inventory,
        record_source,
    )
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        reconcile_paper_si_status,
    )

    def _build_inv(
        doi, *, candidate_statuses=(), discovery_status="DISCOVERED", route_errors=()
    ):
        sources = []
        items = []
        deliveries = []
        for idx, st in enumerate(candidate_statuses):
            cand = {"role": "SUPPLEMENT", "url": f"https://example.org/si_{idx}.pdf"}
            items.append(cand)
            if st is not None:
                deliveries.append(
                    {
                        "candidate_id": candidate_id(cand),
                        "status": st,
                        "sha256": f"{idx}" * 64 if st in {"SAVED", "REUSED"} else None,
                    }
                )
        record_source(
            sources,
            "publisher:html",
            "publisher_html",
            {"status": discovery_status, "errors": list(route_errors), "manifests": []},
            items=items,
        )
        inv = reconcile_inventory(doi, sources, items)
        return reconcile_delivery(inv, deliveries=deliveries)

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p_unreq = tmp_path / "unreq.pdf"
        p_checked_empty = tmp_path / "checked_empty.pdf"
        p_delivered = tmp_path / "delivered.pdf"
        p_partial = tmp_path / "partial.pdf"
        p_failed = tmp_path / "failed.pdf"
        for idx, p in enumerate(
            (p_unreq, p_checked_empty, p_delivered, p_partial, p_failed)
        ):
            write_pdf(p, width=210 + idx, height=297)

        r_unreq = ctx.library.import_pdf(
            p_unreq, title="Unrequested SI", doi="10.1000/si-unreq"
        )
        r_checked = ctx.library.import_pdf(
            p_checked_empty, title="Checked Empty SI", doi="10.1000/si-empty"
        )
        r_deliv = ctx.library.import_pdf(
            p_delivered, title="Delivered SI", doi="10.1000/si-deliv"
        )
        r_part = ctx.library.import_pdf(
            p_partial, title="Partial SI", doi="10.1000/si-partial"
        )
        r_fail = ctx.library.import_pdf(
            p_failed, title="Failed SI", doi="10.1000/si-fail"
        )

        # Write .si-inventory.json sidecars for checked-empty, delivered, partial, failed
        for row, inv in (
            (r_checked, _build_inv("10.1000/si-empty", discovery_status="NOT_FOUND")),
            (
                r_deliv,
                _build_inv("10.1000/si-deliv", candidate_statuses=("SAVED", "REUSED")),
            ),
            (
                r_part,
                _build_inv(
                    "10.1000/si-partial", candidate_statuses=("SAVED", "FAILED")
                ),
            ),
            (
                r_fail,
                _build_inv(
                    "10.1000/si-fail",
                    discovery_status="FAILED",
                    route_errors=[{"code": "NETWORK_ERROR"}],
                ),
            ),
        ):
            pdf = Path_from_row(row["pdf_path"])
            inv_dir = pdf.parent / "SI" / "json"
            inv_dir.mkdir(parents=True, exist_ok=True)
            (inv_dir / f"{pdf.stem}.si-inventory.json").write_text(
                json.dumps(inv, ensure_ascii=False), encoding="utf-8"
            )

        # Register local SI files for delivered (2) and partial (1)
        si_a = tmp_path / "si_a.pdf"
        si_b = tmp_path / "si_b.pdf"
        si_c = tmp_path / "si_c.pdf"
        for idx, sp in enumerate((si_a, si_b, si_c)):
            write_pdf(sp, width=100 + idx, height=100)
        ctx.library.import_attachment(r_deliv["id"], si_a, role="SUPPLEMENT")
        ctx.library.import_attachment(r_deliv["id"], si_b, role="SUPPLEMENT")
        ctx.library.import_attachment(r_part["id"], si_c, role="SUPPLEMENT")

        presenter = LibraryPresenter(app_ctx.lease)
        res = presenter.query({})
        by_doi = {row["doi"]: row for row in res["grid_rows"]}
        assert by_doi["10.1000/si-unreq"]["si_badge"]["text"] == "SI · 未请求"
        assert by_doi["10.1000/si-empty"]["si_badge"]["text"] == "SI · 已查路线未见"
        assert by_doi["10.1000/si-deliv"]["si_badge"]["text"] == "SI · 已交付 2 份"
        assert (
            by_doi["10.1000/si-partial"]["si_badge"]["text"] == "SI · 部分交付 (1 份)"
        )
        assert by_doi["10.1000/si-fail"]["si_badge"]["text"] == "SI · 获取失败"

        det_deliv = presenter.paper_details(r_deliv["id"])
        assert det_deliv["si_spec"].code == "MAIN_LINKED"
        assert det_deliv["si_inventory"] is not None
        assert det_deliv["si_inventory_summary"]["unique_delivered_files"] == 2
        assert "MATCHED ≠ 整篇已穷尽" in det_deliv["si_completeness_notice"]

        # With incomplete source discovery every selected identity must still be
        # accounted for, including in the presence of a valid but unrelated file.
        inv = _build_inv("10.1000/si-deliv", candidate_statuses=("SAVED", "REUSED"))
        inv["discovery"] = {
            "status": "INCOMPLETE",
            "issues": [{"source": "publisher:html", "reason": "SOURCE_ERRORS"}],
        }
        pdf = Path_from_row(r_deliv["pdf_path"])
        (pdf.parent / "SI" / "json" / f"{pdf.stem}.si-inventory.json").write_text(
            json.dumps(inv), encoding="utf-8"
        )
        selected = [
            {
                "role": "SUPPLEMENT",
                "sha256": str(i) * 64,
                "integrity_status": "VERIFIED",
                "exists": True,
                "source_status": "PRESENT",
                "valid": True,
            }
            for i in range(2)
        ]
        checked_row = {**r_deliv, "si_count": 2, "attachments": selected}
        verified = reconcile_paper_si_status(checked_row)
        assert (
            verified["code"] == "MAIN_LINKED"
            and "来源未核完" in verified["custom_label"]
        )
        selected[-1]["sha256"] = "f" * 64
        assert reconcile_paper_si_status(checked_row)["code"] == "PARTIAL"
        selected[0]["integrity_status"] = "CORRUPT_FILE"
        assert reconcile_paper_si_status(checked_row)["code"] == "NEEDS_REVIEW"

        # Job-receipt reconciliation for waiting human, paused, running, queued & multi-paper isolation
        wait_res = reconcile_paper_si_status(
            {"id": r_unreq["id"], "doi": "10.1000/si-unreq", "si_count": 0},
            jobs=[
                {
                    "id": "job-wait",
                    "kind": "si_acquisition",
                    "status": "INTERACTION_REQUIRED",
                    "interaction": {"paper": {"doi": "10.1000/si-unreq"}},
                }
            ],
        )
        assert wait_res["code"] == "INTERACTION_REQUIRED"
        assert wait_res["badge"]["text"] == "SI · 待人工验证"

        paused_res = reconcile_paper_si_status(
            {"id": r_unreq["id"], "doi": "10.1000/si-unreq", "si_count": 0},
            jobs=[
                {
                    "id": "job-paused",
                    "kind": "acquisition",
                    "status": "PAUSED",
                    "parameters": {
                        "include_si": True,
                        "requests": [
                            {"doi": "10.1000/other-done"},
                            {"doi": "10.1000/si-unreq"},
                        ],
                    },
                    "records": [
                        {
                            "request": {"doi": "10.1000/other-done"},
                            "main_status": "VERIFIED",
                            "si_status": "COMPLETED",
                        }
                    ],
                }
            ],
        )
        assert paused_res["code"] == "PAUSED"
        assert paused_res["badge"]["text"] == "SI · 已暂停"

        running_res = reconcile_paper_si_status(
            {"id": r_unreq["id"], "doi": "10.1000/si-unreq", "si_count": 0},
            jobs=[
                {
                    "id": "job-run",
                    "kind": "si_acquisition",
                    "status": "RUNNING",
                    "parameters": {"requests": [{"doi": "10.1000/si-unreq"}]},
                }
            ],
        )
        assert running_res["code"] == "RUNNING"
        assert running_res["badge"]["text"] == "SI · 获取中"

        queued_res = reconcile_paper_si_status(
            {"id": r_unreq["id"], "doi": "10.1000/si-unreq", "si_count": 0},
            jobs=[
                {
                    "id": "job-q",
                    "kind": "si_acquisition",
                    "status": "QUEUED",
                    "parameters": {"requests": [{"doi": "10.1000/si-unreq"}]},
                }
            ],
        )
        assert queued_res["code"] == "QUEUED"
        assert queued_res["badge"]["text"] == "SI · 待调度"

        # Guard: stub context without .jobs MUST NOT fail
        stub_ctx = SimpleNamespace(
            library=app_ctx.lease.library,
            settings=app_ctx.lease.settings,
        )
        stub_presenter = LibraryPresenter(stub_ctx)
        stub_res = stub_presenter.query({})
        assert stub_res["counts"]["matched_papers"] == 5
        assert (
            stub_presenter.paper_details(r_unreq["id"])["si_spec"].code
            == "NOT_REQUESTED"
        )


def Path_from_row(raw: str):
    from pathlib import Path

    return Path(raw)


def test_library_presenter_submit_reacquire_si_real_context(tmp_path, monkeypatch):
    from aletheia_nexus.workbench.web.presenters import library_presenter as lp_mod

    pdf_path = tmp_path / "reacquire_si.pdf"
    write_pdf(
        pdf_path,
        [
            [
                (50, 730, 14, "Electrochemical Catalyst"),
                (50, 680, 12, "DOI 10.1000/si-reacq"),
            ]
        ],
        title="Electrochemical Catalyst",
    )

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        item = ctx.library.import_pdf(
            pdf_path,
            title="Electrochemical Catalyst",
            doi="10.1000/si-reacq",
        )
        acq = dict(ctx.settings.get("acquisition") or {})
        acq["allow_fake_ip"] = True
        ctx.settings.set("acquisition", acq)

        recorded_calls = []

        def fake_reacquire(
            bound_ctx,
            paper_ids,
            *,
            include_peer_review=False,
            browser_profile=None,
            max_files=20,
            max_bytes=100 * 1024 * 1024,
            interaction_timeout=0.0,
            auto_resume_interaction=True,
            allow_fake_ip=None,
            context=None,
        ):
            recorded_calls.append(
                {
                    "paper_ids": list(paper_ids),
                    "include_peer_review": include_peer_review,
                    "browser_profile": browser_profile,
                    "allow_fake_ip": allow_fake_ip,
                }
            )
            return {
                "status": "COMPLETED",
                "items": [
                    {"paper_id": paper_ids[0], "status": "COMPLETED", "items": []}
                ],
                "total": len(paper_ids),
                "main_status_unchanged": True,
            }

        monkeypatch.setattr(lp_mod, "reacquire_supplements_for_papers", fake_reacquire)

        pres = LibraryPresenter(app_ctx.lease)
        with pytest.raises(ValueError, match="至少一篇"):
            pres.submit_reacquire_si([])
        with pytest.raises(ValueError, match="profile_name"):
            pres.submit_reacquire_si([item["id"]], browser_profile="../escape")

        job = pres.submit_reacquire_si(
            [item["id"], item["id"]],
            include_peer_review=True,
            browser_profile="inst-edge",
        )
        stored = wait_job(ctx.jobs, job["id"])
        assert stored["kind"] == "si_acquisition"
        assert stored["status"] == "COMPLETED"
        assert stored["parameters"]["allow_fake_ip"] is True
        assert stored["parameters"]["browser_profile"] == "inst-edge"
        assert stored["parameters"]["include_peer_review"] is True
        assert recorded_calls == [
            {
                "paper_ids": [item["id"]],
                "include_peer_review": True,
                "browser_profile": "inst-edge",
                "allow_fake_ip": True,
            }
        ]


def test_corrupt_si_inventory_sidecar_never_crashes_home_or_library(tmp_path):
    """Malformed .si-inventory.json (entries=99 / delivery=['FAILED'] / counts=['bad']) must not crash."""
    import json

    from aletheia_nexus.workbench.web.presenters.home_presenter import HomePresenter
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        reconcile_paper_si_status,
    )

    corrupt_payloads = [
        {"entries": 99, "delivery": ["FAILED"], "counts": ["bad"]},
        {
            "schema": "aletheia-nexus/supplement-inventory/v1",
            "doi": "10.1000/corrupt-with-si",
            "entries": 99,
            "delivery": ["FAILED"],
            "counts": ["bad"],
            "discovery": ["broken"],
        },
        {
            "entries": ["not-a-dict", 42],
            "delivery": "FAILED",
            "counts": "oops",
        },
    ]

    # Direct reconcile_paper_si_status guard checks via job receipt inventory (0 SI files vs existing SI files)
    for idx, bad_inv in enumerate(corrupt_payloads):
        bad_empty_doi = f"10.1000/bad-empty-{idx}"
        res_empty = reconcile_paper_si_status(
            {"id": f"paper-empty-{idx}", "doi": bad_empty_doi, "si_count": 0},
            jobs=[
                {
                    "id": f"job-empty-{idx}",
                    "kind": "si_acquisition",
                    "status": "FAILED",
                    "result": {"items": [{"doi": bad_empty_doi, "inventory": bad_inv}]},
                }
            ],
        )
        assert res_empty["code"] == "NEEDS_REVIEW"
        assert res_empty["badge"]["text"] == "SI · 清单损坏需核对"

        bad_part_doi = f"10.1000/bad-part-{idx}"
        res_partial = reconcile_paper_si_status(
            {"id": f"paper-part-{idx}", "doi": bad_part_doi, "si_count": 1},
            jobs=[
                {
                    "id": f"job-part-{idx}",
                    "kind": "si_acquisition",
                    "status": "PARTIAL",
                    "result": {"items": [{"doi": bad_part_doi, "inventory": bad_inv}]},
                }
            ],
        )
        assert res_partial["code"] == "PARTIAL"
        assert "部分交付" in res_partial["badge"]["text"]

    # End-to-end HomePresenter.snapshot() + LibraryPresenter.query() + paper_details()
    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        p_corrupt_zero = tmp_path / "corrupt_zero.pdf"
        p_corrupt_with_si = tmp_path / "corrupt_with_si.pdf"
        write_pdf(p_corrupt_zero, width=210, height=297)
        write_pdf(p_corrupt_with_si, width=215, height=297)

        r_zero = ctx.library.import_pdf(
            p_corrupt_zero, title="Corrupt Zero SI", doi="10.1000/corrupt-zero"
        )
        r_with = ctx.library.import_pdf(
            p_corrupt_with_si, title="Corrupt With SI", doi="10.1000/corrupt-with-si"
        )

        si_file = tmp_path / "good_si.pdf"
        write_pdf(si_file, width=105, height=105)
        ctx.library.import_attachment(r_with["id"], si_file, role="SUPPLEMENT")

        for row, payload in (
            (r_zero, corrupt_payloads[0]),
            (r_with, corrupt_payloads[1]),
        ):
            pdf = Path_from_row(row["pdf_path"])
            inv_dir = pdf.parent / "SI" / "json"
            inv_dir.mkdir(parents=True, exist_ok=True)
            (inv_dir / f"{pdf.stem}.si-inventory.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )

        home_snap = HomePresenter(app_ctx.lease).snapshot()
        assert len(home_snap["recent_papers"]) == 2

        lib_presenter = LibraryPresenter(app_ctx.lease)
        lib_res = lib_presenter.query({})
        by_doi = {row["doi"]: row for row in lib_res["grid_rows"]}
        assert (
            by_doi["10.1000/corrupt-zero"]["si_badge"]["text"] == "SI · 清单损坏需核对"
        )
        assert "部分交付" in by_doi["10.1000/corrupt-with-si"]["si_badge"]["text"]

        det_zero = lib_presenter.paper_details(r_zero["id"])
        assert det_zero["si_spec"].code == "NEEDS_REVIEW"
        assert det_zero["si_completeness_notice"]
        assert det_zero["si_inventory_summary"]["validation_errors"]

        det_with = lib_presenter.paper_details(r_with["id"])
        assert det_with["si_spec"].code == "PARTIAL"
        assert det_with["si_completeness_notice"]
        assert det_with["si_inventory_summary"]["validation_errors"]


def test_reconcile_paper_si_status_degrades_on_attachment_integrity_and_source_status():
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        reconcile_paper_si_status,
    )

    # 1. source_status != PRESENT -> NEEDS_REVIEW (never MAIN_LINKED green state)
    res_src = reconcile_paper_si_status(
        {
            "id": "p-src",
            "doi": "10.1000/src-missing",
            "si_count": 1,
            "attachments": [
                {
                    "role": "SUPPLEMENT",
                    "path": "/tmp/si.csv",
                    "exists": True,
                    "source_status": "MISSING",
                }
            ],
        }
    )
    assert res_src["code"] == "NEEDS_REVIEW"
    assert res_src["badge"]["tone"] == "warn"
    assert "已交付 1 份" not in res_src["badge"]["text"]

    # 2. integrity_status == CORRUPT_FILE / valid == False -> NEEDS_REVIEW
    res_corrupt = reconcile_paper_si_status(
        {
            "id": "p-corrupt",
            "doi": "10.1000/att-corrupt",
            "si_count": 1,
            "attachments": [
                {
                    "role": "SUPPLEMENT",
                    "path": "/tmp/si.csv",
                    "exists": True,
                    "source_status": "PRESENT",
                    "integrity_status": "CORRUPT_FILE",
                    "valid": False,
                }
            ],
        }
    )
    assert res_corrupt["code"] == "NEEDS_REVIEW"
    assert res_corrupt["badge"]["tone"] == "warn"
    assert "已交付 1 份" not in res_corrupt["badge"]["text"]

    # 3. Healthy attachment with source_status == PRESENT and integrity_status == VERIFIED
    res_ok = reconcile_paper_si_status(
        {
            "id": "p-ok",
            "doi": "10.1000/att-ok",
            "si_count": 1,
            "attachments": [
                {
                    "role": "SUPPLEMENT",
                    "path": "/tmp/si.csv",
                    "exists": True,
                    "source_status": "PRESENT",
                    "integrity_status": "VERIFIED",
                    "valid": True,
                }
            ],
        }
    )
    assert res_ok["code"] == "MAIN_LINKED"
    assert res_ok["badge"]["text"] == "SI · 已交付 1 份"


def test_library_presenter_submit_bound_si_reacquire_uses_paper_ids_without_main_download(
    tmp_path, monkeypatch
):
    from pathlib import Path

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.content.gate import sha256_file
    from aletheia_nexus.workbench import supplements

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        paper = make_verified_paper(
            ctx.library,
            doi="10.1000/lib-si-repair",
            title="Library Bound SI Repair",
            folder="催化",
        )
        pdf_path = Path(paper["pdf_path"])
        before_sha = sha256_file(pdf_path)

        monkeypatch.setattr(
            batch,
            "_acquire_item",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("library bound SI repair must not download main PDF")
            ),
        )
        si_calls: list[Path] = []

        def fake_acquire_si(source_pdf, *a, **k):
            si_calls.append(Path(source_pdf))
            return {
                "status": "SI_NOT_FOUND",
                "items": [],
                "truncated": False,
                "errors": [],
                "inventory": {"discovery": {"status": "CHECKED", "issues": []}},
            }

        monkeypatch.setattr(supplements, "acquire_supplements", fake_acquire_si)

        presenter = LibraryPresenter(app_ctx.lease)
        job = presenter.submit_bound_si_reacquire(paper["id"])
        done = wait_job(ctx.jobs, job["id"])

        assert done["kind"] == "si_acquisition"
        assert done["parameters"]["paper_ids"] == [paper["id"]]
        assert "requests" not in done["parameters"]
        assert done["status"] == "COMPLETED"
        assert si_calls == [pdf_path]
        assert sha256_file(pdf_path) == before_sha

        # Corrupt main PDF -> submit_bound_si_reacquire rejects cleanly
        pdf_path.write_bytes(b"corrupted-main-pdf")
        with pytest.raises(ValueError, match="正文文件缺失或指纹不符"):
            presenter.submit_bound_si_reacquire(paper["id"])


def test_reconcile_paper_si_status_corrupt_json_and_missing_inventory_never_mask_or_turn_green(
    tmp_path,
):
    from pathlib import Path

    from an_testkit.library import make_verified_paper

    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.services.supplement_inventory import (
        reconcile_delivery,
        reconcile_inventory,
        record_delivery,
        record_source,
    )
    from aletheia_nexus.workbench.web.presenters.library_presenter import (
        reconcile_paper_si_status,
    )

    def _stale_completed_job(doi: str, *, empty: bool = False) -> list[dict]:
        sources: list[dict] = []
        cands = (
            []
            if empty
            else [
                {
                    "role": "SUPPLEMENT",
                    "url": "https://example.org/si.csv",
                    "label": "si.csv",
                }
            ]
        )
        record_source(
            sources,
            "article",
            "official_article",
            {"status": "DISCOVERED"},
            items=cands,
        )
        inv = reconcile_inventory(doi, sources, cands)
        delivs: list[dict] = []
        if not empty:
            record_delivery(
                delivs,
                cands[0],
                {"status": "SAVED", "sha256": "a" * 64, "path": "/tmp/si.csv"},
            )
        inv_payload = reconcile_delivery(inv, delivs)
        return [
            {
                "id": "job-stale-inv",
                "kind": "acquisition",
                "status": "COMPLETED",
                "parameters": {"include_si": True, "requests": [{"doi": doi}]},
                "result": {
                    "items": [
                        {
                            "request": {"doi": doi},
                            "status": "VERIFIED",
                            "si_status": "SI_NOT_FOUND" if empty else "COMPLETED",
                            "supplements": {
                                "status": "SI_NOT_FOUND" if empty else "COMPLETED",
                                "inventory": inv_payload,
                            },
                        }
                    ]
                },
            }
        ]

    with workbench_app_context(tmp_path) as app_ctx:
        ctx = app_ctx.raw_context
        # 1. Corrupt JSON .si-inventory.json with si_count == 0 (with & without stale job)
        p_zero = make_verified_paper(
            ctx.library,
            doi="10.1000/bad-json-zero",
            title="Bad JSON Zero",
            folder="催化",
        )
        pdf_zero = Path(p_zero["pdf_path"])
        inv_zero = (
            pdf_zero.parent / "SI" / "json" / f"{pdf_zero.stem}.si-inventory.json"
        )
        inv_zero.parent.mkdir(parents=True, exist_ok=True)
        inv_zero.write_text("{corrupt-json", encoding="utf-8")

        scan_zero = ctx.library.scan(ids=[p_zero["id"]])["items"][0]
        assert scan_zero.get("si_inventory_status") == "INVALID_INVENTORY"
        for job_list in (
            None,
            _stale_completed_job("10.1000/bad-json-zero", empty=True),
        ):
            res_zero = reconcile_paper_si_status(scan_zero, jobs=job_list)
            assert res_zero["code"] == "NEEDS_REVIEW"
            assert res_zero["code"] not in {"MAIN_LINKED", "SI_NOT_FOUND"}
            assert res_zero["badge"]["tone"] == "warn"
            assert "清单损坏" in res_zero["badge"]["text"]

        # 2. Corrupt JSON .si-inventory.json with si_count > 0 (with & without stale job)
        p_with = make_verified_paper(
            ctx.library,
            doi="10.1000/bad-json-with-si",
            title="Bad JSON With SI",
            folder="催化",
        )
        pdf_with = Path(p_with["pdf_path"])
        gate_with = validate_parser_input(pdf_with)
        si_dir = pdf_with.parent / "SI"
        si_json_dir = si_dir / "json"
        si_dir.mkdir(parents=True, exist_ok=True)
        si_json_dir.mkdir(parents=True, exist_ok=True)
        si_csv = si_dir / f"{pdf_with.stem}__SI-01.csv"
        si_csv.write_bytes(b"k,v\n1,2\n")
        si_sha = sha256_file(si_csv)
        rp = si_json_dir / f"{si_csv.name}.attachment.json"
        rp.write_text(
            '{"schema":"aletheia-nexus/attachment-source/v1","role":"SUPPLEMENT","sha256":"'
            + si_sha
            + '","parent":{"article_id":"'
            + gate_with.article_id
            + '","pdf_sha256":"'
            + gate_with.pdf_sha256
            + '","sidecar_sha256":"'
            + gate_with.sidecar_sha256
            + '","doi":"10.1000/bad-json-with-si"}}',
            encoding="utf-8",
        )
        ctx.library.register_attachment(
            pdf_with, si_csv, role="SUPPLEMENT", source_record=rp
        )
        inv_with = si_json_dir / f"{pdf_with.stem}.si-inventory.json"
        inv_with.write_text("{corrupt-json", encoding="utf-8")

        scan_with = ctx.library.scan(ids=[p_with["id"]])["items"][0]
        assert scan_with["si_count"] == 1
        assert scan_with.get("si_inventory_status") == "INVALID_INVENTORY"
        for job_list in (
            None,
            _stale_completed_job("10.1000/bad-json-with-si", empty=False),
        ):
            res_with = reconcile_paper_si_status(scan_with, jobs=job_list)
            assert res_with["code"] == "NEEDS_REVIEW"
            assert res_with["badge"]["tone"] == "warn"
            assert "已交付" not in res_with["badge"]["text"]

        # 3. Deleted/missing .si-inventory.json when si_total > 0 -> SI_INCOMPLETE (never MAIN_LINKED)
        inv_with.unlink()
        scan_missing = ctx.library.scan(ids=[p_with["id"]])["items"][0]
        assert scan_missing["si_count"] == 1
        for job_list in (
            None,
            _stale_completed_job("10.1000/bad-json-with-si", empty=False),
        ):
            res_missing = reconcile_paper_si_status(scan_missing, jobs=job_list)
            assert res_missing["code"] == "SI_INCOMPLETE"
            assert res_missing["badge"]["tone"] == "warn"
            assert res_missing["badge"]["text"] == "SI · 清单缺失 / 待核对"
            assert "已交付" not in res_missing["badge"]["text"]
