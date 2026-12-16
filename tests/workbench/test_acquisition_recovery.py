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


# ---------------------------------------------------------------------------
# R6: Shared SI delivery evidence verification, isolation, and rename reconciliation
# ---------------------------------------------------------------------------


def _acquire_real_offline_si(
    pdf_path: Path, doi: str, library: LibraryService, *, suffix: str = "a.csv"
):
    from types import SimpleNamespace

    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.supplements import acquire_supplements

    orig_pmc = supplement_repositories.discover_pmc_attachments
    orig_fig = supplement_figshare.discover_publisher_attachments
    supplement_repositories.discover_pmc_attachments = lambda *_a, **_k: {
        "status": "NOT_SUPPORTED",
        "items": [],
    }
    supplement_figshare.discover_publisher_attachments = lambda **_k: {
        "status": "NOT_FOUND",
        "items": [],
        "errors": [],
        "diagnostics": [],
    }
    try:
        html = (
            f'<html><head><meta name="citation_doi" content="{doi}"></head>'
            f'<body><a href="/files/{suffix}">Supplementary Data 1</a></body></html>'
        )
        file_calls: list[str] = []

        def page_fetch(*_a, **_k):
            return SimpleNamespace(
                text=html,
                final_url="https://www.nature.com/articles/r6-test",
                redirects=(),
                body_truncated=False,
            )

        def file_fetch(url, output_dir, **_k):
            file_calls.append(url)
            part = Path(output_dir) / f".r6-{suffix}.part"
            part.write_text(f"k,v\n{doi},1\n", encoding="utf-8")
            return SimpleNamespace(
                local_path=part,
                sha256=sha256_file(part),
                final_url=url,
                content_type="text/csv",
            )

        res = acquire_supplements(
            pdf_path,
            library=library,
            page_urls=["https://www.nature.com/articles/r6-test"],
            page_fetch=page_fetch,
            file_fetch=file_fetch,
        )
        return res, file_calls
    finally:
        supplement_repositories.discover_pmc_attachments = orig_pmc
        supplement_figshare.discover_publisher_attachments = orig_fig


@pytest.mark.parametrize(
    ("mutation", "expected_category", "expected_retry"),
    [
        ("missing_receipt", "NEEDS_REVIEW", False),
        ("wrong_parent_doi", "NEEDS_REVIEW", False),
        ("missing_inventory", "SI_INCOMPLETE", True),
        ("missing_file", "SI_INCOMPLETE", True),
    ],
)
def test_r6_evidence_mutations_classify_preview_strictly(
    service, mutation, expected_category, expected_retry
):
    request = PaperRequest(doi=f"10.1000/r6-{mutation}", folder="分类")
    pdf, record = verified(service, request)
    si_res, _ = _acquire_real_offline_si(pdf, request.doi, service.library)
    assert si_res["status"] == "COMPLETED"

    att = si_res["items"][0]
    receipt_path = Path(att["source_record"])
    delivered_path = Path(att["path"])
    inv_path = Path(si_res["inventory_path"])

    if mutation == "missing_receipt":
        receipt_path.unlink()
    elif mutation == "wrong_parent_doi":
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
        payload["parent"]["doi"] = "10.1000/other-paper-doi"
        receipt_path.write_text(json.dumps(payload), encoding="utf-8")
    elif mutation == "missing_inventory":
        inv_path.unlink()
    elif mutation == "missing_file":
        delivered_path.unlink()

    job = original_job(
        service,
        [request],
        {request.batch_key: record},
        [
            {
                "request": asdict(request),
                "status": "VERIFIED",
                "main_status": "VERIFIED",
                "si_status": "COMPLETED",
                "pdf": str(pdf),
                "supplements": si_res,
            }
        ],
    )
    row = recovery_preview(job, service)["rows"][0]
    assert row["category"] == expected_category
    assert row["can_retry"] is expected_retry
    assert row["selected"] is expected_retry


def test_r6_missing_inventory_rebuilds_without_redownload_and_composite_cases(service):
    # Case 1: valid file + valid receipt + missing inventory -> REBUILDABLE_INVENTORY -> rebuilds with 0 file fetches
    req_rebuild = PaperRequest(doi="10.1000/r6-rebuild", folder="分类1")
    pdf_r, rec_r = verified(service, req_rebuild)
    si_r, _ = _acquire_real_offline_si(
        pdf_r, req_rebuild.doi, service.library, suffix="rebuild.csv"
    )
    inv_r = Path(si_r["inventory_path"])
    inv_r.unlink()

    job_r = original_job(
        service,
        [req_rebuild],
        {req_rebuild.batch_key: rec_r},
        [
            {
                "request": asdict(req_rebuild),
                "status": "VERIFIED",
                "main_status": "VERIFIED",
                "si_status": "COMPLETED",
                "pdf": str(pdf_r),
                "supplements": si_r,
            }
        ],
    )
    preview_r = recovery_preview(job_r, service)
    row_r = preview_r["rows"][0]
    assert row_r["category"] == "SI_INCOMPLETE"
    assert row_r["can_retry"] is True
    assert row_r["selected"] is True

    rebuilt, file_calls = _acquire_real_offline_si(
        pdf_r, req_rebuild.doi, service.library, suffix="rebuild.csv"
    )
    assert rebuilt["status"] == "COMPLETED"
    assert file_calls == []
    assert Path(rebuilt["inventory_path"]).is_file()
    assert recovery_preview(job_r, service)["rows"][0]["category"] == "COMPLETE"

    # Case 2: composite valid-file-missing-receipt + valid-receipt-missing-file on two papers
    req_no_rec = PaperRequest(doi="10.1000/r6-comp-norec", folder="分类2")
    req_no_file = PaperRequest(doi="10.1000/r6-comp-nofile", folder="分类2")
    pdf_a, rec_a = verified(service, req_no_rec)
    pdf_b, rec_b = verified(service, req_no_file)
    si_a, _ = _acquire_real_offline_si(
        pdf_a, req_no_rec.doi, service.library, suffix="a.csv"
    )
    si_b, _ = _acquire_real_offline_si(
        pdf_b, req_no_file.doi, service.library, suffix="b.csv"
    )
    Path(si_a["items"][0]["source_record"]).unlink()
    Path(si_b["items"][0]["path"]).unlink()

    comp_job = original_job(
        service,
        [req_no_rec, req_no_file],
        {req_no_rec.batch_key: rec_a, req_no_file.batch_key: rec_b},
        [
            {
                "request": asdict(req_no_rec),
                "status": "VERIFIED",
                "main_status": "VERIFIED",
                "si_status": "COMPLETED",
                "pdf": str(pdf_a),
                "supplements": si_a,
            },
            {
                "request": asdict(req_no_file),
                "status": "VERIFIED",
                "main_status": "VERIFIED",
                "si_status": "COMPLETED",
                "pdf": str(pdf_b),
                "supplements": si_b,
            },
        ],
    )
    comp_rows = {
        r["request"]["doi"]: r for r in recovery_preview(comp_job, service)["rows"]
    }
    assert comp_rows[req_no_rec.doi]["category"] == "NEEDS_REVIEW"
    assert comp_rows[req_no_rec.doi]["can_retry"] is False
    assert comp_rows[req_no_file.doi]["category"] == "SI_INCOMPLETE"
    assert comp_rows[req_no_file.doi]["can_retry"] is True


