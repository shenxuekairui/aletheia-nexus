"""Static hygiene checks and shared testkit contract checks for WO-01 / T1."""

from __future__ import annotations

import ast
import json
import re
from collections import defaultdict
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
WEB_TESTS_DIR = TESTS_DIR / "workbench" / "web"
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
TIERS_MANIFEST = TESTS_DIR / "test_tiers.toml"
_SMOKE_ENV_RE = re.compile(r"^AN_RUN_.*_SMOKE$")
_WORKFLOW_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])((?:tests|scripts|benchmarks)/[A-Za-z0-9_.*-]+(?:/[A-Za-z0-9_.*-]+)*)"
)
_WAIT_JOB_NAMES = frozenset({"_wait_job", "wait_job"})
_PDF_BUILDER_NAMES = frozenset({"_make_pdf", "_write_pdf", "write_pdf"})
_STRICT_WEB_PRESENTERS = frozenset(
    {
        "ResearchPresenter",
        "ResultsPresenter",
        "SettingsPresenter",
        "AcquirePresenter",
        "SearchPresenter",
    }
)
_TEXT_CACHE: dict[tuple[Path, int, int], str] = {}
_AST_CACHE: dict[tuple[Path, int, int], tuple[str, ast.Module]] = {}


def _stat_key(path: Path) -> tuple[Path, int, int]:
    resolved = path.resolve()
    st = resolved.stat()
    return (resolved, st.st_mtime_ns, st.st_size)


def _read_text_cached(path: Path) -> str:
    key = _stat_key(path)
    cached = _TEXT_CACHE.get(key)
    if cached is None:
        cached = key[0].read_text(encoding="utf-8")
        _TEXT_CACHE[key] = cached
    return cached


def _parsed_python(path: Path) -> tuple[str, ast.Module]:
    key = _stat_key(path)
    cached = _AST_CACHE.get(key)
    if cached is None:
        text = _TEXT_CACHE.get(key)
        if text is None:
            text = key[0].read_text(encoding="utf-8")
            _TEXT_CACHE[key] = text
        tree = ast.parse(text, filename=key[0].as_posix())
        cached = (text, tree)
        _AST_CACHE[key] = cached
    return cached


def _all_test_python_files(tests_dir: Path = TESTS_DIR) -> list[Path]:
    return sorted(tests_dir.rglob("*.py"))


def _all_test_case_files(tests_dir: Path = TESTS_DIR) -> list[Path]:
    return sorted(tests_dir.rglob("test_*.py"))


def _all_web_test_files(web_dir: Path = WEB_TESTS_DIR) -> list[Path]:
    if not web_dir.exists():
        return []
    return sorted(web_dir.rglob("*.py"))


def _call_target_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_web_presenter_or_page(rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    for idx, part in enumerate(parts[:-1]):
        if part == "web" and parts[idx + 1] in {"presenters", "pages"}:
            return True
    return False


def _is_strict_web_entry(name: str | None) -> bool:
    if not name:
        return False
    return (
        name in _STRICT_WEB_PRESENTERS
        or (name.startswith("open_") and name.endswith("_dialog"))
        or (
            name.startswith("render_")
            and name.endswith("_page")
            and name != "render_storage_lock_page"
        )
    )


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
        _, tree = _parsed_python(path)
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
        text = _read_text_cached(path)
        if "AN_RUN_" not in text:
            continue
        rel = path.relative_to(root).as_posix()
        _, tree = _parsed_python(path)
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


def _find_web_local_wait_job_defs(files: list[Path], *, root: Path = ROOT) -> list[str]:
    violations: list[str] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        _, tree = _parsed_python(path)
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in _WAIT_JOB_NAMES
            ):
                violations.append(
                    f"{rel}:{node.lineno}: local def {node.name} "
                    "(import wait_job from an_testkit.workbench)"
                )
    return violations


def _find_web_local_pdf_builder_defs(
    files: list[Path], *, root: Path = ROOT
) -> list[str]:
    violations: list[str] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        _, tree = _parsed_python(path)
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in _PDF_BUILDER_NAMES
            ):
                violations.append(
                    f"{rel}:{node.lineno}: local def {node.name} "
                    "(import write_pdf from an_testkit.pdf)"
                )
    return violations


