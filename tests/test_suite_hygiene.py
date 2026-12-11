"""Static hygiene checks and shared testkit contract checks for WO-01 / T1."""

from __future__ import annotations

import ast
import json
import re
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
_SMOKE_ENV_RE = re.compile(r"^AN_RUN_.*_SMOKE$")
_WORKFLOW_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])((?:tests|scripts|benchmarks)/[A-Za-z0-9_.*-]+(?:/[A-Za-z0-9_.*-]+)*)"
)


def _all_test_python_files(tests_dir: Path = TESTS_DIR) -> list[Path]:
    return sorted(tests_dir.rglob("*.py"))


def _all_test_case_files(tests_dir: Path = TESTS_DIR) -> list[Path]:
    return sorted(tests_dir.rglob("test_*.py"))


def _is_os_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _smoke_env_literal(node: ast.AST | None) -> str | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _SMOKE_ENV_RE.match(node.value)
    ):
        return node.value
    return None


def _find_cross_test_imports(files: list[Path], *, root: Path = ROOT) -> list[str]:
    violations: list[str] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if any(part.startswith("test_") for part in alias.name.split(".")):
                        violations.append(f"{rel}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if any(part.startswith("test_") for part in mod.split(".")) or (
                    mod == ""
                    and any(alias.name.startswith("test_") for alias in node.names)
                ):
                    names = ", ".join(alias.name for alias in node.names)
                    violations.append(
                        f"{rel}:{node.lineno}: from {'.' * node.level}{mod} import {names}"
                    )
    return violations


def _find_direct_smoke_env_reads(
    files: list[Path],
    *,
    root: Path = ROOT,
    allow: set[Path] | None = None,
) -> list[str]:
    allowed = {p.resolve() for p in (allow or set())}
    violations: list[str] = []
    for path in files:
        if path.resolve() in allowed:
            continue
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                env_name = _smoke_env_literal(node.args[0]) if node.args else None
                if env_name is None:
                    continue
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "get"
                    and _is_os_environ(func.value)
                ) or (
                    isinstance(func, ast.Attribute)
                    and func.attr == "getenv"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "os"
                ):
                    violations.append(f"{rel}:{node.lineno}: reads {env_name}")
            elif isinstance(node, ast.Subscript) and _is_os_environ(node.value):
                env_name = _smoke_env_literal(node.slice)
                if env_name is not None:
                    violations.append(f"{rel}:{node.lineno}: reads {env_name}")
            elif isinstance(node, ast.Compare) and any(
                _is_os_environ(c) for c in node.comparators
            ):
                env_name = _smoke_env_literal(node.left)
                if env_name is not None:
                    violations.append(f"{rel}:{node.lineno}: checks {env_name}")
    return violations


def _normalize_workflow_path(raw: str) -> str:
    cleaned = raw.rstrip(".,;:'\"`)")
    if "*" in cleaned:
        prefix = cleaned.split("*", 1)[0].rstrip("/")
        return prefix
    return cleaned


def _find_missing_ci_paths(
    workflow_files: list[Path], *, root: Path = ROOT
) -> list[str]:
    missing: list[str] = []
    for workflow in workflow_files:
        rel_wf = (
            workflow.relative_to(root).as_posix()
            if workflow.is_relative_to(root)
            else workflow.as_posix()
        )
        for lineno, line in enumerate(
            workflow.read_text(encoding="utf-8").splitlines(), 1
        ):
            for match in _WORKFLOW_PATH_RE.finditer(line):
                target = _normalize_workflow_path(match.group(1))
                if target and not (root / target).exists():
                    missing.append(f"{rel_wf}:{lineno}: {target}")
    return missing


def test_no_cross_test_module_imports() -> None:
    """All test and helper files under tests/ must import shared code from an_testkit."""
    violations = _find_cross_test_imports(_all_test_python_files())
    assert not violations, "Cross-test imports must use an_testkit:\n" + "\n".join(
        violations
    )


def test_no_direct_smoke_env_reads_in_tests() -> None:
    """AN_RUN_*_SMOKE gates must be centralized in tests/conftest.py via markers."""
    violations = _find_direct_smoke_env_reads(
        _all_test_python_files(),
        allow={TESTS_DIR / "conftest.py"},
    )
    assert not violations, (
        "Direct AN_RUN_*_SMOKE reads belong in tests/conftest.py:\n"
        + "\n".join(violations)
    )


def test_ci_workflow_test_paths_exist() -> None:
    """Every tests/, scripts/, or benchmarks/ path referenced in CI workflows must exist."""
    missing = _find_missing_ci_paths(sorted(WORKFLOWS_DIR.glob("*.yml")))
    assert not missing, "Missing paths referenced by CI:\n" + "\n".join(missing)


def test_test_filenames_are_globally_unique() -> None:
    """Test filenames must be globally unique while pytest uses prepend import mode."""
    by_name: dict[str, list[str]] = defaultdict(list)
    for path in _all_test_case_files():
        by_name[path.name].append(path.relative_to(ROOT).as_posix())
    duplicates = {name: paths for name, paths in by_name.items() if len(paths) > 1}
    assert not duplicates, f"Duplicate test filenames detected: {duplicates}"


