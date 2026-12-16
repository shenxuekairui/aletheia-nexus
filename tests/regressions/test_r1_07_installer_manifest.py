"""Regression tests for Issue 07: Windows installer pinning, wheelhouse verification, and Tesseract manifest."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGING_WIN = ROOT / "packaging" / "windows"
LOCK_HELPER_PATH = PACKAGING_WIN / "lock_requirements.py"
TESSERACT_MANIFEST_PATH = PACKAGING_WIN / "tesseract_manifest.json"
BUILD_PS1_PATH = PACKAGING_WIN / "build_installer.ps1"
ISS_PATH = PACKAGING_WIN / "aletheia-nexus.iss"
UV_LOCK_PATH = ROOT / "uv.lock"


def _load_lock_helper() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "an_windows_lock_requirements", LOCK_HELPER_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def test_07_lock_requirements_resolves_cp312_win_amd64_with_zero_drift() -> None:
    """lock_requirements.py resolves all 59 cp312/win_amd64 [ui,ocr] wheels strictly from uv.lock."""
    lr = _load_lock_helper()
    packages = lr.resolve_locked_packages(UV_LOCK_PATH, extras=("ui", "ocr"))
    by_name = {pkg.normalized_name: pkg for pkg in packages}

    assert len(packages) == 59
    assert "uvloop" not in by_name

    assert by_name["fastapi"].version == "0.165.2"
    assert by_name["idna"].version == "3.21"
    assert by_name["playwright"].version == "1.65.3"
    assert (
        by_name["playwright"].wheel_filename
        == "playwright-1.65.3-py3-none-win_amd64.whl"
    )
    assert by_name["python-engineio"].version == "4.15.2"
    assert by_name["numpy"].version == "2.5.5"
    assert by_name["numpy"].wheel_filename == "numpy-2.5.5-cp312-cp312-win_amd64.whl"

    for pkg in packages:
        assert pkg.wheel_filename.endswith(".whl")
        assert len(pkg.wheel_sha256) == 64

    req_txt = lr.format_requirements_txt(packages, extras=("ui", "ocr"))
    req_lines = [
        line for line in req_txt.splitlines() if line and not line.startswith("#")
    ]
    assert len(req_lines) == len(packages)
    for line in req_lines:
        assert "==" in line
        assert " --hash=sha256:" in line


def test_07_marker_evaluator_handles_python_and_platform_markers() -> None:
    """PEP 508 marker evaluator enforces version/platform logic and rejects unknown vars."""
    lr = _load_lock_helper()
    assert lr.evaluate_marker("python_full_version >= '3.12'") is True
    assert lr.evaluate_marker("python_full_version < '3.12'") is False
    assert lr.evaluate_marker("python_full_version < '3.13'") is True
    assert lr.evaluate_marker("sys_platform == 'win32'") is True
    assert (
        lr.evaluate_marker(
            "platform_python_implementation != 'PyPy' and sys_platform != 'cygwin' and sys_platform != 'win32'"
        )
        is False
    )
    assert (
        lr.evaluate_marker(
            "platform_machine != 'i386' and platform_machine != 'i686' and platform_python_implementation != 'PyPy'"
        )
        is True
    )
    with pytest.raises(ValueError, match="Unsupported marker variable"):
        lr.evaluate_marker("unknown_marker_var == '1'")


def test_07_lock_requirements_purges_drifted_and_tampered_wheels(
    tmp_path: Path,
) -> None:
    """purge_stale_wheels removes drifted/tampered wheels while preserving valid locked + project wheels."""
    lr = _load_lock_helper()
    dep_bytes = b"locked-demo-wheel-bytes"
    dep_sha = _sha256_bytes(dep_bytes)
    lock_file = tmp_path / "uv.lock"
    lock_file.write_text(
        f"""
version = 1

[[package]]
name = "aletheia-nexus"
version = "0.9.0"
dependencies = [{{ name = "demo-dep" }}]

[package.optional-dependencies]
ui = []
ocr = []