def _find_web_manual_or_stub_context(
    files: list[Path], *, root: Path = ROOT
) -> list[str]:
    violations: list[str] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        in_presenter_or_page = _is_web_presenter_or_page(rel)
        _, tree = _parsed_python(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_target_name(node)
            if name == "AppContext":
                violations.append(
                    f"{rel}:{node.lineno}: direct AppContext(...) "
                    "(use workbench_app_context from an_testkit.workbench)"
                )
            elif name == "create_context" and in_presenter_or_page:
                violations.append(
                    f"{rel}:{node.lineno}: direct create_context(...) "
                    "(use workbench_app_context from an_testkit.workbench)"
                )
            elif name == "SimpleNamespace" and not node.args and not node.keywords:
                violations.append(f"{rel}:{node.lineno}: empty SimpleNamespace() stub")
            elif _is_strict_web_entry(name):
                arg_nodes = [*node.args, *(kw.value for kw in node.keywords)]
                for arg in arg_nodes:
                    if (
                        isinstance(arg, ast.Call)
                        and _call_target_name(arg) == "SimpleNamespace"
                    ):
                        violations.append(
                            f"{rel}:{node.lineno}: passes SimpleNamespace(...) directly into {name}"
                        )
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


def test_workbench_web_forbids_boilerplate_patterns() -> None:
    """tests/workbench/web/** must reuse an_testkit instead of local wait/pdf/context stubs."""
    web_files = _all_web_test_files()
    assert web_files, "Expected web workbench tests under tests/workbench/web/"
    violations = [
        *_find_web_local_wait_job_defs(web_files),
        *_find_web_local_pdf_builder_defs(web_files),
        *_find_web_manual_or_stub_context(web_files),
    ]
    assert not violations, (
        "Disallowed workbench web test boilerplate detected:\n" + "\n".join(violations)
    )


def test_ci_workflow_test_paths_exist() -> None:
    """Every path referenced in CI workflows and tests/test_tiers.toml must exist and stay repo-relative."""
    from scripts import run_tests

    missing = _find_missing_ci_paths(sorted(WORKFLOWS_DIR.glob("*.yml")))
    assert not missing, "Missing paths referenced by CI:\n" + "\n".join(missing)

    config = run_tests.load_tier_config(TIERS_MANIFEST)
    manifest_paths: list[str] = []
    manifest_paths.extend(config["fast"]["targets"])
    for prefixes in config["fast"].get("required_groups", {}).values():
        manifest_paths.extend(prefixes)
    manifest_paths.extend(config["changed"].get("escalate_to_fast_prefixes", []))
    manifest_paths.extend(config["changed"].get("escalate_to_full_prefixes", []))
    manifest_globs: list[str] = []
    for rule in config["changed"].get("rules", []):
        manifest_paths.append(rule["prefix"])
        manifest_paths.extend(rule.get("targets", []))
        manifest_globs.extend(rule.get("optional_globs", []))
    manifest_paths.extend(config["full"]["targets"])

    tier_errors = [
        *run_tests.validate_manifest_targets(manifest_paths, repo_root=ROOT),
        *run_tests.validate_manifest_globs(manifest_globs, repo_root=ROOT),
    ]
    assert not tier_errors, (
        "Invalid or missing paths in tests/test_tiers.toml:\n" + "\n".join(tier_errors)
    )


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

    presenter_bad = (
        tmp_path / "tests" / "workbench" / "web" / "presenters" / "test_bad.py"
    )
    presenter_bad.parent.mkdir(parents=True, exist_ok=True)
    presenter_bad.write_text(
        "from types import SimpleNamespace\n"
        "def _wait_job(jobs, jid): return None\n"
        "def _make_pdf(path): return path\n"
        "def test_bad():\n"
        "    ctx = create_context()\n"
        "    app = AppContext(ctx)\n"
        "    empty = SimpleNamespace()\n"
        "    ResearchPresenter(SimpleNamespace(x=1))\n"
        "    open_edit_dialog(SimpleNamespace(x=1))\n"
        "    return app, empty\n",
        encoding="utf-8",
    )
    page_bad = tmp_path / "tests" / "workbench" / "web" / "pages" / "test_bad_page.py"
    page_bad.parent.mkdir(parents=True, exist_ok=True)
    page_bad.write_text(
        "from types import SimpleNamespace\n"
        "def wait_job(jobs, jid): return None\n"
        "def _write_pdf(path): return path\n"
        "def test_page():\n"
        "    create_context()\n"
        "    render_research_page(SimpleNamespace(x=1))\n"
        "    render_storage_lock_page(SimpleNamespace(storage=1))\n",
        encoding="utf-8",
    )
    smoke_ok = tmp_path / "tests" / "workbench" / "web" / "smoke" / "test_smoke_ok.py"
    smoke_ok.parent.mkdir(parents=True, exist_ok=True)
    smoke_ok.write_text(
        "def test_smoke():\n    return create_context()\n",
        encoding="utf-8",
    )

    web_synthetic = [presenter_bad, page_bad, smoke_ok]
    assert len(_find_web_local_wait_job_defs(web_synthetic, root=tmp_path)) == 2
    assert len(_find_web_local_pdf_builder_defs(web_synthetic, root=tmp_path)) == 2
    ctx_violations = _find_web_manual_or_stub_context(web_synthetic, root=tmp_path)
    assert any("AppContext" in v for v in ctx_violations)
    assert sum("create_context" in v for v in ctx_violations) == 2
    assert not any("test_smoke_ok.py" in v for v in ctx_violations)
    assert any("empty SimpleNamespace()" in v for v in ctx_violations)
    assert any("ResearchPresenter" in v for v in ctx_violations)
    assert any("open_edit_dialog" in v for v in ctx_violations)
    assert any("render_research_page" in v for v in ctx_violations)
    assert not any("render_storage_lock_page" in v for v in ctx_violations)


def test_run_tests_tier_manifest_and_fail_closed_checks(tmp_path: Path) -> None:
    """Verify scripts/run_tests.py path validation, dedup, JUnit group gate, and changed resolution."""
    from scripts import run_tests

    # 1. Manifest path validation rejects missing, drive-prefixed, absolute, and traversal paths.
    bad_errors = run_tests.validate_manifest_targets(
        [
            "tests/does_not_exist_xyz.py",
            "C:/abs/path/test_x.py",
            "/etc/passwd",
            "tests/../README.md",
            "tests/test_api_endpoints.py",
        ],
        repo_root=ROOT,
    )
    assert len(bad_errors) == 4

    # 2. Target deduplication drops child entries covered by broader parent in either order.
    deduped = run_tests.deduplicate_targets(
        [
            "tests/test_cli.py::test_cli_acquire_resume_parse_search_and_export",
            "tests/workbench/test_revisions_service.py",
            "tests/test_cli.py",
            "tests/workbench",
            "tests/workbench/web/presenters/test_search_research_results_settings.py",
            "tests/test_api_endpoints.py",
            "tests/test_api_endpoints.py",
        ]
    )
    assert deduped == [
        "tests/test_cli.py",
        "tests/workbench",
        "tests/test_api_endpoints.py",
    ]

    # 3. Required-group JUnit XML check fails closed on all-skipped or missing groups, passes when covered.
    groups = {
        "schema": ["tests/test_schema_compatibility.py"],
        "workbench": ["tests/workbench/"],
    }
    all_skipped_xml = tmp_path / "skipped.xml"
    all_skipped_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite name="pytest" tests="2">'
        '<testcase classname="tests.test_schema_compatibility" name="test_ok" time="0.01"/>'
        '<testcase classname="tests.workbench.test_revisions_service" name="test_skip" time="0.00">'
        '<skipped message="optional"/>'
        "</testcase>"
        "</testsuite>",
        encoding="utf-8",
    )
    _, skipped_errors = run_tests.verify_required_groups_from_junit(
        all_skipped_xml, groups
    )
    assert len(skipped_errors) == 1
    assert "workbench" in skipped_errors[0]

    missing_group_xml = tmp_path / "missing.xml"
    missing_group_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite name="pytest" tests="1">'
        '<testcase classname="tests.test_schema_compatibility" name="test_ok" time="0.01"/>'
        "</testsuite>",
        encoding="utf-8",
    )
    _, missing_errors = run_tests.verify_required_groups_from_junit(
        missing_group_xml, groups
    )
    assert len(missing_errors) == 1
    assert "workbench" in missing_errors[0]

    ok_xml = tmp_path / "ok.xml"
    ok_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuite name="pytest" tests="2">'
        '<testcase classname="tests.test_schema_compatibility" name="test_ok" time="0.01"/>'
        '<testcase classname="tests.workbench.test_revisions_service" name="test_ok" time="0.02"/>'
        "</testsuite>",
        encoding="utf-8",
    )
    stats, ok_errors = run_tests.verify_required_groups_from_junit(ok_xml, groups)
    assert not ok_errors
    assert stats["schema"]["passed"] == 1
    assert stats["workbench"]["passed"] == 1

    # 4. Changed-path resolution escalates core/consent.py and unmapped src/ files to fast.
    config = run_tests.load_tier_config(TIERS_MANIFEST)
    consent_sel = run_tests.resolve_changed_targets(
        ["src/aletheia_nexus/core/consent.py"], config, repo_root=ROOT
    )
    assert consent_sel.escalated_to_fast is True
    assert "tests/core" in consent_sel.targets
    assert "tests/test_schema_compatibility.py" in consent_sel.targets
    assert len(consent_sel.targets) == len(set(consent_sel.targets))

    unmapped_sel = run_tests.resolve_changed_targets(
        ["src/aletheia_nexus/brand_new_unmapped_mod.py"], config, repo_root=ROOT
    )
    assert unmapped_sel.escalated_to_fast is True
    assert unmapped_sel.unmapped_src == ["src/aletheia_nexus/brand_new_unmapped_mod.py"]
    assert "tests/test_suite_hygiene.py" in unmapped_sel.targets