def test_hygiene_helpers_reject_missing_script_and_helper_violations(
    tmp_path: Path,
) -> None:
    """Hygiene scanners cover helper .py files and scripts/... workflow references."""
    wf = tmp_path / "ci.yml"
    wf.write_text(
        "jobs:\n  check:\n    steps:\n      - run: python scripts/does_not_exist.py\n      - run: pytest tests/does_not_exist.py\n",
        encoding="utf-8",
    )
    missing = _find_missing_ci_paths([wf], root=tmp_path)
    assert any("scripts/does_not_exist.py" in entry for entry in missing)
    assert any("tests/does_not_exist.py" in entry for entry in missing)

    helper = tmp_path / "helper_mod.py"
    helper.write_text(
        "import os\nfrom test_other import helper_fn\nSKIP = os.environ.get('AN_RUN_BROWSER_SMOKE') != '1'\n",
        encoding="utf-8",
    )
    conftest = tmp_path / "conftest.py"
    conftest.write_text(
        "import os\nGATE = os.environ.get('AN_RUN_BROWSER_SMOKE')\n",
        encoding="utf-8",
    )
    assert len(_find_cross_test_imports([helper], root=tmp_path)) == 1
    assert (
        len(
            _find_direct_smoke_env_reads(
                [helper, conftest], root=tmp_path, allow={conftest}
            )
        )
        == 1
    )


def test_an_testkit_pdf_and_library_contracts(tmp_path: Path) -> None:
    """Verify write_pdf defaults/options and real SHA-256 + OOXML .xlsx attachment builders."""
    from an_testkit.library import make_attachment, make_verified_paper
    from an_testkit.pdf import write_pdf
    from pypdf import PdfReader

    from aletheia_nexus.content.gate import sha256_file, validate_parser_input
    from aletheia_nexus.processing.native_table import read_native_xlsx

    default_pdf = write_pdf(tmp_path / "default.pdf")
    reader_default = PdfReader(default_pdf)
    assert len(reader_default.pages) == 1
    assert reader_default.metadata.get("/Title") == "Sample"

    sized_pdf = write_pdf(
        tmp_path / "sized.pdf",
        "Custom Paper",
        doi="10.1000/custom.1",
        pages=2,
        width=300,
        height=400,
    )
    reader_sized = PdfReader(sized_pdf)
    assert len(reader_sized.pages) == 2
    assert float(reader_sized.pages[0].mediabox.width) == 300.0
    assert float(reader_sized.pages[0].mediabox.height) == 400.0
    assert sha256_file(default_pdf) != sha256_file(sized_pdf)

    layout_pdf = tmp_path / "layout.pdf"
    write_pdf(
        layout_pdf,
        [[(50, 720, 12, "Layout text")]],
        title="Explicit Layout",
    )
    assert len(PdfReader(layout_pdf).pages) == 1

    lib_root = tmp_path / "library"
    paper = make_verified_paper(
        lib_root,
        doi="10.1000/paper.1",
        title="Verified Fixture Paper",
        folder="catalysis",
    )
    gated_main = validate_parser_input(
        paper["pdf_path"], sidecar_path=paper["sidecar_path"]
    )
    assert gated_main.pdf_sha256 == paper["pdf_sha256"]

    pdf_att = make_attachment(paper, suffix=".pdf")
    csv_att = make_attachment(paper, suffix=".csv")
    xlsx_att = make_attachment(paper, suffix=".xlsx")

    for att in (pdf_att, csv_att, xlsx_att):
        att_path = Path(att["path"])
        receipt_path = Path(att["source"])
        assert att_path.is_file()
        assert receipt_path.is_file()
        assert att["sha256"] == sha256_file(att_path)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["sha256"] == att["sha256"]
        assert receipt["parent"]["pdf_sha256"] == paper["pdf_sha256"]

    gated_si = validate_parser_input(
        pdf_att["path"], sidecar_path=lib_root / pdf_att["sidecar"]
    )
    assert gated_si.document_role == "SUPPLEMENT"
    assert gated_si.pdf_sha256 == pdf_att["sha256"]
    grid = read_native_xlsx(Path(xlsx_att["path"]))
    assert grid["schema"] == "aletheia-nexus/native-source-grid/v1"
    assert grid["sheets"][0]["sheet"] == "Data"
    assert grid["sheets"][0]["populated_cells"] == 4


def test_an_testkit_workbench_app_context_and_wait_job(tmp_path: Path) -> None:
    """Verify workbench_app_context assembles AppContext, runs wait_job, and closes resources."""
    from an_testkit.workbench import wait_job, workbench_app_context

    closed_events: list[str] = []
    with workbench_app_context(tmp_path) as app_ctx:
        assert app_ctx.lease is not None
        assert app_ctx.files is not None
        assert app_ctx.drafts is not None
        assert app_ctx.basket is not None
        assert app_ctx.hub is not None

        job = app_ctx.raw_context.jobs.submit(
            "parse",
            "testkit-job",
            ["p1"],
            lambda ctx: {"status": "COMPLETED", "items": ["p1"]},
        )
        receipt = wait_job(app_ctx.raw_context.jobs, job["id"])
        assert receipt["status"] == "COMPLETED"

        orig_jobs_close = app_ctx.raw_context.jobs.close
        orig_research_close = app_ctx.raw_context.research.close
        app_ctx.raw_context.jobs.close = lambda **kw: (
            closed_events.append("jobs"),
            orig_jobs_close(**kw),
        )[1]
        app_ctx.raw_context.research.close = lambda: (
            closed_events.append("research"),
            orig_research_close(),
        )[1]
    assert closed_events == ["jobs", "research"]

    exc_events: list[str] = []
    with pytest.raises(RuntimeError, match="boom"):
        with workbench_app_context(tmp_path / "exc_case") as app_ctx:
            orig_jobs_close = app_ctx.raw_context.jobs.close
            orig_research_close = app_ctx.raw_context.research.close
            app_ctx.raw_context.jobs.close = lambda **kw: (
                exc_events.append("jobs"),
                orig_jobs_close(**kw),
            )[1]
            app_ctx.raw_context.research.close = lambda: (
                exc_events.append("research"),
                orig_research_close(),
            )[1]
            raise RuntimeError("boom")
    assert exc_events == ["jobs", "research"]