[[package]]
name = "demo-dep"
version = "1.2.3"
wheels = [
  {{ url = "https://example.invalid/demo_dep-1.2.3-py3-none-any.whl", hash = "sha256:{dep_sha}", size = {len(dep_bytes)} }},
]
""",
        encoding="utf-8",
    )

    packages = lr.resolve_locked_packages(lock_file, extras=("ui", "ocr"))
    assert len(packages) == 1

    wheel_dir = tmp_path / "wheelhouse"
    wheel_dir.mkdir()
    valid_whl = wheel_dir / "demo_dep-1.2.3-py3-none-any.whl"
    drifted_whl = wheel_dir / "demo_dep-9.9.9-py3-none-any.whl"
    proj_whl = wheel_dir / "aletheia_nexus-0.9.0-py3-none-any.whl"

    valid_whl.write_bytes(b"tampered-bytes")
    drifted_whl.write_bytes(b"drifted-bytes")
    proj_whl.write_bytes(b"project-wheel-bytes")

    with pytest.raises(RuntimeError, match="Wheelhouse verification failed"):
        lr.verify_wheelhouse(wheel_dir, packages, require_project_wheel=True)

    removed = lr.purge_stale_wheels(wheel_dir, packages)
    assert set(removed) == {
        "demo_dep-1.2.3-py3-none-any.whl",
        "demo_dep-9.9.9-py3-none-any.whl",
    }
    assert proj_whl.is_file()

    valid_whl.write_bytes(dep_bytes)
    summary = lr.verify_wheelhouse(wheel_dir, packages, require_project_wheel=True)
    assert summary["third_party_count"] == 1
    assert summary["third_party_wheels"][0]["sha256"] == dep_sha


def test_07_tesseract_manifest_schema_and_tamper_detection(tmp_path: Path) -> None:
    """tesseract_manifest.json pins version/DLLs/tessdata/license and rejects unpinned or tampered files."""
    lr = _load_lock_helper()
    manifest_data = json.loads(TESSERACT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest_data["version"] == "5.4.0.20240606"
    assert manifest_data["license"] == "Apache-2.0"
    assert "tesseract.exe" in manifest_data["files"]
    assert "libtesseract-5.dll" in manifest_data["files"]
    assert "tessdata/eng.traineddata" in manifest_data["files"]
    assert "tessdata/osd.traineddata" in manifest_data["files"]
    assert "doc/LICENSE" in manifest_data["files"]
    assert "doc/AUTHORS" in manifest_data["files"]
    assert (
        manifest_data["external_tessdata"]["chi_sim.traineddata"]["sha256"]
        == "a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730"
    )

    tess_dir = tmp_path / "tesseract"
    (tess_dir / "tessdata" / "configs").mkdir(parents=True)
    (tess_dir / "tessdata" / "tessconfigs").mkdir(parents=True)
    (tess_dir / "doc").mkdir(parents=True)

    sample_files = {
        "tesseract.exe": b"exe-bytes",
        "libtesseract-5.dll": b"dll-bytes",
        "tessdata/eng.traineddata": b"eng-bytes",
        "tessdata/configs/pdf": b"pdf-cfg",
        "tessdata/tessconfigs/batch": b"batch-cfg",
        "doc/LICENSE": b"Apache-2.0",
    }
    for rel, content in sample_files.items():
        target = tess_dir / rel
        target.write_bytes(content)

    chi_sim = tmp_path / "chi_sim.traineddata"
    chi_sim_bytes = b"chi-sim-bytes"
    chi_sim.write_bytes(chi_sim_bytes)

    synth_manifest = tmp_path / "tesseract_manifest.json"
    synth_manifest.write_text(
        json.dumps(
            {
                "version": "5.4.0.20240606",
                "source": "synthetic-test",
                "license": "Apache-2.0",
                "external_tessdata": {
                    "chi_sim.traineddata": {
                        "size": len(chi_sim_bytes),
                        "sha256": _sha256_bytes(chi_sim_bytes),
                    }
                },
                "files": {
                    rel: {"size": len(content), "sha256": _sha256_bytes(content)}
                    for rel, content in sample_files.items()
                },
            }
        ),
        encoding="utf-8",
    )

    verified = lr.verify_tesseract_dir(tess_dir, synth_manifest, chi_sim_path=chi_sim)
    assert verified["verified_file_count"] == len(sample_files)

    extra_dll = tess_dir / "rogue_unpinned.dll"
    extra_dll.write_bytes(b"rogue")
    with pytest.raises(RuntimeError, match="Unpinned extra DLL"):
        lr.verify_tesseract_dir(tess_dir, synth_manifest, chi_sim_path=chi_sim)
    extra_dll.unlink()

    (tess_dir / "libtesseract-5.dll").write_bytes(b"corrupted")
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        lr.verify_tesseract_dir(tess_dir, synth_manifest, chi_sim_path=chi_sim)
    (tess_dir / "libtesseract-5.dll").write_bytes(b"dll-bytes")

    (tess_dir / "doc" / "LICENSE").unlink()
    with pytest.raises(RuntimeError, match="Missing pinned Tesseract file"):
        lr.verify_tesseract_dir(tess_dir, synth_manifest, chi_sim_path=chi_sim)


@pytest.mark.slow
def test_07_host_tesseract_matches_manifest_when_installed() -> None:
    """When C:\\Program Files\\Tesseract-OCR is present, every binary/DLL/tessdata matches tesseract_manifest.json."""
    host_tess = Path(r"C:\Program Files\Tesseract-OCR")
    if not (host_tess / "tesseract.exe").is_file():
        pytest.skip(
            "Host Tesseract-OCR not installed at C:\\Program Files\\Tesseract-OCR"
        )
    lr = _load_lock_helper()
    info = lr.verify_tesseract_dir(host_tess, TESSERACT_MANIFEST_PATH)
    assert info["version"] == "5.4.0.20240606"
    assert info["verified_file_count"] == 88


def test_07_build_installer_ps1_enforces_locked_offline_pipeline() -> None:
    """build_installer.ps1 uses --require-hashes, lock_requirements.py, and tesseract_manifest.json."""
    ps1 = BUILD_PS1_PATH.read_text(encoding="utf-8")
    iss = ISS_PATH.read_text(encoding="utf-8")

    assert '"$($AnWheel.FullName)[ui,ocr]"' not in ps1
    assert "--require-hashes" in ps1
    assert "--no-deps" in ps1
    assert "--no-index" in ps1
    assert "--requirements-out" in ps1
    assert "--purge-stale" in ps1
    assert "--verify-wheelhouse" in ps1
    assert "--verify-tesseract" in ps1
    assert "--emit-staging-manifest" in ps1
    assert '"--upgrade"' in ps1
    assert "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3" in ps1
    assert "7a6f256a0ddf7536182246a5733331bf4677cbcc34f4663774947ad34556c8d0" in ps1
    assert "a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730" in ps1

    assert "PrivilegesRequired=lowest" in iss
    assert "DisableReadyPage=no" in iss
    ready = iss.split("[Messages]", 1)[1].split("[Tasks]", 1)[0]
    assert "ReadyLabel1=请仅将溯光用于您有合法访问权限的内容。" in ready
    assert "only for content you have permission to access" in ready
    assert "AppId={{7D5D2E38-9E8A-4B46-A8B3-7A7C5E8F0900}" in iss
    assert "[InstallDelete]" in iss
    assert "[UninstallDelete]" in iss
    for block in (
        iss.split("[InstallDelete]", 1)[1].split("[UninstallDelete]", 1)[0],
        iss.split("[UninstallDelete]", 1)[1],
    ):
        assert "{app}\\python\\__pycache__" in block
        assert "{app}\\python\\Lib\\site-packages" in block
        assert "{app}\\poppler" in block
        assert "{app}\\tesseract" in block


def test_07_emit_staging_manifest_validates_dist_info_and_runtime_py(
    tmp_path: Path,
) -> None:
    """emit_staging_manifest records METADATA, wheelhouse, assets, and AN .py hashes, and fails on version drift."""
    lr = _load_lock_helper()
    dep_bytes = b"locked-dep-bytes"
    dep_sha = _sha256_bytes(dep_bytes)
    lock_file = tmp_path / "uv.lock"
    lock_file.write_text(
        f"""