def test_changed_tier_escalates_and_selects_regressions_for_critical_paths(
    tmp_path: Path,
) -> None:
    """Table-driven guard: every critical implementation path auto-escalates to fast and selects its regressions."""
    from scripts import run_tests

    config = run_tests.load_tier_config(TIERS_MANIFEST)

    def _is_covered(selected: list[str], expected: str) -> bool:
        return expected in selected or any(
            run_tests._target_subsumes(target, expected) for target in selected
        )

    critical_cases: list[tuple[str, tuple[str, ...]]] = [
        (
            "src/aletheia_nexus/workbench/research.py",
            (
                "tests/workbench",
                "tests/regressions/test_r1_01_02_backend.py",
                "tests/regressions/test_r1_01_02_ui.py",
                "tests/regressions/test_r1_04_evidence_core.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r1_t10_core.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/pages/research.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_01_02_backend.py",
                "tests/regressions/test_r1_01_02_ui.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/presenters/research_presenter.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_01_02_backend.py",
                "tests/regressions/test_r1_01_02_ui.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/pages/search.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_04_evidence_core.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r1_t10_core.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/presenters/search_presenter.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_04_evidence_core.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r1_t10_core.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/pages/results.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_01_02_ui.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/presenters/results_presenter.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_01_02_ui.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/pages/acquire.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_02_06_acquire_ui.py",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/presenters/acquire_presenter.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_02_06_acquire_ui.py",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/pages/library.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_03_rollback.py",
                "tests/regressions/test_r1_06_library_ui.py",
                "tests/regressions/test_r2_migration_and_mcp_bind.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/presenters/library_presenter.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_03_rollback.py",
                "tests/regressions/test_r1_06_library_ui.py",
                "tests/regressions/test_r2_migration_and_mcp_bind.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/pages/settings.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_05_diagnostics.py",
                "tests/regressions/test_r2_diagnostics_and_mirror_trust.py",
                "tests/regressions/test_r2_migration_and_mcp_bind.py",
            ),
        ),
        (
            "src/aletheia_nexus/workbench/web/presenters/settings_presenter.py",
            (
                "tests/workbench/web",
                "tests/regressions/test_r1_05_diagnostics.py",
                "tests/regressions/test_r2_diagnostics_and_mirror_trust.py",
                "tests/regressions/test_r2_migration_and_mcp_bind.py",
            ),
        ),
        (
            "src/aletheia_nexus/content/evidence.py",
            (
                "tests/content",
                "tests/regressions/test_r1_04_evidence_core.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r1_t10_core.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/content/export.py",
            (
                "tests/content",
                "tests/regressions/test_r1_04_evidence_core.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r1_09_atomic_writes.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/services/storage_paths.py",
            (
                "tests/test_storage_paths.py",
                "tests/workbench/test_storage.py",
                "tests/regressions/test_r1_03_rollback.py",
                "tests/regressions/test_r2_migration_and_mcp_bind.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/services/library.py",
            (
                "tests/test_library.py",
                "tests/workbench/test_workbench_library.py",
                "tests/regressions/test_r1_03_rollback.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r2_migration_and_mcp_bind.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/services/supplements.py",
            (
                "tests/workbench/test_supplement_inventory.py",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/services/standalone_supplements.py",
            (
                "tests/workbench/test_standalone_supplements.py",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
                "tests/regressions/test_r2_migration_and_mcp_bind.py",
            ),
        ),
        (
            "src/aletheia_nexus/services/supplements_browser.py",
            (
                "tests/workbench/test_supplements_browser.py",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/processing/materials.py",
            (
                "tests/processing",
                "tests/regressions/test_r1_04_evidence_core.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r1_t10_core.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/processing/results.py",
            (
                "tests/processing",
                "tests/regressions/test_r1_04_evidence_core.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r1_09_atomic_writes.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/processing/engine.py",
            (
                "tests/processing",
                "tests/regressions/test_r1_01_02_backend.py",
                "tests/regressions/test_r1_09_atomic_writes.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/cli.py",
            (
                "tests/test_cli.py",
                "tests/test_api_endpoints.py",
                "tests/regressions/test_r1_05_diagnostics.py",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_diagnostics_and_mirror_trust.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
                "tests/regressions/test_r3_evidence_export_integrity.py",
            ),
        ),
        (
            "src/aletheia_nexus/si_cli.py",
            (
                "tests/test_cli.py",
                "tests/workbench/test_standalone_supplements.py",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
                "tests/regressions/test_r3_evidence_export_integrity.py",
            ),
        ),
        (
            "src/aletheia_nexus/ui_cli.py",
            (
                "tests/workbench/test_ui_server.py",
                "tests/workbench/test_storage_startup.py",
                "tests/regressions/test_r3_evidence_export_integrity.py",
            ),
        ),
        (
            "src/aletheia_nexus/mcp_server.py",
            (
                "tests/test_mcp_stdio.py",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r2_migration_and_mcp_bind.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/research_acquisition.py",
            (
                "tests/test_research_acquisition.py",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/acquire/access/browser.py",
            (
                "tests/acquire/access",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r1_08_browser_integrity.py",
                "tests/regressions/test_r2_diagnostics_and_mirror_trust.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/acquire/access/browser_route.py",
            (
                "tests/acquire/access",
                "tests/regressions/test_r1_06_browser_policy.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/acquire/access/browser_engine/viewer.py",
            (
                "tests/acquire/access",
                "tests/regressions/test_r1_08_browser_integrity.py",
                "tests/regressions/test_r2_auth_recovery_a1_a5.py",
            ),
        ),
        (
            "src/aletheia_nexus/acquire/access/browser_engine/installer.py",
            (
                "tests/acquire/access",
                "tests/regressions/test_r1_08_browser_integrity.py",
                "tests/regressions/test_r2_diagnostics_and_mirror_trust.py",
            ),
        ),
        (
            "src/aletheia_nexus/core/logging_utils.py",
            (
                "tests/core",
                "tests/regressions/test_r1_05_diagnostics.py",
                "tests/regressions/test_r2_diagnostics_and_mirror_trust.py",
            ),
        ),
        (
            "src/aletheia_nexus/core/diagnostics.py",
            (
                "tests/core",
                "tests/regressions/test_r1_05_diagnostics.py",
                "tests/regressions/test_r2_diagnostics_and_mirror_trust.py",
            ),
        ),
        (
            "src/aletheia_nexus/core/consent.py",
            (
                "tests/core",
                "tests/regressions/test_r1_01_02_backend.py",
                "tests/regressions/test_r1_01_02_ui.py",
                "tests/regressions/test_r1_02_06_acquire_ui.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
        (
            "src/aletheia_nexus/core/atomic.py",
            (
                "tests/core",
                "tests/regressions/test_r1_04_t10_integration.py",
                "tests/regressions/test_r1_09_atomic_writes.py",
            ),
        ),
        (
            "src/aletheia_nexus/core/schemas.py",
            (
                "tests/core",
                "tests/test_schema_compatibility.py",
                "tests/regressions/test_r2_scope_and_tabular_authority.py",
            ),
        ),
    ]

    failures: list[str] = []
    for src_path, required_targets in critical_cases:
        if not (ROOT / src_path).is_file():
            failures.append(f"{src_path}: implementation file does not exist")
            continue
        sel = run_tests.select_changed_targets([src_path], config, repo_root=ROOT)
        if not sel.escalated_to_fast:
            failures.append(f"{src_path}: did not escalate to fast")
        if sel.unmapped_src:
            failures.append(f"{src_path}: unexpectedly unmapped ({sel.unmapped_src})")
        for expected in required_targets:
            if not _is_covered(sel.targets, expected):
                failures.append(f"{src_path}: missing required target {expected}")
        if len(sel.targets) != len(set(sel.targets)):
            failures.append(f"{src_path}: duplicate targets returned")
        invalid = run_tests.validate_manifest_targets(sel.targets, repo_root=ROOT)
        if invalid:
            failures.append(f"{src_path}: invalid targets {invalid}")

    assert not failures, "Critical changed-tier mapping failures:\n" + "\n".join(
        failures
    )

    # Dynamic R3 regression discovery: when any tests/regressions/test_r3_*.py exists,
    # critical rules automatically include it via optional_globs.
    synthetic_r3 = (
        tmp_path / "tests" / "regressions" / "test_r3_evidence_integrity_probe.py"
    )
    synthetic_r3.parent.mkdir(parents=True, exist_ok=True)
    synthetic_r3.write_text(
        "def test_probe() -> None:\n    assert True\n", encoding="utf-8"
    )
    r3_sel = run_tests.select_changed_targets(
        ["src/aletheia_nexus/workbench/research.py"], config, repo_root=tmp_path
    )
    assert r3_sel.escalated_to_fast is True
    assert "tests/regressions/test_r3_evidence_integrity_probe.py" in r3_sel.targets

    # Localized non-critical copy/style edits remain domain-scoped without forcing fast.
    copy_sel = run_tests.select_changed_targets(
        ["src/aletheia_nexus/workbench/web/copy.py"], config, repo_root=ROOT
    )
    assert copy_sel.escalated_to_fast is False
    assert _is_covered(copy_sel.targets, "tests/workbench/web")


def test_run_tests_fast_check_only_rejects_stale_nodeid(tmp_path: Path) -> None:
    """fast --check-only must fail closed when a manifest nodeid no longer exists."""
    from scripts import run_tests

    stale_manifest = tmp_path / "stale_tiers.toml"
    stale_manifest.write_text(
        '[fast]\ntargets = ["tests/test_api_endpoints.py::test_nonexistent_xyz"]\n'
        "[fast.required_groups]\n"
        "[changed]\nrules = []\n"
        '[full]\ntargets = ["tests"]\n',
        encoding="utf-8",
    )
    rc = run_tests.main(["--manifest", str(stale_manifest), "fast", "--check-only"])
    assert rc != 0

    # changed CLI and select_changed_targets must fail closed on invalid optional_globs.
    for bad_glob in ("../outside/*.py", "tests/nonexistent_dir_xyz/*.py", "/abs/*.py"):
        bad_glob_manifest = tmp_path / "bad_glob_tiers.toml"
        bad_glob_manifest.write_text(
            '[fast]\ntargets = ["tests/test_api_endpoints.py"]\n'
            "[fast.required_groups]\n"
            "[changed]\n"
            "[[changed.rules]]\n"
            'prefix = "src/aletheia_nexus/cli.py"\n'
            'targets = ["tests/test_cli.py"]\n'
            f'optional_globs = ["{bad_glob}"]\n'
            '[full]\ntargets = ["tests"]\n',
            encoding="utf-8",
        )
        bad_rc = run_tests.main(
            [
                "--manifest",
                str(bad_glob_manifest),
                "changed",
                "--paths",
                "src/aletheia_nexus/cli.py",
                "--list-targets",
            ]
        )
        assert bad_rc == 2
        bad_cfg = run_tests.load_tier_config(bad_glob_manifest)
        with pytest.raises(ValueError):
            run_tests.select_changed_targets(
                ["src/aletheia_nexus/cli.py"], bad_cfg, repo_root=ROOT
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

        def _close_jobs(**kw: object) -> None:
            closed_events.append("jobs")
            orig_jobs_close(**kw)

        def _close_research() -> None:
            closed_events.append("research")
            orig_research_close()

        app_ctx.raw_context.jobs.close = _close_jobs
        app_ctx.raw_context.research.close = _close_research
    assert closed_events == ["jobs", "research"]

    exc_events: list[str] = []
    with pytest.raises(RuntimeError, match="boom"):
        with workbench_app_context(tmp_path / "exc_case") as app_ctx:
            orig_jobs_close = app_ctx.raw_context.jobs.close
            orig_research_close = app_ctx.raw_context.research.close

            def _exc_close_jobs(**kw: object) -> None:
                exc_events.append("jobs")
                orig_jobs_close(**kw)

            def _exc_close_research() -> None:
                exc_events.append("research")
                orig_research_close()

            app_ctx.raw_context.jobs.close = _exc_close_jobs
            app_ctx.raw_context.research.close = _exc_close_research
            raise RuntimeError("boom")
    assert exc_events == ["jobs", "research"]
