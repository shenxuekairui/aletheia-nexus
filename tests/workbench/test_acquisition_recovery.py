"""Retry actual unsuccessful scope; retain old evidence and resume real mains."""

import json
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from aletheia_nexus.content.gate import sha256_file, validate_parser_input
from aletheia_nexus.core.artifact_paths import acquisition_sidecar_path
from aletheia_nexus.core.paper_request import PaperRequest
from aletheia_nexus.workbench.acquisition import AcquisitionService, normalize_request
from aletheia_nexus.workbench.acquisition_recovery import (
    recovery_checkpoint,
    recovery_preview,
    recovery_requests,
)
from aletheia_nexus.workbench.acquisition_workflow import AcquisitionPostprocessor
from aletheia_nexus.workbench.library import LibraryService


def verified(service, request, width=200):
    """Deterministic PDF/source fixture, not a publisher identity acceptance."""
    path = (
        service.root / (request.folder or "") / (request.doi.rsplit("/", 1)[1] + ".pdf")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=200)
    writer.add_metadata({"/Title": request.title or request.doi})
    with path.open("wb") as handle:
        writer.write(handle)
    sidecar = acquisition_sidecar_path(path)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/acquisition-record/v1",
                "status": "VERIFIED",
                "target": {"doi": request.doi, "expected_title": request.title},
                "retrieval": {"sha256": sha256_file(path)},
                "pdf_validation": {"valid_pdf": True, "page_count": 1},
                "identity_validation": {"status": "MATCH", "document_role": "ARTICLE"},
            }
        ),
        encoding="utf-8",
    )
    source = validate_parser_input(path)
    return path, {
        "doi": request.doi,
        "status": "VERIFIED",
        "verified_path": str(path),
        "sha256": source.pdf_sha256,
        "sidecar_sha256": source.sidecar_sha256,
    }


def original_job(service, requests, records, items=(), *, include_si=True):
    checkpoint = service.state_dir / "original.checkpoint.json"
    checkpoint.write_text(
        json.dumps(
            {"schema": "aletheia-nexus/access-batch-checkpoint/v1", "records": records}
        ),
        encoding="utf-8",
    )
    return {
        "id": "previous",
        "label": "原批次",
        "kind": "acquisition",
        "status": "PARTIAL",
        "parameters": {
            "library": str(service.root),
            "requests": [asdict(r) for r in requests],
            "options": {"include_si": include_si, "bulk_interval": 0},
            "postprocess": {"title_translation": {"enabled": True, "consent": True}},
        },
        "records": [],
        "result": {"checkpoint": str(checkpoint), "items": list(items)},
    }


@pytest.fixture
def service(tmp_path):
    library = LibraryService(
        tmp_path / "library", reference_roots=[tmp_path / "workspace"]
    )
    return AcquisitionService(library.root, tmp_path / "workspace", library=library)


def test_mixed_retry_scope_keeps_directory_tags_and_excludes_complete(service):
    done = PaperRequest(doi="10.1000/done", folder="已有分类", tags=("保留",))
    failed = PaperRequest(doi="10.1000/failed", folder="新分类", tags=())
    pending = PaperRequest(doi="10.1000/pending", folder=None, tags=("待读",))
    _, record = verified(service, done)
    job = original_job(
        service,
        [done, failed, pending],
        {done.batch_key: record},
        [
            {"request": asdict(done), "status": "VERIFIED"},
            {"request": asdict(failed), "status": "EXHAUSTED"},
        ],
        include_si=False,
    )
    original = deepcopy(job)
    preview = recovery_preview(job, service)
    assert [r["category"] for r in preview["rows"]] == [
        "COMPLETE",
        "MAIN_FAILED",
        "NOT_STARTED",
    ]
    assert [r["selected"] for r in preview["rows"]] == [False, True, True]
    chosen = recovery_requests(preview, [failed.batch_key, pending.batch_key])
    assert chosen == [asdict(failed), asdict(pending)]
    assert chosen[0]["tags"] == () and chosen[1]["folder"] is None
    assert job == original
    with pytest.raises(ValueError, match="完整完成"):
        recovery_requests(preview, [done.batch_key])