def test_r6_shared_si_json_directory_isolates_sibling_receipt_tampering(service):
    req_a = PaperRequest(doi="10.1000/r6-shared-a", folder="共享目录")
    req_b = PaperRequest(doi="10.1000/r6-shared-b", folder="共享目录")
    pdf_a, rec_a = verified(service, req_a)
    pdf_b, rec_b = verified(service, req_b)
    si_a, _ = _acquire_real_offline_si(
        pdf_a, req_a.doi, service.library, suffix="a.csv"
    )
    si_b, _ = _acquire_real_offline_si(
        pdf_b, req_b.doi, service.library, suffix="b.csv"
    )

    # Tamper Paper B's receipt inside the shared 共享目录/SI/json/ folder
    rec_b_path = Path(si_b["items"][0]["source_record"])
    payload_b = json.loads(rec_b_path.read_text(encoding="utf-8"))
    payload_b["parent"]["doi"] = "10.1000/forged-b"
    rec_b_path.write_text(json.dumps(payload_b), encoding="utf-8")

    job = original_job(
        service,
        [req_a, req_b],
        {req_a.batch_key: rec_a, req_b.batch_key: rec_b},
        [
            {
                "request": asdict(req_a),
                "status": "VERIFIED",
                "main_status": "VERIFIED",
                "si_status": "COMPLETED",
                "pdf": str(pdf_a),
                "supplements": si_a,
            },
            {
                "request": asdict(req_b),
                "status": "VERIFIED",
                "main_status": "VERIFIED",
                "si_status": "COMPLETED",
                "pdf": str(pdf_b),
                "supplements": si_b,
            },
        ],
    )
    rows = {r["request"]["doi"]: r for r in recovery_preview(job, service)["rows"]}
    assert rows[req_a.doi]["category"] == "COMPLETE"
    assert rows[req_a.doi]["can_retry"] is False
    assert rows[req_b.doi]["category"] == "NEEDS_REVIEW"
    assert rows[req_b.doi]["can_retry"] is False


