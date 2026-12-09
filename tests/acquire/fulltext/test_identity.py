from aletheia_nexus.acquire.fulltext.identity import (
    declared_pdf_dois,
    validate_paper_identity,
)
from aletheia_nexus.acquire.fulltext.models import (
    DocumentRole,
    IdentityStatus,
    PdfValidationReport,
)
from aletheia_nexus.acquire.fulltext.validation import PdfInspection


def _inspection(
    *, text="", title=None, encrypted=False, page_count=3, first_page_text=None
):
    return PdfInspection(
        report=PdfValidationReport(
            valid_pdf=True,
            magic_bytes_ok=True,
            parseable=True,
            page_count=page_count,
            encrypted=encrypted,
        ),
        metadata_title=title,
        extracted_text=text,
        first_page_text=text if first_page_text is None else first_page_text,
    )


def test_exact_doi_match_verifies_article_identity():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/paper.pdf",
        inspection=_inspection(
            text="Article DOI: 10.1000/xyz123",
            first_page_text="Article DOI: 10.1000/xyz123",
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE
    assert result.doi_match is True


def test_publisher_supplement_link_is_not_a_declared_article_doi():
    text = (
        "Research article https://doi.org/10.1073/pnas.1234567890\n"
        "Distinctive article heading\n"
        + "Scientific findings and article front matter. "
        * 20
        + "This article contains supporting information online at\n"
        "https://www.pnas.org/lookup/suppl/doi:10.1073/pnas.\n"
        "1234567890/- /DCSupplemental.\n"
    )
    assert declared_pdf_dois(text) == ()
    result = validate_paper_identity(
        target_doi="10.1073/pnas.1234567890",
        expected_title="Distinctive article heading",
        source_url="https://www.pnas.org/doi/pdf/10.1073/pnas.1234567890",
        inspection=_inspection(text=text),
    )
    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE


def test_embedded_doi_link_does_not_hide_a_real_conflicting_declaration():
    text = (
        "Expected target title\nDOI: 10.1000/other\n"
        "https://publisher.example/suppl/doi:10.1000/target/-/DCSupplemental\n"
    )
    assert declared_pdf_dois(text) == ("10.1000/other",)
    result = validate_paper_identity(
        target_doi="10.1000/target",
        expected_title="Expected target title",
        source_url="https://publisher.example/paper.pdf",
        inspection=_inspection(text=text),
    )
    assert result.status == IdentityStatus.MISMATCH


def test_declared_doi_suffixes_are_never_truncated_to_match_a_target():
    doi = "10.1000/target/-/dcsupplemental"
    assert declared_pdf_dois("DOI: " + doi) == (doi,)
    result = validate_paper_identity(
        target_doi="10.1000/target",
        expected_title="Expected target title",
        source_url="https://publisher.example/paper.pdf",
        inspection=_inspection(text="Expected target title\nDOI: " + doi),
    )
    assert result.status == IdentityStatus.MISMATCH


def test_specific_chinese_title_with_per_character_pdf_spacing_verifies():
    title = "银修饰铜纳米阵列用于电催化还原CO2"
    result = validate_paper_identity(
        target_doi="10.1000/chinese",
        source_url="https://kns.cnki.net/paper.pdf",
        expected_title=title,
        inspection=_inspection(text=" ".join(title) + " 作者 摘要"),
    )
    assert result.status == IdentityStatus.MATCH
    assert result.title_similarity == 1.0


def test_short_generic_spaced_chinese_heading_cannot_verify():
    result = validate_paper_identity(
        target_doi="10.1000/chinese",
        source_url="https://kns.cnki.net/paper.pdf",
        expected_title="电催化剂研究",
        inspection=_inspection(text="电 催 化 剂 研 究 摘要"),
    )
    assert result.status == IdentityStatus.UNKNOWN


def test_pdf_fullwidth_doi_and_chemical_subscript_title_verify():
    result = validate_paper_identity(
        target_doi="10.13822/j.cnki.hxsj.2023.0002",
        source_url="https://kns.cnki.net/paper.pdf",
        expected_title="银修饰铜纳米阵列用于电催化还原CO_2",
        inspection=_inspection(
            text=(
                "银修饰铜纳米阵列用于电催化还原 CO\n2 作者 摘要\n"
                "DOI: 10．13822 / j．cnki．hxsj．2023．0002"
            )
        ),
    )
    assert result.status == IdentityStatus.MATCH
    assert result.doi_match is True
    assert result.title_similarity == 1.0


def test_fullwidth_doi_on_later_page_does_not_verify_reference():
    result = validate_paper_identity(
        target_doi="10.13822/j.cnki.hxsj.2023.0002",
        source_url="https://kns.cnki.net/other.pdf",
        inspection=_inspection(
            text="参考文献 DOI: 10．13822 / j．cnki．hxsj．2023．0002",
            first_page_text="另一篇论文",
        ),
    )
    assert result.doi_match is True
    assert result.status == IdentityStatus.UNKNOWN


def test_spaced_chinese_title_on_later_page_cannot_verify_a_reference():
    title = "银修饰铜纳米阵列用于电催化还原CO2"
    result = validate_paper_identity(
        target_doi="10.1000/chinese",
        source_url="https://kns.cnki.net/paper.pdf",
        expected_title=title,
        inspection=_inspection(
            text="参考文献 " + " ".join(title), first_page_text="其他论文"
        ),
    )
    assert result.status == IdentityStatus.UNKNOWN


def test_doi_only_in_later_pages_does_not_verify_cited_article():
    result = validate_paper_identity(
        target_doi="10.1000/target",
        source_url="https://example.org/other-paper.pdf",
        inspection=_inspection(
            text=(
                "A different paper DOI 10.9999/other. "
                "References include DOI 10.1000/target."
            ),
            first_page_text="A different paper DOI 10.9999/other.",
        ),
    )

    assert result.doi_match is True
    assert result.status == IdentityStatus.UNKNOWN
    assert result.document_role == DocumentRole.UNKNOWN


def test_correction_citing_original_doi_is_not_original_article():
    text = (
        "Desalination 582 (2024) 117660\n"
        "Corrigendum to Ion-selectivity advancements in capacitive deionization\n"
        "DOI of original article: https://doi.org/10.1016/j.desal.2023.117146.\n"
        "https://doi.org/10.1016/j.desal.2024.117660"
    )
    result = validate_paper_identity(
        target_doi="10.1016/j.desal.2023.117146",
        source_url="https://example.org/corrigendum.pdf",
        expected_title="Ion-selectivity advancements in capacitive deionization",
        inspection=_inspection(
            text=text,
            title="Corrigendum to Ion-selectivity advancements in capacitive deionization",
            page_count=1,
        ),
    )

    assert result.doi_match is True
    assert result.status == IdentityStatus.MISMATCH
    assert result.document_role == DocumentRole.UNKNOWN
    assert any("correction to" in item for item in result.evidence)


def test_correction_article_can_match_its_own_doi():
    text = (
        "Corrigendum to another article\n"
        "DOI of original article: https://doi.org/10.1016/j.desal.2023.117146.\n"
        "https://doi.org/10.1016/j.desal.2024.117660"
    )
    result = validate_paper_identity(
        target_doi="10.1016/j.desal.2024.117660",
        source_url="https://example.org/corrigendum.pdf",
        inspection=_inspection(text=text, page_count=1),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE


def test_later_page_doi_with_exact_first_page_title_still_verifies():
    title = "Electrochemical Transformation of Carbon Dioxide at Copper Interfaces"
    result = validate_paper_identity(
        target_doi="10.1000/target",
        source_url="https://example.org/paper.pdf",
        expected_title=title,
        inspection=_inspection(
            text=f"{title} ABSTRACT: Results. DOI 10.1000/target",
            first_page_text=f"{title} ABSTRACT: Results.",
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE


def test_metadata_title_can_verify_when_doi_is_absent():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/paper.pdf",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        inspection=_inspection(
            title="Electrocatalytic Water Activation at Interfaces",
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE
    assert result.title_similarity == 1.0


def test_explicit_conflicting_article_doi_blocks_even_a_matching_title():
    title = "银修饰铜纳米阵列用于电催化还原CO_2"
    result = validate_paper_identity(
        target_doi="10.1000/target",
        source_url="https://kns.cnki.net/article.pdf",
        expected_title=title,
        inspection=_inspection(
            title=title, text=f"{title}\nDOI：10．9999 / wrong\n摘要"
        ),
    )
    assert result.status == IdentityStatus.MISMATCH
    assert result.document_role != DocumentRole.ARTICLE


def test_cnki_repaired_doi_is_recorded_not_treated_as_conflict():
    result = validate_paper_identity(
        target_doi="10.19343/j.cnki.11-1302/c.2025.07.009",
        source_url="https://kns.cnki.net/article.pdf",
        inspection=_inspection(text="DOI: 10.19343/j.cnki.11 –1302/c.2025.07.009"),
    )
    assert result.status == IdentityStatus.MATCH
    assert result.declared_dois == ("10.19343/j.cnki.11-1302/c.2025.07.009",)
    assert result.policy == "pdf_front_matter/v2"


def test_multiple_declared_dois_are_not_verified_by_title_alone():
    title = "银修饰铜纳米阵列用于电催化还原CO_2"
    result = validate_paper_identity(
        target_doi="10.1000/target",
        source_url="https://kns.cnki.net/article.pdf",
        expected_title=title,
        inspection=_inspection(
            text=f"{title}\nDOI: 10.1000/target\nDOI: 10.1000/other"
        ),
    )
    assert result.status == IdentityStatus.UNKNOWN
    assert len(result.declared_dois) == 2


def test_conflicting_doi_label_without_colon_remains_a_hard_boundary():
    title = "银修饰铜纳米阵列用于电催化还原CO_2"
    result = validate_paper_identity(
        target_doi="10.1000/target",
        source_url="https://kns.cnki.net/article.pdf",
        expected_title=title,
        inspection=_inspection(
            text=f"{title}\ndoi\n10. 16112 / j. cnki. 53 － 1160 / c. 2025. 05. 211"
        ),
    )
    assert result.status == IdentityStatus.MISMATCH


def test_first_page_reference_doi_does_not_override_article_title():
    title = "银修饰铜纳米阵列用于电催化还原CO_2"
    result = validate_paper_identity(
        target_doi="10.1000/target",
        source_url="https://kns.cnki.net/article.pdf",
        expected_title=title,
        inspection=_inspection(text=f"{title}\n摘要\n参考文献\nDOI: 10.9999/reference"),
    )
    assert result.status == IdentityStatus.MATCH


def test_fullwidth_chemical_underscore_is_normalized_before_compacting():
    title = "银修饰铜纳米阵列用于电催化还原ＣＯ＿２"
    result = validate_paper_identity(
        target_doi="10.1000/target",
        source_url="https://kns.cnki.net/article.pdf",
        expected_title=title,
        inspection=_inspection(
            text="银 修 饰 铜 纳 米 阵 列 用 于 电 催 化 还 原 CO\n2"
        ),
    )
    assert result.status == IdentityStatus.MATCH


def test_title_lead_matching_tolerates_split_chemical_formula_typography():
    result = validate_paper_identity(
        target_doi="10.1000/chemistry",
        source_url="https://example.org/main.pdf",
        expected_title=(
            "Appraisal of Ce1-yGdyO2-y/2 electrolytes for IT-SOFC operation at 500°C"
        ),
        inspection=_inspection(
            text=(
                "Appraisal of Ce1 y Gd y O2 y 2 electrolytes for IT SOFC "
                "operation at 500 C Authors and affiliations"
            ),
            title="Elsevier main.pdf",
            first_page_text="",
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE
    assert result.title_similarity is not None
    assert result.title_similarity >= 0.85
    assert any("text lead" in item for item in result.evidence)


def test_similar_title_in_late_reference_text_does_not_verify_identity():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/main.pdf",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        inspection=_inspection(
            text=(
                ("Unrelated article body words " * 80)
                + " Electrocatalytic Water Activation at Interfaces"
            ),
            first_page_text="Unrelated article body words " * 80,
        ),
    )

    assert result.status == IdentityStatus.UNKNOWN
    assert result.document_role == DocumentRole.UNKNOWN


def test_exact_title_late_in_first_page_extraction_verifies_identity():
    title = "Materials for fuel-cell technologies"
    first_page = "Unrelated column extraction order " * 230 + title
    result = validate_paper_identity(
        target_doi="10.1038/35104620",
        source_url="https://www.nature.com/articles/35104620.pdf",
        expected_title=title,
        inspection=_inspection(text=first_page, first_page_text=first_page),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE
    assert "Expected title found on PDF first page" in result.evidence


def test_exact_title_on_later_page_still_does_not_verify_identity():
    title = "Materials for fuel-cell technologies"
    result = validate_paper_identity(
        target_doi="10.1038/35104620",
        source_url="https://www.nature.com/articles/35104620.pdf",
        expected_title=title,
        inspection=_inspection(
            text="Unrelated article body " * 100 + title,
            first_page_text="Unrelated article body " * 100,
        ),
    )

    assert result.status == IdentityStatus.UNKNOWN


def test_locked_encrypted_pdf_cannot_be_verified_from_metadata_title_alone():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/paper.pdf",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        inspection=_inspection(
            title="Electrocatalytic Water Activation at Interfaces",
            encrypted=True,
            page_count=None,
        ),
    )

    assert result.status == IdentityStatus.UNKNOWN
    assert result.document_role == DocumentRole.UNKNOWN
    assert result.title_similarity == 1.0
    assert any("Encrypted PDF" in item for item in result.evidence)


def test_supplement_marker_blocks_article_role_even_when_doi_matches():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/xyz123_si_001.pdf",
        inspection=_inspection(text="10.1000/xyz123"),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.SUPPLEMENT


def test_auxiliary_filename_blocks_article_role_even_when_doi_matches():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/reporting-summary.pdf",
        inspection=_inspection(text="10.1000/xyz123"),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.SUPPLEMENT
    assert any("Auxiliary-document" in item for item in result.evidence)


def test_auxiliary_metadata_title_blocks_article_role():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/file.pdf",
        inspection=_inspection(
            text="10.1000/xyz123",
            title="Transparent Peer Review File",
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.SUPPLEMENT


def test_auxiliary_text_lead_blocks_article_role():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/file.pdf",
        inspection=_inspection(
            text="Reporting Summary for this article. DOI 10.1000/xyz123",
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.SUPPLEMENT


def test_source_data_phrase_in_article_text_does_not_force_non_main_role():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/paper.pdf",
        inspection=_inspection(
            text=(
                "Article DOI: 10.1000/xyz123. Source data were collected from "
                "three independent experiments and analyzed statistically."
            )
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE


def test_article_is_not_marked_supplement_for_late_supporting_information_phrase():
    text = (
        "Article DOI: 10.1000/xyz123 "
        + "A" * 500
        + " Supporting Information is available online."
    )
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/paper.pdf",
        inspection=_inspection(text=text),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE


def test_article_navigation_supporting_information_label_does_not_override_front_matter():
    title = (
        "Tunable Hydrated Channels in Covalent Organic Framework Membrane "
        "for Seawater Desalination"
    )
    result = validate_paper_identity(
        target_doi="10.1021/acsnano.5c01551",
        source_url="https://pubs.acs.org/article-pdf/nn5c01551.pdf",
        expected_title=title,
        inspection=_inspection(
            text=(
                f"ACS Nano ARTICLE {title} Authors Cite This Supporting Information "
                "ABSTRACT Nanofiltration and reverse osmosis are pressure-driven "
                "membrane desalination processes. DOI 10.1021/acsnano.5c01551"
            )
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE


def test_fused_acs_title_and_supporting_information_nav_are_main_article():
    title = (
        "Electrosynthesis of Ethylene Glycol from Methanol via Oxidative C-C Coupling"
    )
    result = validate_paper_identity(
        target_doi="10.1021/jacs.6c03536",
        source_url="https://pubs.acs.org/jacsat/article-pdf/ja6c03536.pdf",
        expected_title=title,
        inspection=_inspection(
            text=(
                "ElectrosynthesisofEthyleneGlycolfromMethanolviaOxidative "
                "C−CCoupling Authors Cite This Supporting Information "
                "ABSTRACT: Ethylene glycol is a commodity chemical. "
                "DOI 10.1021/jacs.6c03536"
            ),
            first_page_text=(
                "ElectrosynthesisofEthyleneGlycolfromMethanolviaOxidative "
                "C−CCoupling Authors Cite This Supporting Information "
                "ABSTRACT: Ethylene glycol is a commodity chemical. "
                "DOI 10.1021/jacs.6c03536"
            ),
            title="ja6c03536 1..10",
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE
    assert result.title_similarity == 1.0


def test_html_markup_in_expected_acs_title_does_not_hide_main_article():
    expected_title = (
        "New Model to Predict Infinite Dilution Activity Coefficients Based on "
        "(∂<i>p</i>/∂<i>x</i>)<sub><i>T</i>,<i>x</i> → 0</sub>"
    )
    extracted_title = (
        "NewModeltoPredictInfiniteDilutionActivityCoefficientsBasedon(∂p/∂x)T,x →0"
    )

    result = validate_paper_identity(
        target_doi="10.1021/acsomega.3c00368",
        source_url="https://example.test/PMC10077546.1.pdf",
        expected_title=expected_title,
        inspection=_inspection(
            text=(
                f"{extracted_title} Authors Cite This Supporting Information "
                "ABSTRACT: Accurate prediction. DOI 10.1021/acsomega.3c00368"
            ),
            first_page_text=(
                f"{extracted_title} Authors Cite This Supporting Information "
                "ABSTRACT: Accurate prediction."
            ),
            title="ao3c00368 1..6",
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.ARTICLE
    assert result.title_similarity == 1.0


def test_escaped_html_markup_is_removed_without_dropping_comparison_text():
    expected_title = "Response of &lt;i&gt;p&lt;/i&gt; when a < b > c"
    extracted_title = "Response of p when a b c"

    result = validate_paper_identity(
        target_doi="10.1000/escaped-markup",
        source_url="https://example.test/article.pdf",
        expected_title=expected_title,
        inspection=_inspection(
            text=f"{extracted_title} ABSTRACT: Test article.",
            first_page_text=f"{extracted_title} ABSTRACT: Test article.",
            title=extracted_title,
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.title_similarity == 1.0


def test_true_supplement_heading_without_article_abstract_remains_supplement():
    title = "Target Main Article"
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/file.pdf",
        expected_title=title,
        inspection=_inspection(
            text=(
                f"Supporting Information {title} Experimental details and "
                "additional figures DOI 10.1000/xyz123"
            )
        ),
    )

    assert result.status == IdentityStatus.MATCH
    assert result.document_role == DocumentRole.SUPPLEMENT


def test_insufficient_evidence_remains_unknown():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/paper.pdf",
        inspection=_inspection(text="Some unrelated readable text"),
    )

    assert result.status == IdentityStatus.UNKNOWN
    assert result.document_role == DocumentRole.UNKNOWN


def test_strong_conflicting_doi_and_title_evidence_can_mark_mismatch():
    result = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/paper.pdf",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        inspection=_inspection(
            text="DOI: 10.9999/unrelated-paper",
            title="Genomics of Marine Microorganisms",
        ),
    )

    assert result.status == IdentityStatus.MISMATCH
    assert result.document_role == DocumentRole.UNKNOWN


def test_headerless_multipage_si_markers_mark_supplement_and_preserve_main_article():
    from aletheia_nexus.acquire.fulltext.models import (
        AcquisitionStatus,
        classify_retrieved,
    )

    si_inspection = PdfInspection(
        report=PdfValidationReport(
            valid_pdf=True,
            magic_bytes_ok=True,
            parseable=True,
            page_count=3,
            encrypted=False,
        ),
        metadata_title=None,
        extracted_text="Table S1. Catalysts tested.\nFig. S1. Cyclic voltammetry.",
        first_page_text="Table S1. Catalysts tested.",
        page_texts=(
            "Table S1. Catalysts tested.",
            "Fig. S1. Cyclic voltammetry curves.",
            "Scheme S1. Reaction pathway.",
        ),
    )
    si_report = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/download.pdf",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        inspection=si_inspection,
    )
    assert si_report.document_role == DocumentRole.SUPPLEMENT
    assert any("SUPPLEMENT_DETECTED" in e for e in si_report.evidence)
    assert (
        classify_retrieved(
            si_report.status,
            si_report.document_role,
            verification_reasons=si_report.verification_reasons,
        )
        == AcquisitionStatus.SUPPLEMENT
    )

    main_inspection = PdfInspection(
        report=PdfValidationReport(
            valid_pdf=True,
            magic_bytes_ok=True,
            parseable=True,
            page_count=3,
            encrypted=False,
        ),
        metadata_title=None,
        extracted_text=(
            "Electrocatalytic Water Activation at Interfaces\n"
            "Abstract: We report measurements (see Table S1 and Figure S1).\n"
            "DOI: 10.1000/xyz123"
        ),
        first_page_text=(
            "Electrocatalytic Water Activation at Interfaces\n"
            "Abstract: We report measurements (see Table S1).\n"
            "DOI: 10.1000/xyz123"
        ),
        page_texts=(
            "Electrocatalytic Water Activation at Interfaces\nAbstract: Summary.\nTable S1\nDOI: 10.1000/xyz123",
            "Figure S1 discussion in body.",
        ),
    )
    main_report = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/article.pdf",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        inspection=main_inspection,
    )
    assert main_report.status == IdentityStatus.MATCH
    assert main_report.document_role == DocumentRole.ARTICLE


def test_cover_page_deferral_allows_page_2_only_and_rejects_page_3():
    title = "Electrocatalytic Water Activation at Interfaces"
    for cover in (
        "ResearchGate See discussions, stats, and author profiles for this publication",
        "HAL Open Science archives-ouvertes.fr hal-01234567 To cite this version",
        "SSRN Electronic copy available at https://ssrn.com/abstract=123456",
        "Institutional Repository Downloaded from Open Access Repository",
    ):
        page2_match = validate_paper_identity(
            target_doi="10.1000/xyz123",
            source_url="https://repo.example/paper.pdf",
            expected_title=title,
            inspection=PdfInspection(
                report=PdfValidationReport(
                    valid_pdf=True,
                    magic_bytes_ok=True,
                    parseable=True,
                    page_count=4,
                    encrypted=False,
                ),
                metadata_title=None,
                extracted_text=f"{cover}\n{title}",
                first_page_text=cover,
                page_texts=(cover, f"{title}\nAbstract: Study results.", "Body page 3"),
            ),
        )
        assert page2_match.status == IdentityStatus.MATCH
        assert page2_match.document_role == DocumentRole.ARTICLE

    page3_rejected = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://repo.example/paper.pdf",
        expected_title=title,
        inspection=PdfInspection(
            report=PdfValidationReport(
                valid_pdf=True,
                magic_bytes_ok=True,
                parseable=True,
                page_count=4,
                encrypted=False,
            ),
            metadata_title=None,
            extracted_text=f"ResearchGate cover page\nAuthor notes\n{title}",
            first_page_text="ResearchGate cover page",
            page_texts=(
                "ResearchGate cover page\nDownloaded from repository",
                "Editorial note without the paper title.",
                f"{title}\nAbstract: On page 3.",
            ),
        ),
    )
    assert page3_rejected.status == IdentityStatus.UNKNOWN

    non_cover_page2_rejected = validate_paper_identity(
        target_doi="10.1000/xyz123",
        source_url="https://example.org/paper.pdf",
        expected_title=title,
        inspection=PdfInspection(
            report=PdfValidationReport(
                valid_pdf=True,
                magic_bytes_ok=True,
                parseable=True,
                page_count=3,
                encrypted=False,
            ),
            metadata_title=None,
            extracted_text=f"Unrelated first article.\n{title}",
            first_page_text="Unrelated first article.",
            page_texts=("Unrelated first article.", f"References: {title}"),
        ),
    )
    assert non_cover_page2_rejected.status == IdentityStatus.UNKNOWN


def test_verification_reasons_classify_scanned_cross_language_and_proceedings():
    from aletheia_nexus.acquire.fulltext.models import (
        AcquisitionStatus,
        classify_retrieved,
    )

    scanned_image = validate_paper_identity(
        target_doi="10.1000/scanned",
        source_url="https://example.org/scanned.pdf",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        inspection=PdfInspection(
            report=PdfValidationReport(
                valid_pdf=True,
                magic_bytes_ok=True,
                parseable=True,
                page_count=1,
                encrypted=False,
            ),
            metadata_title=None,
            extracted_text="",
            first_page_text="",
            page_texts=("",),
            has_images=True,
        ),
    )
    assert scanned_image.status == IdentityStatus.UNKNOWN
    assert "scanned_no_text_layer" in scanned_image.verification_reasons
    assert (
        classify_retrieved(
            scanned_image.status,
            scanned_image.document_role,
            verification_reasons=scanned_image.verification_reasons,
        )
        == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
    )

    blank_non_image_one_page = validate_paper_identity(
        target_doi="10.1000/blank",
        source_url="https://example.org/blank.pdf",
        inspection=_inspection(text="", page_count=1),
    )
    assert blank_non_image_one_page.verification_reasons == ()
    assert (
        classify_retrieved(
            blank_non_image_one_page.status,
            blank_non_image_one_page.document_role,
            verification_reasons=blank_non_image_one_page.verification_reasons,
        )
        == AcquisitionStatus.RETRIEVED_UNVERIFIED
    )

    cross_lang = validate_paper_identity(
        target_doi="10.1000/cross",
        source_url="https://example.org/cn.pdf",
        expected_title="Electrocatalytic Water Activation at Interfaces",
        inspection=_inspection(
            text="本文研究了电催化水分解界面反应机理与催化剂活性位点表征方法并进行了实验验证",
            page_count=4,
        ),
    )
    assert "cross_language_title" in cross_lang.verification_reasons

    proceedings = validate_paper_identity(
        target_doi="10.1000/proc",
        source_url="https://example.org/proc.pdf",
        expected_title="Single Paper Title",
        inspection=_inspection(
            text=(
                "Proceedings of the 2024 International Symposium\n"
                "Table of Contents\n"
                "DOI: 10.1000/proc\nDOI: 10.1000/other1\nDOI: 10.1000/other2"
            ),
            page_count=5,
        ),
    )
    assert "collection_or_proceedings" in proceedings.verification_reasons


def test_inspect_pdf_populates_page_texts_and_has_images(tmp_path):
    from an_testkit.pdf import write_pdf

    from aletheia_nexus.acquire.fulltext.validation import inspect_pdf

    pdf_path = write_pdf(
        tmp_path / "scanned.pdf",
        title="Image Fixture",
        pages=2,
        image_pages={0},
    )
    inspection = inspect_pdf(pdf_path)
    assert inspection.has_images is True
    assert len(inspection.page_texts) == 2
    assert "Image Fixture" in inspection.page_texts[0]


def test_structural_human_verification_gates_cannot_be_bypassed_by_metadata_or_toc(
    tmp_path,
):
    from pypdf import PdfWriter
    from pypdf.generic import (
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
        NumberObject,
    )

    from aletheia_nexus.acquire.fulltext.bibliographic import (
        validate_bibliographic_identity,
    )
    from aletheia_nexus.acquire.fulltext.models import (
        AcquisitionStatus,
        classify_retrieved,
    )
    from aletheia_nexus.acquire.fulltext.validation import inspect_pdf
    from aletheia_nexus.core.paper_request import PaperRequest

    title = "Electrocatalytic Water Activation at Interfaces"
    pdf = tmp_path / "scanned_with_metadata_title.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=400)
    image = DecodedStreamObject()
    image.set_data(b"\x00\x00\x00")
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/XObject"): DictionaryObject(
                {NameObject("/Im0"): writer._add_object(image)}
            )
        }
    )
    content = DecodedStreamObject()
    content.set_data(b"q\n200 0 0 200 0 0 cm\n/Im0 Do\nQ\n")
    page[NameObject("/Contents")] = writer._add_object(content)
    writer.add_metadata({"/Title": title})
    with pdf.open("wb") as handle:
        writer.write(handle)

    scanned_inspection = inspect_pdf(pdf)
    assert scanned_inspection.extracted_text == ""
    assert scanned_inspection.has_images is True

    scanned_report = validate_paper_identity(
        target_doi="10.1000/scan-meta",
        source_url="https://example.org/scan.pdf",
        expected_title=title,
        inspection=scanned_inspection,
    )
    assert scanned_report.status == IdentityStatus.UNKNOWN
    assert scanned_report.document_role == DocumentRole.UNKNOWN
    assert "scanned_no_text_layer" in scanned_report.verification_reasons
    assert (
        classify_retrieved(
            scanned_report.status,
            scanned_report.document_role,
            verification_reasons=scanned_report.verification_reasons,
        )
        == AcquisitionStatus.NEEDS_HUMAN_VERIFICATION
    )

    bib_report = validate_bibliographic_identity(
        target=PaperRequest(doi="10.1000/scan-meta", title=title),
        observed=PaperRequest(doi="10.1000/scan-meta", title=title),
        resolved_doi="10.1000/scan-meta",
        inspection=scanned_inspection,
        source_url="https://example.org/scan.pdf",
    )
    assert bib_report.status == IdentityStatus.UNKNOWN
    assert "scanned_no_text_layer" in bib_report.verification_reasons

    cross_lang_meta = validate_paper_identity(
        target_doi="10.1000/cross-meta",
        source_url="https://example.org/cn.pdf",
        expected_title=title,
        inspection=_inspection(
            title=title,
            text="本文系统研究了电催化水分解界面反应机理与催化剂活性位点表征方法并给出了实验验证结果",
            page_count=4,
        ),
    )
    assert cross_lang_meta.status == IdentityStatus.UNKNOWN
    assert cross_lang_meta.document_role == DocumentRole.UNKNOWN
    assert "cross_language_title" in cross_lang_meta.verification_reasons

    toc_with_title = validate_paper_identity(
        target_doi="10.1000/toc-hit",
        source_url="https://example.org/proceedings.pdf",
        expected_title=title,
        inspection=_inspection(
            text=(
                "Table of Contents\n"
                f"1. {title} .......... p. 12\n"
                "2. Another Unrelated Study .......... p. 25\n"
            ),
            page_count=10,
        ),
    )
    assert toc_with_title.status == IdentityStatus.UNKNOWN
    assert toc_with_title.document_role == DocumentRole.UNKNOWN
    assert "collection_or_proceedings" in toc_with_title.verification_reasons

    single_pnas_article = validate_paper_identity(
        target_doi="10.1073/pnas.20260001",
        source_url="https://www.pnas.org/doi/pdf/10.1073/pnas.20260001",
        expected_title=title,
        inspection=_inspection(
            text=(
                "Proceedings of the National Academy of Sciences\n"
                f"{title}\n"
                "DOI: 10.1073/pnas.20260001\n"
                "Abstract\nWe investigate interfacial electrocatalytic water activation."
            ),
            page_count=6,
        ),
    )
    assert single_pnas_article.status == IdentityStatus.MATCH
    assert single_pnas_article.document_role == DocumentRole.ARTICLE
    assert single_pnas_article.verification_reasons == ()


def test_nested_and_cyclic_form_xobjects_and_watermark_scans_are_detected(tmp_path):
    from pypdf import PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        DictionaryObject,
        NameObject,
        NumberObject,
    )

    from aletheia_nexus.acquire.fulltext.validation import inspect_pdf

    title = "Electrocatalytic Water Activation at Interfaces"

    # 1. Two-level nested Form XObject wrapping an Image XObject
    nested_pdf = tmp_path / "nested_form.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=400)
    image = DecodedStreamObject()
    image.set_data(b"\x00\x00\x00")
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    img_ref = writer._add_object(image)
    inner_form = DecodedStreamObject()
    inner_form.set_data(b"q 200 0 0 200 0 0 cm /Im0 Do Q")
    inner_form.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject(
                [NumberObject(x) for x in [0, 0, 300, 400]]
            ),
            NameObject("/Resources"): DictionaryObject(
                {
                    NameObject("/XObject"): DictionaryObject(
                        {NameObject("/Im0"): img_ref}
                    )
                }
            ),
        }
    )
    inner_ref = writer._add_object(inner_form)
    outer_form = DecodedStreamObject()
    outer_form.set_data(b"q /InnerFm Do Q")
    outer_form.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject(
                [NumberObject(x) for x in [0, 0, 300, 400]]
            ),
            NameObject("/Resources"): DictionaryObject(
                {
                    NameObject("/XObject"): DictionaryObject(
                        {NameObject("/InnerFm"): inner_ref}
                    )
                }
            ),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/XObject"): DictionaryObject(
                {NameObject("/OuterFm"): writer._add_object(outer_form)}
            )
        }
    )
    content = DecodedStreamObject()
    content.set_data(b"q /OuterFm Do Q\n")
    page[NameObject("/Contents")] = writer._add_object(content)
    writer.add_metadata({"/Title": title})
    with nested_pdf.open("wb") as handle:
        writer.write(handle)

    nested_insp = inspect_pdf(nested_pdf)
    assert nested_insp.has_images is True
    nested_report = validate_paper_identity(
        target_doi="10.1000/nested-scan",
        source_url="https://example.org/nested.pdf",
        expected_title=title,
        inspection=nested_insp,
    )
    assert nested_report.status == IdentityStatus.UNKNOWN
    assert "scanned_no_text_layer" in nested_report.verification_reasons

    # 2. Cyclic Form XObject graph without any image terminates cleanly (no RecursionError)
    cyclic_pdf = tmp_path / "cyclic_form.pdf"
    cwriter = PdfWriter()
    cpage = cwriter.add_blank_page(width=300, height=400)
    cyc_form = DecodedStreamObject()
    cyc_form.set_data(b"")
    cyc_form.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject(
                [NumberObject(x) for x in [0, 0, 300, 400]]
            ),
        }
    )
    cyc_ref = cwriter._add_object(cyc_form)
    cyc_form[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Self"): cyc_ref})}
    )
    cpage[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Self"): cyc_ref})}
    )
    with cyclic_pdf.open("wb") as handle:
        cwriter.write(handle)
    cyclic_insp = inspect_pdf(cyclic_pdf)
    assert cyclic_insp.report.valid_pdf is True
    assert cyclic_insp.has_images is False