def test_si_retry_uses_actual_native_checkpoint_resume_without_main_fetch(
    service, monkeypatch
):
    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.workbench import supplements

    request = PaperRequest(doi="10.1000/si", folder="分类", tags=("保留",))
    pdf, record = verified(service, request)
    job = original_job(
        service,
        [request],
        {request.batch_key: record},
        [{"request": asdict(request), "status": "VERIFIED", "si_status": "PARTIAL"}],
    )
    checkpoint = Path(job["result"]["checkpoint"])
    before = (
        checkpoint.read_bytes(),
        pdf.read_bytes(),
        acquisition_sidecar_path(pdf).read_bytes(),
    )
    preview = recovery_preview(job, service)
    assert preview["rows"][0]["category"] == "SI_INCOMPLETE"
    assert preview["rows"][0]["main_verified"] is True
    copied = recovery_checkpoint(preview, service)
    monkeypatch.setattr(
        batch,
        "_acquire_item",
        lambda *a, **k: pytest.fail("Verified main must resume, not fetch"),
    )
    calls = []
    monkeypatch.setattr(
        supplements,
        "acquire_supplements",
        lambda source, *a, **k: (
            calls.append(source) or {"status": "COMPLETED", "items": []}
        ),
    )
    report = service.run(
        recovery_requests(preview, [request.batch_key]),
        preview["options"],
        checkpoint_path=copied,
    )
    assert report["status"] == "COMPLETED"
    assert report["items"][0]["resumed"] is True and report["items"][0]["attempts"] == 0
    assert calls == [pdf]
    assert (
        checkpoint.read_bytes(),
        pdf.read_bytes(),
        acquisition_sidecar_path(pdf).read_bytes(),
    ) == before


def test_failed_checkpoint_really_reenters_native_fetch_only_for_chosen_failure(
    service, monkeypatch
):
    from aletheia_nexus.acquire.access import batch

    failed = PaperRequest(doi="10.1000/failure", folder="分类", tags=("保留",))
    unselected = PaperRequest(doi="10.1000/not-chosen")
    job = original_job(
        service,
        [failed, unselected],
        {failed.batch_key: {"status": "EXHAUSTED", "doi": failed.doi, "attempts": 1}},
        [{"request": asdict(failed), "status": "EXHAUSTED"}],
        include_si=False,
    )
    checkpoint = Path(job["result"]["checkpoint"])
    before = checkpoint.read_bytes()
    preview = recovery_preview(job, service)
    copied = recovery_checkpoint(preview, service)
    entered = []

    def fetch(request, **kwargs):
        entered.append(request)
        raise RuntimeError("deterministic offline retry boundary")

    monkeypatch.setattr(batch, "_acquire_item", fetch)
    report = service.run(
        recovery_requests(preview, [failed.batch_key]),
        preview["options"],
        checkpoint_path=copied,
    )
    assert entered == [failed]
    assert len(report["items"]) == 1 and report["items"][0]["attempts"] == 1
    assert report["items"][0]["status"] == "RUNNER_ERROR"
    assert report["items"][0]["resumed"] is False
    assert checkpoint.read_bytes() == before


def test_moved_main_is_previewed_at_current_location_and_native_adapter_relocates(
    service, monkeypatch
):
    from aletheia_nexus.acquire.access import batch

    request = PaperRequest(doi="10.1000/moved", folder="原分类", tags=("保留",))
    _, record = verified(service, request)
    job = original_job(
        service,
        [request],
        {request.batch_key: record},
        [{"request": asdict(request), "status": "VERIFIED", "si_status": "NOT_FOUND"}],
    )
    row = service.library.scan()["items"][0]
    service.library.execute_rename(
        service.library.preview_rename([row["id"]], "新名称", folder="新分类")
    )
    preview = recovery_preview(job, service)
    assert preview["rows"][0]["folder"] == "新分类"
    assert preview["rows"][0]["main_verified"] is True
    # Keep the original request/keys; the established adapter performs relocation.
    assert recovery_requests(preview, [request.batch_key])[0]["folder"] == "原分类"
    copied = recovery_checkpoint(preview, service)
    monkeypatch.setattr(
        batch, "_acquire_item", lambda *a, **k: pytest.fail("Moved main must resume")
    )
    options = {**preview["options"], "include_si": False}
    report = service.run(
        recovery_requests(preview, [request.batch_key]), options, checkpoint_path=copied
    )
    assert report["items"][0]["resumed"] is True
    assert Path(report["items"][0]["pdf"]).parent.name == "新分类"