def test_r6_library_rename_updates_inventory_preserves_receipt_and_reuses_after_restart(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from an_testkit.workbench import wait_job, workbench_app_context

    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.models import MaximizedAcquisitionStatus
    from aletheia_nexus.workbench import supplements as wb_sup
    from aletheia_nexus.workbench.web.presenters.acquire_presenter import (
        AcquirePresenter,
    )

    # Part 1: workflow organize_paper/rename via acquisition_worker updates inventory_path & original_inventory_path
    with (
        workbench_app_context(tmp_path / "wf_rename") as app_ctx,
        monkeypatch.context() as mp,
    ):
        ctx = app_ctx.raw_context
        req_wf = PaperRequest(
            doi="10.1000/r6-wf-rename", title="Workflow Rename Paper", folder="初始"
        )
        pdf_wf, _rec_wf = verified(ctx.acquisition, req_wf)
        si_wf, _ = _acquire_real_offline_si(
            pdf_wf, req_wf.doi, ctx.library, suffix="wf.csv"
        )
        old_wf_inv = si_wf["inventory_path"]

        mp.setattr(
            batch,
            "_acquire_item",
            lambda *_a, **_k: SimpleNamespace(
                status=MaximizedAcquisitionStatus.VERIFIED,
                doi=req_wf.doi,
                verified_path=pdf_wf,
                verified_result=None,
                message="verified",
                base_result=None,
                elsevier_attempt=None,
                browser_attempts=(),
            ),
        )
        mp.setattr(wb_sup, "acquire_supplements", lambda *_a, **_k: si_wf)

        p = AcquirePresenter(app_ctx.lease)
        prev = p.build_preview(req_wf.doi, default_folder="初始")
        params = {
            **p.default_parameters(),
            "include_si": True,
            "public_only": True,
            "browser_enabled": False,
        }
        wf = {
            **p.default_workflow(),
            "auto_parse": False,
            "title_translation": {"enabled": False},
            "template": "归档-{title_original}",
        }
        job = p.submit_paper_acquisition(
            prev["rows"],
            prev["request_map"],
            default_folder="初始",
            parameters=params,
            workflow=wf,
        )
        done_job = wait_job(ctx.jobs, job["id"])
        assert done_job["status"] == "COMPLETED"
        done_item = done_job["result"]["items"][0]
        renamed_wf_pdf = Path(done_item["pdf"])
        assert renamed_wf_pdf.name.startswith("归档-")
        expected_wf_inv = (
            renamed_wf_pdf.parent
            / "SI"
            / "json"
            / f"{renamed_wf_pdf.stem}.si-inventory.json"
        )
        assert expected_wf_inv.is_file()
        assert (
            Path(done_item["supplements"]["inventory_path"]).resolve()
            == expected_wf_inv.resolve()
        )
        assert done_item["supplements"]["original_inventory_path"] == old_wf_inv

    # Part 2: manual library.rename after job completion -> cold restart -> COMPLETE & 0-download reuse
    lib1 = LibraryService(
        tmp_path / "library", reference_roots=[tmp_path / "workspace"]
    )
    svc1 = AcquisitionService(lib1.root, tmp_path / "workspace", library=lib1)

    request = PaperRequest(doi="10.1000/r6-rename", folder="旧目录")
    pdf, rec = verified(svc1, request)
    lib1.scan()
    si_res, _ = _acquire_real_offline_si(pdf, request.doi, lib1, suffix="rename.csv")
    old_receipt = Path(si_res["items"][0]["source_record"])
    old_receipt_sha = sha256_file(old_receipt)
    old_receipt_text = old_receipt.read_text(encoding="utf-8")

    lib_item = lib1.scan()["items"][0]
    assert len(lib_item["attachments"]) == 1, f"before rename: {lib_item}"
    ren_preview = lib1.preview_rename(
        [lib_item["id"]], "合法重命名文献", folder="新目录"
    )
    assert ren_preview["items"][0]["status"] == "READY", ren_preview["items"][0]
    lib1.execute_rename(ren_preview)

    renamed_row = lib1.scan()["items"][0]
    assert len(renamed_row["attachments"]) == 1, f"after rename: {renamed_row}"
    new_receipt = Path(renamed_row["attachments"][0]["source"])
    assert new_receipt.is_file()
    assert sha256_file(new_receipt) == old_receipt_sha
    assert new_receipt.read_text(encoding="utf-8") == old_receipt_text

    # Historical job item still points to pre-rename paths; cold-restart preview must resolve via library
    job_item = {
        "request": asdict(request),
        "status": "VERIFIED",
        "main_status": "VERIFIED",
        "si_status": "COMPLETED",
        "pdf": str(pdf),
        "supplements": si_res,
    }
    lib2 = LibraryService(
        tmp_path / "library", reference_roots=[tmp_path / "workspace"]
    )
    svc2 = AcquisitionService(lib2.root, tmp_path / "workspace", library=lib2)
    job = original_job(svc2, [request], {request.batch_key: rec}, [job_item])
    preview = recovery_preview(job, svc2)
    assert preview["rows"][0]["category"] == "COMPLETE"
    assert preview["rows"][0]["can_retry"] is False

    reused, file_calls = _acquire_real_offline_si(
        Path(renamed_row["pdf_path"]), request.doi, lib2, suffix="rename.csv"
    )
    assert reused["status"] == "COMPLETED"
    assert file_calls == []
    assert [it["status"] for it in reused["items"]] == ["REUSED"]


def test_r6_verify_bound_supplements_allows_distinct_library_and_service_roots(
    tmp_path,
):
    from aletheia_nexus.services.supplement_evidence import verify_bound_supplements

    lib_root = tmp_path / "library_root"
    ws_root = tmp_path / "workspace_root"
    lib_root.mkdir(parents=True, exist_ok=True)
    ws_root.mkdir(parents=True, exist_ok=True)

    # Case 1: main PDF + SI live under ws_root (matching service root=ws_root) while library.root=lib_root
    lib_ws = LibraryService(lib_root, reference_roots=[ws_root])
    svc_place = AcquisitionService(ws_root, ws_root / "state_place")
    req_ws = PaperRequest(doi="10.1000/r6-distinct-ws")
    pdf_ws, _ = verified(svc_place, req_ws)
    si_ws, _ = _acquire_real_offline_si(pdf_ws, req_ws.doi, None, suffix="ws.csv")
    assert si_ws["status"] == "COMPLETED", si_ws
    out_ws = verify_bound_supplements(
        validate_parser_input(pdf_ws),
        si_ws,
        library=lib_ws,
        root=ws_root,
    )
    assert out_ws["category"] == "COMPLETE", out_ws
    assert out_ws["evidence_issue"] is None
    assert out_ws["can_retry"] is False

    # Case 2: main PDF + SI live under library.root=lib_root while service root passed is ws_root
    svc_ws = AcquisitionService(lib_root, ws_root, library=lib_ws)
    req_lib = PaperRequest(doi="10.1000/r6-distinct-lib", folder="分组")
    pdf_lib, _ = verified(svc_ws, req_lib)
    lib_ws.scan()
    si_lib, _ = _acquire_real_offline_si(pdf_lib, req_lib.doi, lib_ws, suffix="lib.csv")
    assert si_lib["status"] == "COMPLETED", si_lib
    out_lib = verify_bound_supplements(
        validate_parser_input(pdf_lib),
        si_lib,
        library=lib_ws,
        root=ws_root,
    )
    assert out_lib["category"] == "COMPLETE", out_lib
    assert out_lib["evidence_issue"] is None
    assert out_lib["can_retry"] is False


def test_r6_shared_si_json_stem_prefix_collision_does_not_taint_base_paper(
    tmp_path, monkeypatch
):

    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.supplement_evidence import verify_bound_supplements

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    def _make_pdf_named(folder: Path, stem: str, doi: str) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{stem}.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.add_metadata({"/Title": stem})
        with path.open("wb") as handle:
            writer.write(handle)
        sidecar = acquisition_sidecar_path(path)
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(
            json.dumps(
                {
                    "schema": "aletheia-nexus/acquisition-record/v1",
                    "status": "VERIFIED",
                    "target": {"doi": doi, "expected_title": stem},
                    "retrieval": {"sha256": sha256_file(path)},
                    "pdf_validation": {"valid_pdf": True, "page_count": 1},
                    "identity_validation": {
                        "status": "MATCH",
                        "document_role": "ARTICLE",
                    },
                }
            ),
            encoding="utf-8",
        )
        return path

    # Subcase A: paper.pdf (complete SI) + paper__v2.pdf (complete SI) in shared folder
    lib_a = LibraryService(tmp_path / "lib_a", reference_roots=[tmp_path / "ws_a"])
    shared_a = lib_a.root / "同目录"
    paper_a = _make_pdf_named(shared_a, "paper", "10.1000/r6-prefix-base")
    paper_a_v2 = _make_pdf_named(shared_a, "paper__v2", "10.1000/r6-prefix-v2")
    lib_a.scan()
    si_a, _ = _acquire_real_offline_si(
        paper_a, "10.1000/r6-prefix-base", lib_a, suffix="base.csv"
    )
    _si_v2, _ = _acquire_real_offline_si(
        paper_a_v2, "10.1000/r6-prefix-v2", lib_a, suffix="v2.csv"
    )
    assert (shared_a / "SI" / "json" / "paper__v2__SI-01.csv.attachment.json").is_file()

    out_a = verify_bound_supplements(
        validate_parser_input(paper_a),
        si_a,
        library=lib_a,
        root=lib_a.root,
    )
    assert out_a["category"] == "COMPLETE", out_a
    assert out_a["evidence_issue"] is None
    assert out_a["can_retry"] is False

    # Subcase B: paper.pdf has checked zero SI (SI_NOT_FOUND) while sibling paper__v2.pdf has SI in shared SI/json/
    lib_b = LibraryService(tmp_path / "lib_b", reference_roots=[tmp_path / "ws_b"])
    shared_b = lib_b.root / "同目录"
    paper_b = _make_pdf_named(shared_b, "paper", "10.1000/r6-prefix-zero")
    paper_b_v2 = _make_pdf_named(shared_b, "paper__v2", "10.1000/r6-prefix-zero-v2")
    lib_b.scan()
    zero_inv_dir = shared_b / "SI" / "json"
    zero_inv_dir.mkdir(parents=True, exist_ok=True)
    zero_inv_path = zero_inv_dir / "paper.si-inventory.json"
    zero_inv_payload = {
        "schema": "aletheia-nexus/supplement-inventory/v1",
        "doi": "10.1000/r6-prefix-zero",
        "discovery": {"status": "CHECKED", "issues": []},
        "delivery": {
            "status": "NOT_DELIVERED",
            "all_selected_candidates_delivered": False,
        },
        "counts": {"discovered_candidates": 0, "unique_delivered_files": 0},
        "sources": [],
        "manifests": [],
        "entries": [],
    }
    zero_inv_path.write_text(json.dumps(zero_inv_payload), encoding="utf-8")
    si_zero = {
        "status": "SI_NOT_FOUND",
        "items": [],
        "inventory_path": str(zero_inv_path),
        "inventory": zero_inv_payload,
    }
    _acquire_real_offline_si(
        paper_b_v2, "10.1000/r6-prefix-zero-v2", lib_b, suffix="v2zero.csv"
    )
    assert (shared_b / "SI" / "json" / "paper__v2__SI-01.csv.attachment.json").is_file()

    out_b = verify_bound_supplements(
        validate_parser_input(paper_b),
        si_zero,
        library=lib_b,
        root=lib_b.root,
    )
    assert out_b["category"] == "COMPLETE", out_b
    assert out_b["si_status"] == "SI_NOT_FOUND"
    assert out_b["evidence_issue"] is None
    assert out_b["can_retry"] is False


def test_r6_user_modified_si_file_recovers_as_si_02_and_preserves_modified_si_01(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from aletheia_nexus.services import supplement_figshare, supplement_repositories
    from aletheia_nexus.services.supplement_evidence import verify_bound_supplements
    from aletheia_nexus.services.supplements import acquire_supplements

    monkeypatch.setattr(
        supplement_repositories,
        "discover_pmc_attachments",
        lambda *_a, **_k: {"status": "NOT_SUPPORTED", "items": []},
    )
    monkeypatch.setattr(
        supplement_figshare,
        "discover_publisher_attachments",
        lambda **_k: {
            "status": "NOT_FOUND",
            "items": [],
            "errors": [],
            "diagnostics": [],
        },
    )

    lib = LibraryService(tmp_path / "library", reference_roots=[tmp_path / "workspace"])
    svc = AcquisitionService(lib.root, tmp_path / "workspace", library=lib)
    req = PaperRequest(doi="10.1000/r6-user-edit", folder="研究")
    pdf, _ = verified(svc, req)
    lib.scan()

    html = (
        f'<html><head><meta name="citation_doi" content="{req.doi}"></head>'
        '<body><a href="/files/table.csv">Supplementary Data 1</a></body></html>'
    )
    payload_body = {"text": "k,v\norig,1\n"}

    def page_fetch(*_a, **_k):
        return SimpleNamespace(
            text=html,
            final_url="https://www.nature.com/articles/r6-edit",
            redirects=(),
            body_truncated=False,
        )

    def file_fetch(url, output_dir, **_k):
        part = Path(output_dir) / ".edit-table.csv.part"
        part.write_text(payload_body["text"], encoding="utf-8")
        return SimpleNamespace(
            local_path=part,
            sha256=sha256_file(part),
            final_url=url,
            content_type="text/csv",
        )

    first = acquire_supplements(
        pdf,
        library=lib,
        page_urls=["https://www.nature.com/articles/r6-edit"],
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert first["status"] == "COMPLETED"
    si_01 = Path(first["items"][0]["path"])
    assert si_01.name.endswith("__SI-01.csv")

    # User modifies main__SI-01.csv on disk before retry
    user_bytes = b"user_modified,999\n"
    si_01.write_bytes(user_bytes)

    pre_retry = verify_bound_supplements(
        validate_parser_input(pdf),
        first,
        library=lib,
        root=lib.root,
    )
    assert pre_retry["category"] == "SI_INCOMPLETE"
    assert pre_retry["evidence_issue"] == "CORRUPT_FILE"
    assert pre_retry["can_retry"] is True

    # Retry delivers updated replacement main__SI-02.csv while preserving user-modified main__SI-01.csv
    payload_body["text"] = "k,v\nupdated,2\n"
    retried = acquire_supplements(
        pdf,
        library=lib,
        page_urls=["https://www.nature.com/articles/r6-edit"],
        page_fetch=page_fetch,
        file_fetch=file_fetch,
    )
    assert retried["status"] == "COMPLETED"
    si_02 = Path(retried["items"][0]["path"])
    assert si_02.name.endswith("__SI-02.csv")
    assert si_02.is_file()
    assert si_01.read_bytes() == user_bytes

    post_retry = verify_bound_supplements(
        validate_parser_input(pdf),
        retried,
        library=lib,
        root=lib.root,
    )
    assert post_retry["category"] == "COMPLETE", post_retry
    assert post_retry["evidence_issue"] is None
    assert post_retry["can_retry"] is False


@pytest.mark.parametrize(
    "corrupt_mode",
    [
        "counts_type",
        "delivery_type",
        "entries_type",
        "corrupt_checkpoint_record",
        "corrupt_supplements_type",
    ],
)
def test_m2_bound_recovery_preview_isolates_per_paper_corruption_and_completed_reopen(
    tmp_path, corrupt_mode
):
    from aletheia_nexus.content.gate import validate_parser_input
    from aletheia_nexus.services.library import sha256_file
    from aletheia_nexus.services.supplements import _receipt_path
    from aletheia_nexus.workbench.acquisition_recovery import recovery_preview

    lib = LibraryService(tmp_path / "library", reference_roots=[tmp_path / "workspace"])
    svc = AcquisitionService(lib.root, tmp_path / "workspace", library=lib)
    req_bad = PaperRequest(doi=f"10.1000/bad-{corrupt_mode}", folder="研究")
    req_ok = PaperRequest(doi=f"10.1000/ok-{corrupt_mode}", folder="研究")

    pdf_bad, rec_bad = verified(svc, req_bad)
    pdf_ok, rec_ok = verified(svc, req_ok)
    src_ok = validate_parser_input(pdf_ok)

    si_ok_dir = pdf_ok.parent / "SI"
    si_ok_dir.mkdir(parents=True, exist_ok=True)
    si_ok = si_ok_dir / f"{pdf_ok.stem}__SI-01.csv"
    si_ok.write_text("k,v\n1,2\n", encoding="utf-8")
    lib.scan()
    rc_ok = _receipt_path(si_ok)
    rc_ok.parent.mkdir(parents=True, exist_ok=True)
    rc_ok.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/attachment-source/v1",
                "role": "SUPPLEMENT",
                "label": "SI 1",
                "sha256": sha256_file(si_ok),
                "parent": {
                    "doi": req_ok.doi,
                    "pdf_sha256": src_ok.pdf_sha256,
                    "article_id": src_ok.article_id,
                    "sidecar_sha256": src_ok.sidecar_sha256,
                },
            }
        ),
        encoding="utf-8",
    )
    lib.register_attachment(pdf_ok, si_ok, role="SUPPLEMENT", source_record=rc_ok)
    inv_ok = si_ok_dir / "json" / f"{pdf_ok.stem}.si-inventory.json"
    inv_ok.parent.mkdir(parents=True, exist_ok=True)
    inv_ok.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/supplement-inventory/v1",
                "doi": req_ok.doi,
                "parent_sha256": src_ok.pdf_sha256,
                "discovery": {"status": "CHECKED", "sources": ["publisher_html"]},
                "delivery": {"status": "COMPLETED", "persisted": True},
                "counts": {
                    "selected_candidates": 1,
                    "delivered_candidates": 1,
                    "unique_delivered_files": 1,
                    "all_selected_candidates_delivered": True,
                },
                "entries": [
                    {
                        "id": "e1",
                        "role": "SUPPLEMENT",
                        "label": "SI 1",
                        "delivery": {
                            "status": "SAVED",
                            "path": str(si_ok),
                            "sha256": sha256_file(si_ok),
                            "source_record": str(rc_ok),
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    ckpt = svc.state_dir / "checkpoints" / f"{corrupt_mode}.checkpoint.json"
    ckpt.parent.mkdir(parents=True, exist_ok=True)
    records = {
        req_bad.batch_key: "corrupt-record-string"
        if corrupt_mode == "corrupt_checkpoint_record"
        else rec_bad,
        req_ok.batch_key: rec_ok,
    }
    ckpt.write_text(
        json.dumps(
            {"schema": "aletheia-nexus/access-batch-checkpoint/v1", "records": records}
        ),
        encoding="utf-8",
    )

    bad_supp = (
        "corrupt-supplements-string"
        if corrupt_mode == "corrupt_supplements_type"
        else {
            "status": "COMPLETED",
            "inventory": {
                "counts": "bad-counts"
                if corrupt_mode == "counts_type"
                else {"unique_delivered_files": 0},
                "delivery": ["bad-delivery"]
                if corrupt_mode == "delivery_type"
                else {"status": "COMPLETED"},
                "entries": "bad-entries" if corrupt_mode == "entries_type" else [],
            },
            "items": [],
        }
    )

    job = {
        "id": f"job-{corrupt_mode}",
        "kind": "acquisition",
        "status": "PARTIAL",
        "parameters": {
            "library": str(lib.root),
            "requests": [
                {"doi": req_bad.doi, "folder": req_bad.folder},
                {"doi": req_ok.doi, "folder": req_ok.folder},
            ],
            "options": {
                "include_si": True,
                "public_only": True,
                "browser_enabled": False,
            },
            "checkpoint": str(ckpt),
        },
        "result": {
            "items": [
                {
                    "id": req_bad.batch_key,
                    "request": {"doi": req_bad.doi, "folder": req_bad.folder},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "COMPLETED",
                    "path": str(pdf_bad),
                    "supplements": bad_supp,
                },
                {
                    "id": req_ok.batch_key,
                    "request": {"doi": req_ok.doi, "folder": req_ok.folder},
                    "status": "VERIFIED",
                    "main_status": "VERIFIED",
                    "si_status": "COMPLETED",
                    "path": str(pdf_ok),
                    "supplements": {
                        "status": "COMPLETED",
                        "inventory_path": str(inv_ok),
                        "items": [
                            {
                                "status": "SAVED",
                                "path": str(si_ok),
                                "sha256": sha256_file(si_ok),
                                "role": "SUPPLEMENT",
                                "source_record": str(rc_ok),
                            }
                        ],
                    },
                },
            ]
        },
    }

    preview = recovery_preview(job, svc)
    by_doi = {row["request"]["doi"]: row for row in preview["rows"]}
    if corrupt_mode == "corrupt_checkpoint_record":
        assert by_doi[req_bad.doi]["main_verified"] is False
        assert by_doi[req_bad.doi]["category"] != "COMPLETE"
    elif corrupt_mode == "corrupt_supplements_type":
        assert by_doi[req_bad.doi]["category"] in {"SI_INCOMPLETE", "NEEDS_REVIEW"}
        assert by_doi[req_bad.doi]["category"] != "COMPLETE"
    else:
        assert by_doi[req_bad.doi]["category"] in {"SI_INCOMPLETE", "NEEDS_REVIEW"}
        assert by_doi[req_bad.doi]["category"] != "COMPLETE"
    # Sibling completed healthy paper always reopens consistently as COMPLETE
    assert by_doi[req_ok.doi]["category"] == "COMPLETE"
    assert by_doi[req_ok.doi]["can_retry"] is False
    assert by_doi[req_ok.doi]["selected"] is False


def test_m2_standalone_si_recovery_preview_and_checkpoint_none(tmp_path):
    import hashlib

    from aletheia_nexus.services.library import sha256_file
    from aletheia_nexus.services.standalone_supplements import (
        ROOT,
        SCHEMA,
        _id,
    )
    from aletheia_nexus.workbench.acquisition_recovery import (
        recovery_checkpoint,
        recovery_preview,
    )

    lib = LibraryService(tmp_path / "library", reference_roots=[tmp_path / "workspace"])
    svc = AcquisitionService(lib.root, tmp_path / "workspace", library=lib)
    doi = "10.1000/standalone-preview"
    doi_hash = hashlib.sha256(doi.encode("utf-8")).hexdigest()[:16]
    si_dir = lib.path(ROOT) / doi_hash
    si_dir.mkdir(parents=True, exist_ok=True)
    si_file = si_dir / "SI-01.csv"
    si_file.write_text("col\nval\n", encoding="utf-8")
    fhash = sha256_file(si_file)
    url_sha = hashlib.sha256(b"https://example.org/si-01.csv").hexdigest()
    rec_id = _id(doi, "SUPPLEMENT", url_sha, fhash)
    receipt_path = si_dir / f"{rec_id}.standalone.json"
    receipt_path.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "association_status": "DOI_ONLY",
                "id": rec_id,
                "doi": doi,
                "title": None,
                "file_name": si_file.name,
                "label": "Supplementary Data 1",
                "role": "SUPPLEMENT",
                "sha256": fhash,
                "source_url_sha256": url_sha,
            }
        ),
        encoding="utf-8",
    )

    prior_inv = {
        "schema": "aletheia-nexus/supplement-inventory/v1",
        "doi": doi,
        "discovery": {"status": "CHECKED", "sources": ["publisher_html"]},
        "delivery": {"status": "COMPLETED", "persisted": False},
        "counts": {
            "selected_candidates": 1,
            "delivered_candidates": 1,
            "unique_delivered_files": 1,
            "all_selected_candidates_delivered": True,
        },
        "entries": [
            {
                "id": "cand-1",
                "role": "SUPPLEMENT",
                "label": "Supplementary Data 1",
                "delivery": {
                    "status": "SAVED",
                    "path": str(si_file),
                    "sha256": fhash,
                    "source_record": str(receipt_path),
                },
            }
        ],
    }

    job = {
        "id": "si-job-interrupted",
        "kind": "si_acquisition",
        "status": "INTERRUPTED",
        "resume_of": "si-job-parent",
        "parameters": {
            "library": str(lib.root),
            "lineage_root_id": "root-si-0",
            "requests": [{"doi": doi, "title": doi}],
            "options": {
                "max_files": 999,
                "max_bytes": -5,
                "si_timeout_seconds": "bad",
                "include_peer_review": False,
            },
        },
        "records": [
            {
                "item_id": doi,
                "status": "PERSISTENCE_INCOMPLETE",
                "result": {
                    "doi": doi,
                    "status": "PERSISTENCE_INCOMPLETE",
                    "inventory_persisted": False,
                    "inventory": prior_inv,
                },
            }
        ],
        "result": None,
    }

    preview = recovery_preview(job, svc)
    assert preview["recovery_mode"] == "standalone_si"
    assert preview["association_status"] == "DOI_ONLY"
    assert preview["main_status"] == "NOT_REQUESTED"
    assert preview["source_job_id"] == "si-job-interrupted"
    assert preview["lineage_root_id"] == "root-si-0"
    assert preview["options"]["max_files"] == 20
    assert preview["options"]["max_bytes"] == 100 * 1024 * 1024
    assert preview["warnings"]
    assert doi in preview["prior_inventories"]
    assert len(preview["rows"]) == 1
    row = preview["rows"][0]
    assert row["local_repair_only"] is True
    assert row["needs_network"] is False
    assert row["inventory_rebuilt_needed"] is True
    assert row["verified_local_count"] == 1
    assert row["request"]["title"] is None
    assert recovery_checkpoint(preview, svc) is None


