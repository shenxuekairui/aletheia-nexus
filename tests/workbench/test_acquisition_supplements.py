import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.content.local import register_local_pdf
from aletheia_nexus.workbench.supplements import (
    acquire_supplements,
    discover_attachments,
)

DOI = "10.1000/main"
URL = "https://www.nature.com/articles/test"
HTML = f'''<html><head><meta name="citation_doi" content="{DOI}"><meta name="citation_title" content="Research main"></head><body>
<a href="/files/supplement.pdf">Supplementary Information</a>
<a href="https://static-content.springer-cdn.com/files/data.csv">Supplementary Data 2</a>
<a href="/files/review.pdf">Peer Review File</a>
<a href="/files/report.pdf">Reporting Summary</a>
<a href="/files/source.csv">Source Data</a>
<a href="https://evil.example/data.pdf">Supplementary Information</a>
<a href="/files/main.pdf">Download article PDF</a>
</body></html>'''


def pdf_bytes(tmp_path, name, width=100):
    pdf = tmp_path / name
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=100)
    with pdf.open("wb") as handle:
        writer.write(handle)
    return pdf.read_bytes()


def test_discovery_requires_sole_scholarly_doi_and_separates_roles():
    found = discover_attachments(HTML, URL, doi=DOI)
    assert [a["role"] for a in found["items"]] == [
        "SUPPLEMENT",
        "SUPPLEMENT",
        "PEER_REVIEW",
        "REPORTING_SUMMARY",
        "SOURCE_DATA",
    ]
    assert len(found["excluded"]) == 1
    assert (
        discover_attachments(HTML.replace(DOI, "10.1000/other"), URL, doi=DOI)["status"]
        == "IDENTITY_NOT_CONFIRMED"
    )
    dual = HTML.replace(
        "</head>", '<meta name="citation_doi" content="10.1000/other"></head>'
    )
    assert discover_attachments(dual, URL, doi=DOI)["items"] == []
    blocked = HTML.replace("<body>", "<body>Verify you are human CAPTCHA")
    assert (
        discover_attachments(blocked, URL, doi=DOI)["status"] == "INTERACTION_REQUIRED"
    )