def test_missing_checkpoint_never_trusts_old_verified_status(service):
    request = PaperRequest(doi="10.1000/missing")
    pdf, record = verified(service, request)
    job = original_job(
        service,
        [request],
        {request.batch_key: record},
        [
            {
                "request": asdict(request),
                "status": "VERIFIED",
                "pdf": str(pdf),
                "si_status": "FAILED",
            }
        ],
    )
    Path(job["result"]["checkpoint"]).unlink()
    row = recovery_preview(job, service)["rows"][0]
    assert row["category"] == "NEEDS_REVIEW" and row["can_retry"] is False
    assert row["main_verified"] is False


def test_invalid_source_and_forged_hash_cannot_claim_resumable_main(service):
    request = PaperRequest(doi="10.1000/forged")
    pdf, record = verified(service, request)
    sidecar = acquisition_sidecar_path(pdf)
    source = json.loads(sidecar.read_text())
    source["status"] = "FAILED"
    sidecar.write_text(json.dumps(source))
    record["sidecar_sha256"] = sha256_file(sidecar)
    job = original_job(
        service,
        [request],
        {request.batch_key: record},
        [{"request": asdict(request), "status": "VERIFIED"}],
    )
    row = recovery_preview(job, service)["rows"][0]
    assert row["main_verified"] is False and row["category"] == "NEEDS_REVIEW"


def test_completed_si_receipt_is_not_enough_when_attachment_bytes_are_missing(service):
    request = PaperRequest(doi="10.1000/attachment")
    _, record = verified(service, request)
    item = {
        "request": asdict(request),
        "status": "VERIFIED",
        "si_status": "COMPLETED",
        "supplements": {
            "items": [
                {
                    "status": "SAVED",
                    "path": str(service.root / "SI" / "missing.pdf"),
                    "sha256": "0" * 64,
                }
            ]
        },
    }
    row = recovery_preview(
        original_job(service, [request], {request.batch_key: record}, [item]), service
    )["rows"][0]
    assert row["category"] == "SI_INCOMPLETE" and row["selected"] is True


def test_interrupted_task_without_result_uses_records_and_real_checkpoint(service):
    request = PaperRequest(doi="10.1000/interrupted")
    _, record = verified(service, request)
    job = original_job(service, [request], {request.batch_key: record})
    job["checkpoint"] = job.pop("result")["checkpoint"]
    job["status"] = "INTERRUPTED"
    row = recovery_preview(job, service)["rows"][0]
    assert row["category"] == "SI_INCOMPLETE" and row["main_verified"] is True


def test_wrong_library_active_job_and_changed_checkpoint_are_rejected(service):
    request = PaperRequest(doi="10.1000/control")
    job = original_job(service, [request], {})
    preview = recovery_preview(job, service)
    Path(preview["checkpoint"]).write_text("{}")
    with pytest.raises(ValueError, match="发生变化"):
        recovery_checkpoint(preview, service)
    job["parameters"]["library"] = str(service.root.parent / "other")
    with pytest.raises(ValueError, match="另一文库"):
        recovery_preview(job, service)
    job["status"] = "RUNNING"
    with pytest.raises(ValueError, match="尚未结束"):
        recovery_preview(job, service)


@pytest.mark.parametrize("payload", [[], None, {"schema": "other", "records": {}}])
def test_malformed_history_checkpoint_is_actionable_and_never_used(service, payload):
    request = PaperRequest(doi="10.1000/malformed")
    job = original_job(service, [request], {})
    Path(job["result"]["checkpoint"]).write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="检查点格式无效"):
        recovery_preview(job, service)