def test_m2_preview_max_bytes_upper_bound_malformed_records_and_paper_ids_snapshot(
    tmp_path,
):
    from an_testkit.workbench import register_local_pdf, write_pdf

    from aletheia_nexus.workbench.acquisition_recovery import recovery_preview
    from aletheia_nexus.workbench.acquisition_workflow import acquisition_recipe

    lib = LibraryService(tmp_path / "library", reference_roots=[tmp_path / "workspace"])
    svc = AcquisitionService(lib.root, tmp_path / "workspace", library=lib)
    req_v = PaperRequest(doi="10.1000/m2-upper-verified", folder="研究")
    pdf_v, _ = verified(svc, req_v)
    req_root = PaperRequest(doi="10.1000/m2-root-verified", folder=None)
    pdf_root, _ = verified(svc, req_root)

    staging = tmp_path / "local_decl.pdf"
    write_pdf(staging, "Local declared content")
    pdf_local = register_local_pdf(
        staging,
        output_dir=lib.root / "研究",
        title="Local Declared",
        doi="10.1000/m2-local-decl",
    )
    scan = lib.scan()
    id_by_path = {Path(it["pdf_path"]).resolve(): it["id"] for it in scan["items"]}
    pid_v = id_by_path[pdf_v.resolve()]
    pid_root = id_by_path[pdf_root.resolve()]
    pid_local = id_by_path[pdf_local.resolve()]

    # 1. Standalone preview with max_bytes > 2048 MiB and malformed non-list job["records"]
    preview_oversize = recovery_preview(
        {
            "id": "si-oversize",
            "kind": "si_acquisition",
            "status": "FAILED",
            "parameters": {
                "library": str(lib.root),
                "requests": [{"doi": req_v.doi, "title": "Oversize"}],
                "options": {"max_bytes": 3000 * 1024 * 1024},
            },
            "records": "corrupt-non-list-records",
            "result": None,
        },
        svc,
    )
    assert preview_oversize["options"]["max_bytes"] == 100 * 1024 * 1024
    assert any("单文件大小上限" in w for w in preview_oversize["warnings"])

    # 2. paper_ids branch: root-folder paper (folder="") not flagged PAPER_EVIDENCE_CORRUPT,
    # local-document/v1 stays NEEDS_REVIEW, and bound options validate via acquisition_recipe
    preview_pids = recovery_preview(
        {
            "id": "si-pids-check",
            "kind": "si_acquisition",
            "status": "FAILED",
            "parameters": {
                "library": str(lib.root),
                "paper_ids": [pid_v, pid_root, pid_local],
                "options": {
                    "max_bytes": 2048 * 1024 * 1024,
                    "browser_profile": "probe-prof",
                    "browser_enabled": True,
                },
            },
            "records": "corrupt-records",
            "result": None,
        },
        svc,
    )
    assert "recovery_mode" not in preview_pids
    opts = preview_pids["options"]
    assert opts["si_max_bytes"] == 2048 * 1024 * 1024
    assert opts["browser"] == {"profile_name": "probe-prof"}
    for forbidden_key in (
        "max_bytes",
        "max_files",
        "include_peer_review",
        "browser_profile",
        "browser_session",
    ):
        assert forbidden_key not in opts
    recipe = acquisition_recipe(opts)
    assert recipe["parameters"]["si_max_bytes"] == 2048 * 1024 * 1024
    assert recipe["parameters"]["browser"]["profile_name"] == "probe-prof"

    by_id = {r["id"]: r for r in preview_pids["rows"]}
    assert by_id[pid_v]["main_verified"] is True
    assert isinstance(by_id[pid_v]["main_binding"]["si_evidence_snapshot"], dict)
    assert isinstance(by_id[pid_v]["resolved_items"], list)
    assert by_id[pid_root]["main_verified"] is True
    assert by_id[pid_root]["folder"] == ""
    assert by_id[pid_root]["request"]["folder"] is None
    assert by_id[pid_root]["category"] != "NEEDS_REVIEW"
    assert by_id[pid_root]["can_retry"] is True
    assert by_id[pid_local]["main_verified"] is False
    assert by_id[pid_local]["category"] == "NEEDS_REVIEW"
    assert by_id[pid_local]["main_binding"] is None