def test_si_shared_folder_independent_provenance_dedup_and_partial_failure(tmp_path):
    main = tmp_path / "分类" / "2026-中文主文.pdf"
    main.parent.mkdir()
    main.write_bytes(pdf_bytes(tmp_path, "main-source.pdf"))
    register_local_pdf(main, output_dir=main.parent, title="Research main", doi=DOI)
    source = validate_parser_input(main)
    original = source.sidecar_path.read_bytes()
    si_pdf = pdf_bytes(tmp_path, "si-source.pdf", 120)
    calls, registrations = [], []

    def page_fetch(url, **kwargs):
        return SimpleNamespace(text=HTML, final_url=URL, body_truncated=False)

    def file_fetch(url, output_dir, **kwargs):
        calls.append(url)
        body = (
            si_pdf
            if url.endswith("supplement.pdf")
            else b"<!doctype html><html>Login required</html>"
            if url.endswith("report.pdf")
            else b"condition,value\na,1\n"
        )
        temporary = Path(output_dir) / f".{len(calls)}.part"
        temporary.write_bytes(body)
        return SimpleNamespace(
            local_path=temporary, sha256=hashlib.sha256(body).hexdigest(), final_url=url
        )

    library = SimpleNamespace(
        register_attachment=lambda *args, **kw: registrations.append((args, kw))
    )
    result = acquire_supplements(
        main,
        library=library,
        include_peer_review=True,
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert result["status"] == "PARTIAL"
    assert source.sidecar_path.read_bytes() == original
    saved = [item for item in result["items"] if item["status"] == "SAVED"]
    assert {Path(item["path"]).parent for item in saved} == {main.parent / "SI"}
    assert all(Path(item["path"]).stem.startswith(main.stem + "__") for item in saved)
    supplement = next(item for item in saved if item["path"].endswith(".pdf"))
    validated = validate_parser_input(supplement["path"])
    assert validated.document_role == "SUPPLEMENT"
    assert validated.identity_basis == "local_declared"
    assert validated.parent["pdf_sha256"] == sha256_file(main)
    assert (
        json.loads(Path(supplement["source_record"]).read_text("utf-8"))["parent"][
            "article_id"
        ]
        == source.article_id
    )
    assert len(registrations) == len(saved)
    first_calls = len(calls)
    second = acquire_supplements(
        main,
        library=library,
        include_peer_review=True,
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert sum(item["status"] == "REUSED" for item in second["items"]) == len(saved)
    assert len(calls) == first_calls + 2  # Only the two invalid PDF attachments retry.


@pytest.mark.parametrize(
    "case,expected",
    [
        ("blocked", "FAILED"),
        ("wrong_identity", "FAILED"),
        ("empty_official_page", "SI_NOT_FOUND"),
    ],
)
def test_si_discovery_failure_is_not_reported_as_absent(tmp_path, case, expected):
    main = tmp_path / "main.pdf"
    main.write_bytes(pdf_bytes(tmp_path, "source.pdf"))
    register_local_pdf(main, output_dir=tmp_path, title="Research main", doi=DOI)
    before = (main.read_bytes(), validate_parser_input(main).sidecar_path.read_bytes())

    def page_fetch(url, **kwargs):
        if case == "blocked":
            raise RuntimeError("access blocked")
        html = f'<meta name="citation_doi" content="{DOI if case == "empty_official_page" else "10.1000/other"}">'
        return SimpleNamespace(text=html, final_url=URL, body_truncated=False)

    result = acquire_supplements(
        main,
        page_urls=[URL],
        page_fetch=page_fetch,
        file_fetch=lambda *a, **k: pytest.fail("No verified attachment was discovered"),
    )
    assert result["status"] == expected
    assert bool(result["errors"]) is (expected == "FAILED")
    assert before == (
        main.read_bytes(),
        validate_parser_input(main).sidecar_path.read_bytes(),
    )
    # P2-04: Zero SI attachment files delivered, and SI/json/*.si-inventory.json
    # records the discovery outcome explicitly instead of staying absent.
    si_dir = tmp_path / "SI"
    assert [
        p.relative_to(si_dir).as_posix() for p in si_dir.rglob("*") if p.is_file()
    ] == ["json/main.si-inventory.json"]
    inv_path = Path(result["inventory_path"])
    assert inv_path == si_dir / "json" / "main.si-inventory.json"
    inv_payload = json.loads(inv_path.read_text("utf-8"))
    assert inv_payload["schema"] == "aletheia-nexus/supplement-inventory/v1"
    assert inv_payload["article_completeness"] == "UNCONFIRMED"
    assert inv_payload["counts"]["delivered_candidates"] == 0
    assert inv_payload["counts"]["unique_delivered_files"] == 0
    assert inv_payload["delivery"]["status"] == "NOT_DELIVERED"
    if expected == "FAILED":
        assert inv_payload["discovery"]["status"] == "INCOMPLETE"
        assert inv_payload["discovery"]["issues"]
        assert not any(
            s["id"] == "article" and s["status"] in {"DISCOVERED", "NOT_FOUND"}
            for s in inv_payload["sources"]
        )
    else:
        assert any(
            s["id"] == "article" and s["status"] == "NOT_FOUND"
            for s in inv_payload["sources"]
        )


def test_si_symlink_directory_rejected_before_network(tmp_path):
    main = tmp_path / "main.pdf"
    main.write_bytes(pdf_bytes(tmp_path, "source.pdf"))
    register_local_pdf(main, output_dir=tmp_path, title="Research main", doi=DOI)
    outside = tmp_path / "other"
    outside.mkdir()
    try:
        (tmp_path / "SI").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises(ValueError, match="unsafe_SI_directory"):
        acquire_supplements(
            main, page_fetch=lambda *a, **k: pytest.fail("network must not run")
        )


def test_coupled_si_excludes_peer_review_by_default_dedups_by_role_sha256_and_writes_inventory(
    tmp_path,
):
    main = tmp_path / "main.pdf"
    main.write_bytes(pdf_bytes(tmp_path, "main.pdf"))
    register_local_pdf(main, output_dir=tmp_path, title="Research main", doi=DOI)
    si_body = pdf_bytes(tmp_path, "si.pdf", 120)
    calls = []

    html = f'''<html><head><meta name="citation_doi" content="{DOI}"></head><body>
    <a href="/files/si-a.pdf">Supplementary Information A</a>
    <a href="/files/si-b.pdf">Supplementary Information B</a>
    <a href="/files/review.pdf">Peer Review File</a>
    </body></html>'''

    def file_fetch(url, output_dir, **kwargs):
        calls.append(url)
        temporary = Path(output_dir) / f".{len(calls)}.part"
        temporary.write_bytes(si_body)
        return SimpleNamespace(
            local_path=temporary,
            sha256=hashlib.sha256(si_body).hexdigest(),
            final_url=url,
        )

    result = acquire_supplements(
        main,
        page_urls=[URL],
        page_fetch=lambda *a, **k: SimpleNamespace(
            text=html, final_url=URL, body_truncated=False
        ),
        file_fetch=file_fetch,
    )
    assert result["status"] == "COMPLETED"
    assert len(result["items"]) == 1
    assert result["items"][0]["status"] == "SAVED"
    assert all("review.pdf" not in u for u in calls)
    assert any(d.get("status") == "PEER_REVIEW_EXCLUDED" for d in result["diagnostics"])
    assert any(
        d.get("status") == "DUPLICATE_ATTACHMENT_CONTENT" for d in result["diagnostics"]
    )
    inv_path = Path(result["inventory_path"])
    assert inv_path == tmp_path / "SI" / "json" / "main.si-inventory.json"
    assert inv_path.is_file()
    inv_payload = json.loads(inv_path.read_text("utf-8"))
    assert inv_payload["schema"] == "aletheia-nexus/supplement-inventory/v1"
    statuses = [e["delivery"]["status"] for e in inv_payload["entries"]]
    assert statuses == ["SAVED", "REUSED", "EXCLUDED"]