def test_checked_zero_si_is_complete_by_default_and_manually_recheckable(service):
    request = PaperRequest(doi="10.1000/checked-no-si", folder="分类")
    _, record = verified(service, request)
    checked_item = {
        "request": asdict(request),
        "status": "VERIFIED",
        "si_status": "SI_NOT_FOUND",
        "supplements": {
            "status": "SI_NOT_FOUND",
            "truncated": False,
            "inventory": {"discovery": {"status": "CHECKED", "issues": []}},
        },
    }
    job = original_job(service, [request], {request.batch_key: record}, [checked_item])
    preview = recovery_preview(job, service)
    row = preview["rows"][0]
    assert row["category"] == "COMPLETE"
    assert row["can_retry"] is False
    assert row["selected"] is False
    with pytest.raises(ValueError, match="完整完成"):
        recovery_requests(preview, [request.batch_key])

    manual = recovery_preview(job, service, force_recheck_si=True)
    mrow = manual["rows"][0]
    assert mrow["category"] == "COMPLETE"
    assert mrow["can_retry"] is True
    assert mrow["selected"] is False
    assert recovery_requests(manual, [request.batch_key]) == [asdict(request)]

    incomplete_item = {
        "request": asdict(request),
        "status": "VERIFIED",
        "si_status": "SI_NOT_FOUND",
        "supplements": {
            "status": "SI_NOT_FOUND",
            "truncated": False,
            "inventory": {
                "discovery": {"status": "INCOMPLETE", "issues": [{"reason": "FAILED"}]}
            },
        },
    }
    inc_job = original_job(
        service, [request], {request.batch_key: record}, [incomplete_item]
    )
    inc_row = recovery_preview(inc_job, service)["rows"][0]
    assert inc_row["category"] == "SI_INCOMPLETE"
    assert inc_row["can_retry"] is True
    assert inc_row["selected"] is True


def _recovery_valid_mp4() -> bytes:
    import struct

    def box(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", 8 + len(payload)) + tag + payload

    return (
        box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
        + box(b"moov", b"\x00" * 16)
        + box(b"mdat", b"\x00" * 16)
    )


def _recovery_valid_rar5() -> bytes:
    import struct
    import zlib

    def vint(value: int) -> bytes:
        out = bytearray()
        while True:
            c = value & 0x7F
            value >>= 7
            if value:
                out.append(c | 0x80)
            else:
                out.append(c)
                return bytes(out)

    def block(head_type: int, flags: int = 0, payload: bytes = b"") -> bytes:
        body = vint(head_type) + vint(flags) + payload
        crc_region = vint(len(body)) + body
        return struct.pack("<I", zlib.crc32(crc_region) & 0xFFFFFFFF) + crc_region

    return b"Rar!\x1a\x07\x01\x00" + block(1, 0, b"\x00") + block(5, 0)


def _recovery_ref_only_zip() -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            "pointer.html",
            '<p>Supplementary material is hosted at <a href="https://repository.example/si">repo</a></p>',
        )
    return buf.getvalue()


@pytest.mark.parametrize(
    "case,filename,body",
    [
        ("corrupt_mp4", "si-01.mp4", b"AUDIT_SYNTHETIC_NOT_A_MOVIE"),
        ("truncated_rar", "si-02.rar", b"Rar!\x1a\x07\x01\x00"),
        ("corrupt_zip", "si-03.zip", b"not a zip archive"),
        ("reference_zip", "si-04.zip", _recovery_ref_only_zip()),
        ("unsupported_ext", "si-05.exe", b"MZstub"),
        ("symlink_pdf", "si-06.pdf", None),
    ],
)
def test_recovery_preview_rejects_legacy_corrupt_and_symlinked_si_without_mutation(
    service, monkeypatch, case, filename, body
):
    from an_testkit.pdf import pdf_bytes

    request = PaperRequest(doi=f"10.1000/legacy-{case}", folder="分类")
    _, record = verified(service, request)
    si_dir = service.root / "分类" / "SI"
    si_dir.mkdir(parents=True, exist_ok=True)
    si_path = si_dir / filename
    raw = pdf_bytes(title="Linked SI") if body is None else body
    si_path.write_bytes(raw)
    if case == "symlink_pdf":
        original_is_symlink = Path.is_symlink
        monkeypatch.setattr(
            Path,
            "is_symlink",
            lambda self: self == si_path or original_is_symlink(self),
        )
    item = {
        "request": asdict(request),
        "status": "VERIFIED",
        "si_status": "COMPLETED",
        "supplements": {
            "items": [
                {
                    "status": "SAVED",
                    "path": str(si_path),
                    "sha256": sha256_file(si_path),
                }
            ]
        },
    }
    row = recovery_preview(
        original_job(service, [request], {request.batch_key: record}, [item]), service
    )["rows"][0]
    assert row["category"] == "SI_INCOMPLETE"
    assert row["can_retry"] is True
    assert row["selected"] is True
    assert si_path.read_bytes() == raw