def test_r4_recovery_preview_paper_ids_empty_requests_and_saved_count_and_conflicts(
    tmp_path,
):
    import hashlib

    from aletheia_nexus.services.library import sha256_file
    from aletheia_nexus.services.standalone_supplements import ROOT, SCHEMA, _id
    from aletheia_nexus.workbench.acquisition_recovery import recovery_preview

    lib = LibraryService(tmp_path / "library", reference_roots=[tmp_path / "workspace"])
    svc = AcquisitionService(lib.root, tmp_path / "workspace", library=lib)
    req_v = PaperRequest(doi="10.1000/r4-pids-empty-req", folder="研究")
    pdf_v, _ = verified(svc, req_v)
    pid_v = next(
        it["id"]
        for it in lib.scan()["items"]
        if Path(it["pdf_path"]).resolve() == pdf_v.resolve()
    )

    # P2-05: requests=[] with paper_ids=[pid_v] must route as bound SI preview (not standalone!)
    preview_pids = recovery_preview(
        {
            "id": "job-r4-pids-empty-req",
            "kind": "si_acquisition",
            "status": "FAILED",
            "parameters": {
                "library": str(lib.root),
                "requests": [],
                "paper_ids": [pid_v],
                "options": {"include_peer_review": False, "max_files": 20},
            },
            "records": [],
            "result": None,
        },
        svc,
    )
    assert "recovery_mode" not in preview_pids
    assert len(preview_pids["rows"]) == 1
    assert preview_pids["rows"][0]["id"] == pid_v
    assert preview_pids["rows"][0]["main_verified"] is True

    # P1-03 & Option 1: standalone SI with 2 locally healthy reused files -> saved_count=0 (never 2!)
    doi_reused = "10.1000/r4-standalone-reused-zero-saved"
    dh = hashlib.sha256(doi_reused.encode("utf-8")).hexdigest()[:16]
    sdir = lib.path(ROOT) / dh
    rdir = sdir / "json"
    rdir.mkdir(parents=True, exist_ok=True)
    reused_entries = []
    reused_items = []
    for idx, fname in enumerate(("a.csv", "b.csv"), start=1):
        fpath = sdir / fname
        fpath.write_text(f"k,v\n{idx},1\n", encoding="utf-8")
        fsha = sha256_file(fpath)
        usha = hashlib.sha256(
            f"https://example.org/{fname}".encode("utf-8")
        ).hexdigest()
        rid = _id(doi_reused, "SUPPLEMENT", usha, fsha)
        rpath = sdir / f"{rid}.standalone.json"
        rpath.write_text(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "association_status": "DOI_ONLY",
                    "main_pdf": None,
                    "id": rid,
                    "doi": doi_reused,
                    "title": "Reused Zero Saved",
                    "role": "SUPPLEMENT",
                    "file_name": fname,
                    "sha256": fsha,
                    "source_url_sha256": usha,
                }
            ),
            encoding="utf-8",
        )
        reused_entries.append(
            {
                "id": f"e{idx}",
                "role": "SUPPLEMENT",
                "source_url_sha256": usha,
                "delivery": {
                    "status": "REUSED",
                    "path": str(fpath),
                    "sha256": fsha,
                    "source_record": str(rpath),
                },
            }
        )
        reused_items.append(
            {
                "status": "REUSED",
                "role": "SUPPLEMENT",
                "path": str(fpath),
                "sha256": fsha,
                "source_record": str(rpath),
            }
        )
    inv_reused = rdir / f"{dh}.si-inventory.json"
    inv_reused.write_text(
        json.dumps(
            {
                "schema": "aletheia-nexus/supplement-inventory/v1",
                "doi": doi_reused,
                "discovery": {"status": "CHECKED", "issues": []},
                "delivery": {
                    "status": "COMPLETED",
                    "all_selected_candidates_delivered": True,
                },
                "counts": {"discovered_candidates": 2, "unique_delivered_files": 2},
                "sources": [{"id": "article", "status": "DISCOVERED"}],
                "entries": reused_entries,
            }
        ),
        encoding="utf-8",
    )
    prev_reused = recovery_preview(
        {
            "id": "si-reused-zero-saved",
            "kind": "si_acquisition",
            "status": "COMPLETED",
            "parameters": {
                "library": str(lib.root),
                "requests": [{"doi": doi_reused}],
                "options": {},
            },
            "records": [
                {
                    "id": doi_reused,
                    "status": "COMPLETED",
                    "result": {
                        "status": "COMPLETED",
                        "items": reused_items,
                        "inventory_path": str(inv_reused),
                    },
                }
            ],
            "result": {
                "items": [
                    {
                        "doi": doi_reused,
                        "status": "COMPLETED",
                        "items": reused_items,
                        "inventory_path": str(inv_reused),
                    }
                ]
            },
        },
        svc,
    )
    assert prev_reused["main_status"] == "NOT_REQUESTED"
    row_r = prev_reused["rows"][0]
    assert row_r["saved_count"] == 0
    assert row_r["reused_count"] == 2
    assert row_r["conflict_count"] == 0

    # Mutate a.csv -> all selected candidates were delivered, no pending -> NEEDS_REVIEW + conflict_count=1
    (sdir / "a.csv").write_text("user_edited,999\n", encoding="utf-8")
    prev_conf = recovery_preview(
        {
            "id": "si-conflict-only",
            "kind": "si_acquisition",
            "status": "FAILED",
            "parameters": {
                "library": str(lib.root),
                "requests": [{"doi": doi_reused}],
                "options": {},
            },
            "records": [],
            "result": None,
        },
        svc,
    )
    assert prev_conf["main_status"] == "NOT_REQUESTED"
    assert prev_conf["rows"][0]["category"] == "NEEDS_REVIEW"
    assert prev_conf["rows"][0]["can_retry"] is False
    assert prev_conf["rows"][0]["conflict_count"] == 1