version = 1

[[package]]
name = "aletheia-nexus"
version = "0.9.0"
dependencies = [{{ name = "demo-dep" }}]

[package.optional-dependencies]
ui = []
ocr = []

[[package]]
name = "demo-dep"
version = "2.0.1"
wheels = [
  {{ url = "https://example.invalid/demo_dep-2.0.1-py3-none-any.whl", hash = "sha256:{dep_sha}", size = {len(dep_bytes)} }},
]
""",
        encoding="utf-8",
    )

    wheel_dir = tmp_path / "wheelhouse"
    wheel_dir.mkdir()
    (wheel_dir / "demo_dep-2.0.1-py3-none-any.whl").write_bytes(dep_bytes)
    (wheel_dir / "aletheia_nexus-0.9.0-py3-none-any.whl").write_bytes(b"an-whl")

    python_zip = tmp_path / "python-3.12.10-embed-amd64.zip"
    python_zip.write_bytes(b"py-zip")
    poppler_zip = tmp_path / "Release-26.09.0-0.zip"
    poppler_zip.write_bytes(b"poppler-zip")
    chi_sim = tmp_path / "chi_sim.traineddata"
    chi_sim_bytes = b"chi-sim"
    chi_sim.write_bytes(chi_sim_bytes)

    staging = tmp_path / "staging"
    site_packages = staging / "python" / "Lib" / "site-packages"
    (site_packages / "demo_dep-2.0.1.dist-info").mkdir(parents=True)
    (site_packages / "aletheia_nexus-0.9.0.dist-info").mkdir(parents=True)
    (site_packages / "aletheia_nexus").mkdir(parents=True)
    (site_packages / "bin").mkdir()
    (site_packages / "bin" / "demo.exe").write_bytes(b"host interpreter")
    record = site_packages / "demo_dep-2.0.1.dist-info" / "RECORD"
    record.write_text(
        "../../bin/demo.exe,,\n../../bin/absent.exe,,\ndemo.py,sha256=abc,3\n",
        encoding="utf-8",
    )
    lr.normalize_staged_launchers(staging)
    assert not (site_packages / "bin").exists()
    assert record.read_text(encoding="utf-8") == "demo.py,sha256=abc,3\n"
    (staging / "poppler" / "Library" / "bin").mkdir(parents=True)
    (staging / "tesseract" / "tessdata" / "configs").mkdir(parents=True)
    (staging / "tesseract" / "tessdata" / "tessconfigs").mkdir(parents=True)

    (staging / "python" / "python312._pth").write_text(
        "python312.zip\n", encoding="utf-8"
    )
    (site_packages / "demo_dep-2.0.1.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo-dep\nVersion: 2.0.1\n",
        encoding="utf-8",
    )
    (site_packages / "aletheia_nexus-0.9.0.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: aletheia-nexus\nVersion: 0.9.0\n",
        encoding="utf-8",
    )
    (site_packages / "aletheia_nexus" / "__init__.py").write_text(
        '__version__ = "0.9.0"\n', encoding="utf-8"
    )
    (staging / "poppler" / "Library" / "bin" / "pdftoppm.exe").write_bytes(b"poppler")
    (staging / "tesseract" / "tesseract.exe").write_bytes(b"tess-exe")
    (staging / "tesseract" / "tessdata" / "chi_sim.traineddata").write_bytes(
        chi_sim_bytes
    )
    (staging / "launch_workbench.cmd").write_text("@echo off\n", encoding="utf-8")
    (staging / "aletheia-nexus.cmd").write_text("@echo off\n", encoding="utf-8")
    (staging / "LICENSE").write_text("Apache-2.0\n", encoding="utf-8")

    tess_manifest = tmp_path / "tesseract_manifest.json"
    tess_manifest.write_text(
        json.dumps(
            {
                "version": "5.4.0.20240606",
                "source": "test",
                "license": "Apache-2.0",
                "external_tessdata": {
                    "chi_sim.traineddata": {
                        "size": len(chi_sim_bytes),
                        "sha256": _sha256_bytes(chi_sim_bytes),
                    }
                },
                "files": {
                    "tesseract.exe": {
                        "size": len(b"tess-exe"),
                        "sha256": _sha256_bytes(b"tess-exe"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    out_manifest = tmp_path / "staging-manifest.json"
    manifest = lr.emit_staging_manifest(
        output_path=out_manifest,
        app_version="0.9.0",
        lock_path=lock_file,
        staging_dir=staging,
        wheel_dir=wheel_dir,
        python_zip=python_zip,
        poppler_zip=poppler_zip,
        chi_sim_file=chi_sim,
        tesseract_manifest_path=tess_manifest,
    )
    assert out_manifest.is_file()
    assert manifest["wheelhouse"]["third_party_count"] == 1
    assert manifest["aletheia_nexus_runtime_py"]["file_count"] == 1
    assert len(manifest["staged_distributions"]) == 2

    (site_packages / "demo_dep-2.0.1.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: demo-dep\nVersion: 9.9.9\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="Staged distribution mismatch"):
        lr.emit_staging_manifest(
            output_path=out_manifest,
            app_version="0.9.0",
            lock_path=lock_file,
            staging_dir=staging,
            wheel_dir=wheel_dir,
            python_zip=python_zip,
            poppler_zip=poppler_zip,
            chi_sim_file=chi_sim,
            tesseract_manifest_path=tess_manifest,
        )