def test_recovery_preview_accepts_valid_legacy_non_pdf_and_pdf_si_as_complete(service):
    import io
    import zipfile

    from an_testkit.pdf import pdf_bytes

    request = PaperRequest(doi="10.1000/legacy-valid-complete", folder="分类")
    _, record = verified(service, request)
    si_dir = service.root / "分类" / "SI"
    si_dir.mkdir(parents=True, exist_ok=True)

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as archive:
        archive.writestr("data.csv", "a,b\n1,2\n")

    files = {
        "si-01.mp4": _recovery_valid_mp4(),
        "si-02.rar": _recovery_valid_rar5(),
        "si-03.pdf": pdf_bytes(title="Valid SI"),
        "si-04.zip": zip_buf.getvalue(),
    }
    saved_items = []
    for name, raw in files.items():
        path = si_dir / name
        path.write_bytes(raw)
        saved_items.append(
            {"status": "SAVED", "path": str(path), "sha256": sha256_file(path)}
        )

    item = {
        "request": asdict(request),
        "status": "VERIFIED",
        "si_status": "COMPLETED",
        "supplements": {"truncated": False, "items": saved_items},
    }
    row = recovery_preview(
        original_job(service, [request], {request.batch_key: record}, [item]), service
    )["rows"][0]
    assert row["category"] == "COMPLETE"
    assert row["can_retry"] is False
    assert row["selected"] is False
    for name, raw in files.items():
        assert (si_dir / name).read_bytes() == raw


def test_recovery_preview_extracts_flat_top_level_options_and_lineage_with_cycle_guard(
    service,
):
    request = PaperRequest(doi="10.1000/flat-opts", folder="分类")
    pdf, record = verified(service, request)
    ckpt = service.state_dir / "checkpoints" / "flat.checkpoint.json"
    ckpt.parent.mkdir(parents=True, exist_ok=True)
    ckpt.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/access-batch-checkpoint/v1",
                "records": {request.batch_key: record},
            }
        ),
        encoding="utf-8",
    )
    job_root = {
        "id": "job-root",
        "kind": "acquisition",
        "status": "CANCELLED",
        "resume_of": None,
        "parameters": {
            "library": str(service.root),
            "requests": [asdict(request)],
            "include_si": False,
            "bulk_interval": 0.0,
            "allow_fake_ip": True,
            "browser_enabled": True,
            "public_only": False,
            "checkpoint": str(ckpt),
        },
        "records": [
            {"item_id": request.key, "status": "VERIFIED", "request": asdict(request)}
        ],
        "result": None,
    }
    job_hop2 = {
        "id": "job-hop2",
        "kind": "acquisition",
        "status": "FAILED",
        "resume_of": "job-root",
        "parameters": job_root["parameters"],
        "records": [],
        "result": None,
    }
    job_hop3 = {
        "id": "job-hop3",
        "kind": "acquisition",
        "status": "CANCELLED",
        "resume_of": "job-hop2",
        "parameters": job_root["parameters"],
        "records": [],
        "result": None,
    }
    store = {"job-root": job_root, "job-hop2": job_hop2, "job-hop3": job_hop3}

    preview = recovery_preview(job_hop3, service, job_lookup=store.get)
    assert preview["options"]["include_si"] is False
    assert preview["options"]["allow_fake_ip"] is True
    assert preview["options"]["browser_enabled"] is True
    assert preview["source_job_id"] == "job-hop3"
    assert preview["lineage_root_id"] == "job-root"
    assert preview["checkpoint"] == str(ckpt.resolve())
    assert preview["rows"][0]["main_verified"] is True
    assert preview["rows"][0]["category"] == "COMPLETE"
    assert pdf.is_file()

    # Cycle guard on malformed resume_of chains
    cyc_a = {**job_hop2, "id": "cyc-a", "resume_of": "cyc-b"}
    cyc_b = {**job_hop2, "id": "cyc-b", "resume_of": "cyc-a"}
    cyc_store = {"cyc-a": cyc_a, "cyc-b": cyc_b}
    cyc_preview = recovery_preview(cyc_a, service, job_lookup=cyc_store.get)
    assert cyc_preview["lineage_root_id"] in {"cyc-a", "cyc-b"}