def test_r4_gate2_recovery_preview_guards_nonstring_library_and_blank_paper_ids(
    tmp_path,
):
    from aletheia_nexus.workbench.acquisition_recovery import recovery_preview

    lib = LibraryService(tmp_path / "library", reference_roots=[tmp_path / "workspace"])
    svc = AcquisitionService(lib.root, tmp_path / "workspace", library=lib)
    req_v = PaperRequest(doi="10.1000/r4-r3-guard", folder="研究")
    pdf_v, _ = verified(svc, req_v)
    pid_v = next(
        it["id"]
        for it in lib.scan()["items"]
        if Path(it["pdf_path"]).resolve() == pdf_v.resolve()
    )

    for bad_kind in ("acquisition", "si_acquisition"):
        with pytest.raises(ValueError, match="文库路径"):
            recovery_preview(
                {
                    "id": f"bad-lib-{bad_kind}",
                    "kind": bad_kind,
                    "status": "FAILED",
                    "parameters": {"library": 12345, "requests": [{"doi": req_v.doi}]},
                    "records": [],
                    "result": None,
                },
                svc,
            )

    preview_mixed = recovery_preview(
        {
            "id": "mixed-blank-pids",
            "kind": "si_acquisition",
            "status": "FAILED",
            "parameters": {
                "library": str(lib.root),
                "requests": [],
                "paper_ids": ["", None, 42, f"  {pid_v}  ", pid_v],
                "options": {"include_peer_review": False},
            },
            "records": [],
            "result": None,
        },
        svc,
    )
    assert len(preview_mixed["rows"]) == 1
    assert preview_mixed["rows"][0]["id"] == pid_v
    assert preview_mixed["warnings"]