def test_prose_introduction_or_abstract_never_disables_multipage_si_guard():
    title = "Electrocatalytic Water Activation at Interfaces"
    for prose in (
        "The introduction of this catalyst changed the rate.",
        "Introduction of this ligand into the electrolyte improved selectivity.",
        "Values are discussed in an abstract sense relative to control runs.",
        "Section S1. Introduction: Experimental calibration details.",
    ):
        si_insp = PdfInspection(
            report=PdfValidationReport(
                valid_pdf=True,
                magic_bytes_ok=True,
                parseable=True,
                page_count=3,
                encrypted=False,
            ),
            metadata_title=title,
            extracted_text=(
                f"DOI: 10.1000/si-prose\nTable S1. Screening.\n{prose}\n"
                "Figure S1. Spectra.\nSection S1. Controls."
            ),
            first_page_text=f"DOI: 10.1000/si-prose\nTable S1. Screening.\n{prose}",
            page_texts=(
                f"DOI: 10.1000/si-prose\nTable S1. Screening.\n{prose}",
                "Figure S1. Additional characterization measurements.",
                "Section S1. Control measurements and uncertainty.",
            ),
        )
        res = validate_paper_identity(
            target_doi="10.1000/si-prose",
            source_url="https://example.org/article.pdf",
            expected_title=title,
            inspection=si_insp,
        )
        assert res.document_role == DocumentRole.SUPPLEMENT, prose

    # Legitimate main article with real section heading citing Table S1 / Figure S1 passes.
    main_insp = PdfInspection(
        report=PdfValidationReport(
            valid_pdf=True,
            magic_bytes_ok=True,
            parseable=True,
            page_count=4,
            encrypted=False,
        ),
        metadata_title=title,
        extracted_text=(
            f"{title}\nDOI: 10.1000/real-article\n"
            "1. Introduction\nWe examine electrocatalysis (see Table S1 and Figure S1)."
        ),
        first_page_text=(
            f"{title}\nDOI: 10.1000/real-article\n"
            "1. Introduction\nWe examine electrocatalysis (see Table S1)."
        ),
        page_texts=(
            f"{title}\nDOI: 10.1000/real-article\n1. Introduction\nSee Table S1.",
            "Results and Discussion referencing Figure S1.",
        ),
    )
    main_res = validate_paper_identity(
        target_doi="10.1000/real-article",
        source_url="https://example.org/article.pdf",
        expected_title=title,
        inspection=main_insp,
    )
    assert main_res.status == IdentityStatus.MATCH
    assert main_res.document_role == DocumentRole.ARTICLE