def test_recovery_preview_rejects_tampered_unverified_out_of_root_and_doi_mismatch(
    service, monkeypatch, tmp_path
):
    from an_testkit.pdf import write_pdf

    # 1. Tampered PDF bytes
    req_tamper = PaperRequest(doi="10.1000/tamper", folder="分类")
    pdf_t, rec_t = verified(service, req_tamper)
    pdf_t.write_bytes(b"%PDF-1.4\ntampered")

    # 2. Local-declared (not acquisition_verified)
    req_local = PaperRequest(doi="10.1000/local-only", folder="分类")
    pdf_l, rec_l = verified(service, req_local)
    sidecar_l = acquisition_sidecar_path(pdf_l)
    payload_l = json.loads(sidecar_l.read_text(encoding="utf-8"))
    payload_l["schema"] = "aletheia-nexus/local-document/v1"
    payload_l["status"] = "REGISTERED"
    payload_l["identity_validation"]["status"] = "DECLARED"
    sidecar_l.write_text(json.dumps(payload_l), encoding="utf-8")
    rec_l["sidecar_sha256"] = sha256_file(sidecar_l)

    # 3. Out-of-root path in checkpoint
    req_outside = PaperRequest(doi="10.1000/outside", folder="分类")
    outside_pdf = tmp_path / "outside.pdf"
    write_pdf(outside_pdf)
    rec_o = {
        "doi": req_outside.doi,
        "status": "VERIFIED",
        "verified_path": str(outside_pdf),
        "sha256": sha256_file(outside_pdf),
        "sidecar_sha256": "0" * 64,
    }

    # 4. DOI mismatch between request and sidecar
    req_doi = PaperRequest(doi="10.1000/expected-doi", folder="分类")
    pdf_d, rec_d = verified(
        service, PaperRequest(doi="10.1000/actual-other-doi", folder="分类")
    )
    assert pdf_d.is_file()

    # 5. Symlink inside root pointing outside root
    req_sym = PaperRequest(doi="10.1000/symlink", folder="分类")
    sym_target = service.root / "分类" / "symlink.pdf"
    sym_target.parent.mkdir(parents=True, exist_ok=True)
    sym_target.write_bytes(b"%PDF-1.4\nplaceholder")
    rec_sym = {
        "doi": req_sym.doi,
        "status": "VERIFIED",
        "verified_path": str(sym_target),
        "sha256": sha256_file(sym_target),
        "sidecar_sha256": "0" * 64,
    }
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda p: p == sym_target or orig_is_symlink(p),
    )

    reqs = [req_tamper, req_local, req_outside, req_doi, req_sym]
    records = {
        req_tamper.batch_key: rec_t,
        req_local.batch_key: rec_l,
        req_outside.batch_key: rec_o,
        req_doi.batch_key: rec_d,
        req_sym.batch_key: rec_sym,
    }
    items = [{"request": asdict(r), "status": "VERIFIED"} for r in reqs]
    job = original_job(service, reqs, records, items, include_si=False)
    preview = recovery_preview(job, service)
    assert all(row["main_verified"] is False for row in preview["rows"])


def test_recovery_checkpoint_custom_path_and_containment(service):
    request = PaperRequest(doi="10.1000/custom-ckpt", folder="分类")
    _, record = verified(service, request)
    job = original_job(
        service,
        [request],
        {request.batch_key: record},
        [{"request": asdict(request), "status": "VERIFIED", "si_status": "FAILED"}],
    )
    preview = recovery_preview(job, service)
    target = service.state_dir / "checkpoints" / "child-123.checkpoint.json"
    out = recovery_checkpoint(preview, service, checkpoint_path=target)
    assert Path(out) == target.resolve()
    assert target.is_file()

    with pytest.raises(ValueError, match="获取工作区"):
        recovery_checkpoint(
            preview, service, checkpoint_path=service.state_dir.parent / "escape.json"
        )


def test_si_only_postprocess_keeps_existing_name_and_source_bytes(
    tmp_path, monkeypatch
):
    incoming = tmp_path / "用户整理的短名称.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with incoming.open("wb") as handle:
        writer.write(handle)
    library = LibraryService(tmp_path / "library")
    paper = library.import_pdf(
        incoming, title="Long original scholarly title", folder="分类"
    )
    request = {"doi": "10.1000/si-only", "folder": "原分类"}
    # This test isolates the postprocessing boundary: acquisition source gates
    # and checkpoint reuse have independent native integration coverage.
    row = {"status": "VERIFIED", "pdf": paper["pdf_path"], "request": request}

    def run(*args, on_item=None, **kwargs):
        return {
            "status": "COMPLETED",
            "items": [on_item(row) or row if on_item else row],
        }

    processor = AcquisitionPostprocessor(
        SimpleNamespace(
            library=library,
            acquisition=SimpleNamespace(run=run),
        )
    )
    before_pdf = incoming.read_bytes()
    before_source = Path(paper["sidecar_path"]).read_bytes()

    def must_not_rename(*_args, **_kwargs):
        raise AssertionError("SI-only retry would undo the existing physical filename")

    monkeypatch.setattr(library, "preview_rename", must_not_rename)
    postprocess = {
        "template": "{year}-{journal}-{title_zh}",
        "preserve_existing_names_for": [normalize_request(request).key],
    }
    report = processor.worker([request], {"include_si": True}, postprocess)(
        SimpleNamespace(progress=lambda *a, **k: None)
    )
    assert report["status"] == "COMPLETED"
    assert Path(paper["pdf_path"]).name == incoming.name
    assert Path(paper["pdf_path"]).read_bytes() == before_pdf
    assert Path(paper["sidecar_path"]).read_bytes() == before_source


def test_preserve_existing_names_for_accepts_doi_and_canonical_path_aliases(
    tmp_path, monkeypatch
):
    incoming = tmp_path / "已改名论文.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with incoming.open("wb") as handle:
        writer.write(handle)
    library = LibraryService(tmp_path / "library")
    paper = library.import_pdf(incoming, title="Renamed Title", folder="分类")
    request = {"doi": "10.1000/si-alias", "folder": "原分类"}

    def must_not_rename(*_args, **_kwargs):
        raise AssertionError("preserve_existing_names_for alias must block rename")

    monkeypatch.setattr(library, "preview_rename", must_not_rename)
    for alias in (paper["pdf_path"], "10.1000/si-alias", paper["id"]):
        row = {"status": "VERIFIED", "pdf": paper["pdf_path"], "request": request}

        def run(*args, on_item=None, _row=row, **kwargs):
            return {
                "status": "COMPLETED",
                "items": [on_item(_row) or _row if on_item else _row],
            }

        processor = AcquisitionPostprocessor(
            SimpleNamespace(library=library, acquisition=SimpleNamespace(run=run))
        )
        report = processor.worker(
            [request],
            {"include_si": False},
            {
                "template": "{year}-{title_zh}",
                "preserve_existing_names_for": [alias],
            },
        )(SimpleNamespace(progress=lambda *a, **k: None))
        assert report["status"] == "COMPLETED"
        assert Path(paper["pdf_path"]).name == incoming.name
