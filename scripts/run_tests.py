"""In-repo 3-tier test runner for Aletheia Nexus (fast / changed / full).

Stdlib-only CLI driven by ``tests/test_tiers.toml``. Enforces fail-closed
manifest validation, target deduplication, pre-flight pytest collection checks,
and JUnit XML required-group non-skipped execution checks.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST_PATH = REPO_ROOT / "tests" / "test_tiers.toml"

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_COLLECTED_COUNT_RE = re.compile(r"\b(\d+)(?:/\d+)?\s+tests?\s+collected\b")
_SELECTED_COUNT_RE = re.compile(r"\b(\d+)\s+selected\b")


@dataclass(frozen=True)
class ChangedSelection:
    """Resolved test targets and escalation provenance for ``changed`` mode."""

    targets: list[str]
    escalated_to_fast: bool
    escalated_to_full: bool
    reasons: list[str]
    unmapped_src: list[str]


def load_tier_config(manifest_path: Path = DEFAULT_MANIFEST_PATH) -> dict[str, Any]:
    """Load and validate top-level structure of ``tests/test_tiers.toml``."""
    raw = manifest_path.read_text(encoding="utf-8")
    data = tomllib.loads(raw)
    for section in ("fast", "changed", "full"):
        if section not in data or not isinstance(data[section], dict):
            raise ValueError(
                f"Manifest {manifest_path} is missing required [{section}] table"
            )
    return data


def _normalize_target(target: str) -> str:
    raw_path, sep, node_suffix = target.partition("::")
    norm_path = raw_path.strip().replace("\\", "/")
    while norm_path.startswith("./"):
        norm_path = norm_path[2:]
    norm_path = norm_path.rstrip("/")
    if sep:
        return f"{norm_path}::{node_suffix.strip()}"
    return norm_path


def _normalize_rel_path(path_str: str) -> str:
    norm = path_str.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def validate_manifest_targets(
    targets: Sequence[str],
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Validate that every target is repo-relative, safe, and exists on disk.

    Returns a list of error messages (empty list means valid).
    """
    errors: list[str] = []
    root_resolved = repo_root.resolve()
    for raw_target in targets:
        if not isinstance(raw_target, str) or not raw_target.strip():
            errors.append("Empty test target entry")
            continue
        raw_path, sep, node_suffix = raw_target.partition("::")
        raw_path = raw_path.strip()
        if not raw_path:
            errors.append(f"Target missing file path before '::': {raw_target!r}")
            continue
        if sep and not node_suffix.strip():
            errors.append(f"Target has empty nodeid after '::': {raw_target!r}")
            continue
        if _DRIVE_PREFIX_RE.match(raw_path):
            errors.append(f"Target must not contain a drive letter: {raw_target!r}")
            continue
        if raw_path.startswith(("/", "\\")) or Path(raw_path).is_absolute():
            errors.append(f"Target must be repo-relative, not absolute: {raw_target!r}")
            continue
        parts = [p for p in re.split(r"[/\\]+", raw_path) if p]
        if ".." in parts:
            errors.append(f"Target must not contain '..' traversal: {raw_target!r}")
            continue
        candidate = repo_root / PurePosixPath(raw_path.replace("\\", "/"))
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            errors.append(f"Target path could not be resolved ({exc}): {raw_target!r}")
            continue
        if not resolved.is_relative_to(root_resolved):
            errors.append(f"Target resolves outside repository root: {raw_target!r}")
            continue
        if not candidate.exists():
            errors.append(f"Target path does not exist: {raw_target!r}")
    return errors


def validate_manifest_globs(
    globs: Sequence[str],
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Validate optional glob patterns are repo-relative, safe, and rooted in an existing dir."""
    errors: list[str] = []
    root_resolved = repo_root.resolve()
    for raw_glob in globs:
        if not isinstance(raw_glob, str) or not raw_glob.strip():
            errors.append("Empty glob pattern entry")
            continue
        norm = raw_glob.strip().replace("\\", "/")
        if _DRIVE_PREFIX_RE.match(norm):
            errors.append(f"Glob must not contain a drive letter: {raw_glob!r}")
            continue
        if norm.startswith("/") or Path(norm).is_absolute():
            errors.append(f"Glob must be repo-relative, not absolute: {raw_glob!r}")
            continue
        parts = [p for p in norm.split("/") if p]
        if ".." in parts:
            errors.append(f"Glob must not contain '..' traversal: {raw_glob!r}")
            continue
        static_parts: list[str] = []
        for part in parts:
            if any(ch in part for ch in "*?["):
                break
            static_parts.append(part)
        base_dir = repo_root.joinpath(*static_parts) if static_parts else repo_root
        try:
            resolved_base = base_dir.resolve()
        except OSError as exc:
            errors.append(
                f"Glob base directory could not be resolved ({exc}): {raw_glob!r}"
            )
            continue
        if not resolved_base.is_relative_to(root_resolved):
            errors.append(f"Glob base resolves outside repository root: {raw_glob!r}")
            continue
        if not resolved_base.exists():
            errors.append(f"Glob base directory does not exist: {raw_glob!r}")
    return errors


def _expand_optional_globs(
    globs: Sequence[str],
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Validate and expand repo-relative glob patterns into sorted POSIX file paths."""
    errors = validate_manifest_globs(globs, repo_root=repo_root)
    if errors:
        raise ValueError("; ".join(errors))
    root_resolved = repo_root.resolve()
    matched: list[str] = []
    for raw_glob in globs:
        norm = _normalize_rel_path(raw_glob)
        for candidate in sorted(repo_root.glob(norm)):
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_relative_to(root_resolved) and candidate.is_file():
                matched.append(resolved.relative_to(root_resolved).as_posix())
    return matched


def _target_subsumes(parent: str, child: str) -> bool:
    """Return True when ``parent`` strictly covers all tests selected by ``child``."""
    if parent == child:
        return False
    p_path, p_sep, p_node = parent.partition("::")
    c_path, c_sep, c_node = child.partition("::")
    if p_sep:
        if not c_sep or p_path != c_path:
            return False
        return c_node.startswith(f"{p_node}::")
    if c_sep:
        return c_path == p_path or c_path.startswith(f"{p_path}/")
    return c_path.startswith(f"{p_path}/")


def deduplicate_targets(targets: Sequence[str]) -> list[str]:
    """Deduplicate targets and drop entries subsumed by a broader parent target.

    Preserves the first-seen order of the surviving targets.
    """
    unique_norm: list[str] = []
    seen: set[str] = set()
    for raw in targets:
        norm = _normalize_target(raw)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        unique_norm.append(norm)

    result: list[str] = []
    for candidate in unique_norm:
        if any(_target_subsumes(other, candidate) for other in unique_norm):
            continue
        result.append(candidate)
    return result


def _prefix_matches(path: str, prefix: str) -> bool:
    norm_prefix = _normalize_rel_path(prefix)
    if norm_prefix.endswith("/"):
        return path.startswith(norm_prefix) or path == norm_prefix.rstrip("/")
    return path == norm_prefix


def resolve_changed_targets(
    changed_paths: Sequence[str],
    config: Mapping[str, Any],
    *,
    repo_root: Path = REPO_ROOT,
    with_fast: bool = False,
    strict_escalation: bool = False,
) -> ChangedSelection:
    """Map changed repository paths to deduplicated test targets with fail-closed escalation."""
    fast_targets: list[str] = list(config["fast"]["targets"])
    full_targets: list[str] = list(config["full"]["targets"])
    changed_cfg: Mapping[str, Any] = config["changed"]
    escalate_fast_prefixes: Sequence[str] = changed_cfg.get(
        "escalate_to_fast_prefixes", ()
    )
    escalate_full_prefixes: Sequence[str] = changed_cfg.get(
        "escalate_to_full_prefixes", ()
    )
    rules: Sequence[Mapping[str, Any]] = changed_cfg.get("rules", ())

    escalated_to_fast = False
    escalated_to_full = False
    reasons: list[str] = []
    unmapped_src: list[str] = []
    domain_targets: list[str] = []

    for raw_path in changed_paths:
        rel = _normalize_rel_path(raw_path)
        if not rel:
            continue

        if strict_escalation and any(
            _prefix_matches(rel, pref) for pref in escalate_full_prefixes
        ):
            escalated_to_full = True
            reasons.append(f"full escalation prefix matched: {rel}")

        if any(_prefix_matches(rel, pref) for pref in escalate_fast_prefixes):
            escalated_to_fast = True
            reasons.append(f"fast escalation prefix matched: {rel}")

        # Direct test files under tests/
        if rel.startswith("tests/") and rel.endswith(".py"):
            disk_path = repo_root / PurePosixPath(rel)
            if disk_path.is_file():
                if disk_path.name.startswith("test_"):
                    domain_targets.append(rel)
                else:
                    escalated_to_fast = True
                    reasons.append(f"shared test helper/config changed: {rel}")
            else:
                domain_targets.append("tests/test_suite_hygiene.py")
            continue

        matched_rule = False
        for rule in rules:
            prefix = str(rule["prefix"])
            if _prefix_matches(rel, prefix):
                domain_targets.extend(str(t) for t in rule.get("targets", ()))
                raw_globs = rule.get("optional_globs", ())
                if isinstance(raw_globs, str) or not isinstance(raw_globs, Sequence):
                    raise ValueError(
                        f"optional_globs must be a list of glob strings: {raw_globs!r}"
                    )
                domain_targets.extend(
                    _expand_optional_globs(
                        raw_globs,
                        repo_root=repo_root,
                    )
                )
                matched_rule = True
                break

        if not matched_rule and rel.startswith("src/"):
            unmapped_src.append(rel)
            if strict_escalation:
                escalated_to_full = True
                reasons.append(f"unmapped src path (strict): {rel}")
            else:
                escalated_to_fast = True
                reasons.append(f"unmapped src path: {rel}")

    if escalated_to_full:
        targets = deduplicate_targets(full_targets)
    else:
        combined: list[str] = []
        if with_fast or escalated_to_fast:
            combined.extend(fast_targets)
        combined.extend(domain_targets)
        targets = deduplicate_targets(combined)

    return ChangedSelection(
        targets=targets,
        escalated_to_fast=escalated_to_fast or with_fast,
        escalated_to_full=escalated_to_full,
        reasons=reasons,
        unmapped_src=unmapped_src,
    )


# Alias for callers referencing selection semantics directly.
select_changed_targets = resolve_changed_targets


def discover_git_changed_paths(
    base_ref: str | None = None,
    *,
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Collect changed and untracked repo-relative paths via git."""
    paths: set[str] = set()

    def _run_git(args: Sequence[str], *, required: bool = False) -> list[str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            if required:
                raise RuntimeError(
                    f"git {' '.join(args)} failed (rc={proc.returncode}): "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                )
            return []
        return [
            _normalize_rel_path(line)
            for line in proc.stdout.splitlines()
            if line.strip()
        ]

    if base_ref:
        diff_lines = _run_git(["diff", "--name-only", f"{base_ref}...HEAD"])
        if not diff_lines:
            # Fallback if three-dot merge-base fails (e.g., shallow clone or commit ref)
            diff_lines = _run_git(
                ["diff", "--name-only", base_ref],
                required=True,
            )
        paths.update(diff_lines)

    paths.update(_run_git(["diff", "--name-only"]))
    paths.update(_run_git(["diff", "--cached", "--name-only"]))
    paths.update(_run_git(["ls-files", "--others", "--exclude-standard"]))
    return sorted(paths)


def _parse_collected_count(output: str) -> int:
    for line in reversed(output.splitlines()):
        match = _COLLECTED_COUNT_RE.search(line)
        if match:
            return int(match.group(1))
        sel_match = _SELECTED_COUNT_RE.search(line)
        if sel_match:
            return int(sel_match.group(1))
    # Fallback: count nodeid lines when summary line is omitted
    nodeids = [
        line.strip()
        for line in output.splitlines()
        if "::" in line and not line.lstrip().startswith(("ERROR", "FAILED", "E "))
    ]
    return len(nodeids)


def collect_targets_check(
    targets: Sequence[str],
    *,
    python_exe: str = sys.executable,
    repo_root: Path = REPO_ROOT,
    extra_args: Sequence[str] = (),
) -> tuple[int, int, str]:
    """Run ``pytest --collect-only -q`` and fail closed on errors or zero items."""
    cmd = [
        python_exe,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        *targets,
        *extra_args,
    ]
    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
    collected = _parse_collected_count(combined)
    if proc.returncode != 0 or collected == 0:
        return 2, collected, combined
    return 0, collected, combined


def _testcase_matches_prefix(testcase: ET.Element, prefix: str) -> bool:
    norm_prefix = _normalize_rel_path(prefix)
    file_attr = testcase.attrib.get("file")
    if file_attr:
        norm_file = _normalize_rel_path(file_attr)
        if norm_prefix.endswith("/"):
            return norm_file.startswith(norm_prefix)
        return norm_file == norm_prefix or norm_file.startswith(f"{norm_prefix}/")

    classname = testcase.attrib.get("classname", "").strip()
    if not classname:
        return False
    if norm_prefix.endswith("/"):
        dotted = norm_prefix.rstrip("/").replace("/", ".") + "."
        return classname.startswith(dotted)
    if norm_prefix.endswith(".py"):
        dotted_mod = norm_prefix[:-3].replace("/", ".")
        return classname == dotted_mod or classname.startswith(f"{dotted_mod}.")
    dotted_dir = norm_prefix.replace("/", ".")
    return classname == dotted_dir or classname.startswith(f"{dotted_dir}.")


def _testcase_outcome(testcase: ET.Element) -> str:
    if testcase.find("skipped") is not None:
        return "skipped"
    if testcase.find("failure") is not None:
        return "failed"
    if testcase.find("error") is not None:
        return "errors"
    return "passed"


def summarize_junit(junit_path: Path) -> dict[str, int]:
    """Aggregate overall testcase counts from a pytest JUnit XML report."""
    counts = {
        "total": 0,
        "executed": 0,
        "passed": 0,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
    }
    tree = ET.parse(junit_path)
    for tc in tree.getroot().iter("testcase"):
        counts["total"] += 1
        outcome = _testcase_outcome(tc)
        counts[outcome] += 1
        if outcome != "skipped":
            counts["executed"] += 1
    return counts


def verify_required_groups_from_junit(
    junit_path: Path,
    required_groups: Mapping[str, Sequence[str]],
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Verify every required group executed >= 1 non-skipped test and passed >= 1 test."""
    stats: dict[str, dict[str, int]] = {
        group: {
            "total": 0,
            "executed": 0,
            "passed": 0,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
        }
        for group in required_groups
    }
    if not junit_path.is_file():
        return stats, [f"JUnit XML report was not generated: {junit_path}"]
    try:
        tree = ET.parse(junit_path)
    except (OSError, ET.ParseError) as exc:
        return stats, [f"Failed to parse JUnit XML report ({junit_path}): {exc}"]

    for tc in tree.getroot().iter("testcase"):
        outcome = _testcase_outcome(tc)
        for group, prefixes in required_groups.items():
            if any(_testcase_matches_prefix(tc, pref) for pref in prefixes):
                bucket = stats[group]
                bucket["total"] += 1
                bucket[outcome] += 1
                if outcome != "skipped":
                    bucket["executed"] += 1

    errors: list[str] = []
    for group, bucket in stats.items():
        if bucket["executed"] == 0:
            errors.append(
                f"required group '{group}' had 0 non-skipped tests executed "
                f"(total={bucket['total']}, skipped={bucket['skipped']})"
            )
        elif bucket["passed"] == 0:
            errors.append(
                f"required group '{group}' had 0 passed tests "
                f"(executed={bucket['executed']}, failed={bucket['failed']}, "
                f"errors={bucket['errors']}, skipped={bucket['skipped']})"
            )
    return stats, errors


def _split_extra_pytest_args(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    args = list(argv)
    if "--" in args:
        idx = args.index("--")
        return args[:idx], args[idx + 1 :]
    return args, []


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/run_tests.py",
        description="Run Aletheia Nexus 3-tier test suites (fast / changed / full).",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST_PATH,
        help="Path to test_tiers.toml manifest (default: tests/test_tiers.toml)",
    )
    sub = parser.add_subparsers(dest="tier", required=True)

    p_fast = sub.add_parser("fast", help="Run curated deterministic fast check tier")
    p_fast.add_argument(
        "--check-only",
        action="store_true",
        help="Validate manifest paths and pytest collection without executing tests",
    )
    p_fast.add_argument(
        "--list-targets",
        action="store_true",
        help="Print resolved pytest targets and exit",
    )
    p_fast.add_argument(
        "--junitxml",
        type=Path,
        default=None,
        help="Optional path to write JUnit XML report",
    )

    p_changed = sub.add_parser(
        "changed",
        help="Run tests mapped from changed paths (optionally unioned with fast)",
    )
    p_changed.add_argument(
        "--base",
        default=None,
        help="Git base ref to diff against (e.g. main, HEAD~1)",
    )
    p_changed.add_argument(
        "--paths",
        nargs="+",
        default=None,
        help="Explicit repo-relative changed paths (skips git diff)",
    )
    p_changed.add_argument(
        "--with-fast",
        action="store_true",
        help="Union changed domain targets with the curated fast tier",
    )
    p_changed.add_argument(
        "--strict-escalation",
        action="store_true",
        help="Escalate unmapped src/ or escalate_to_full_prefixes to the full suite",
    )
    p_changed.add_argument(
        "--check-only",
        action="store_true",
        help="Validate resolved targets and pytest collection without executing tests",
    )
    p_changed.add_argument(
        "--list-targets",
        action="store_true",
        help="Print resolved pytest targets and exit",
    )
    p_changed.add_argument(
        "--junitxml",
        type=Path,
        default=None,
        help="Optional path to write JUnit XML report",
    )

    p_full = sub.add_parser("full", help="Run the full test suite")
    p_full.add_argument(
        "--include-browser",
        action="store_true",
        help="Set AN_RUN_BROWSER_SMOKE=1",
    )
    p_full.add_argument(
        "--include-visible-browser",
        action="store_true",
        help="Set AN_RUN_VISIBLE_BROWSER_SMOKE=1",
    )
    p_full.add_argument(
        "--include-ocr",
        action="store_true",
        help="Set AN_RUN_OCR_SMOKE=1",
    )
    p_full.add_argument(
        "--include-image-ocr",
        action="store_true",
        help="Set AN_RUN_IMAGE_OCR_SMOKE=1",
    )
    p_full.add_argument(
        "--check-only",
        action="store_true",
        help="Validate manifest paths and pytest collection without executing tests",
    )
    p_full.add_argument(
        "--junitxml",
        type=Path,
        default=None,
        help="Optional path to write JUnit XML report",
    )

    return parser


def _print_validation_errors(errors: Sequence[str]) -> None:
    for err in errors:
        print(f"ERROR: {err}", file=sys.stderr)


def _run_pytest_with_gates(
    *,
    tier_label: str,
    targets: Sequence[str],
    repo_root: Path,
    extra_pytest_args: Sequence[str],
    required_groups: Mapping[str, Sequence[str]] | None,
    budget_seconds: int | None,
    target_range: Sequence[int] | None,
    check_only: bool,
    preflight_collect: bool,
    junit_dest: Path | None,
    env_overrides: Mapping[str, str] | None = None,
) -> int:
    validation_errors = validate_manifest_targets(targets, repo_root=repo_root)
    if validation_errors:
        _print_validation_errors(validation_errors)
        return 2

    collected: int | None = None
    if check_only or preflight_collect:
        rc, collected, collect_out = collect_targets_check(
            targets,
            repo_root=repo_root,
            extra_args=extra_pytest_args,
        )
        if rc != 0:
            print(
                f"ERROR: [{tier_label}] pytest collection check failed "
                f"(collected={collected}):",
                file=sys.stderr,
            )
            if collect_out:
                print(collect_out, file=sys.stderr)
            return 2

    if check_only:
        range_note = ""
        if target_range and len(target_range) == 2:
            lo, hi = int(target_range[0]), int(target_range[1])
            range_note = f" (target range: {lo}..{hi}"
            if budget_seconds is not None:
                range_note += f", budget: {budget_seconds}s"
            range_note += ")"
            if collected is not None and not (lo <= collected <= hi):
                range_note += f" [notice: outside {lo}..{hi}]"
        print(
            f"[{tier_label}] OK: {len(targets)} target(s), "
            f"{collected} test(s) collected{range_note}"
        )
        return 0

    child_env = dict(os.environ)
    if env_overrides:
        child_env.update(env_overrides)

    need_junit = required_groups is not None or junit_dest is not None
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="an-run-tests-") as tmp_dir:
        tmp_junit = Path(tmp_dir) / "report.junit.xml"
        cmd = [sys.executable, "-m", "pytest", "-q", *targets, *extra_pytest_args]
        if need_junit and not any(
            arg == "--junitxml" or arg.startswith("--junitxml=")
            for arg in extra_pytest_args
        ):
            cmd.extend(["--junitxml", str(tmp_junit)])

        proc = subprocess.run(cmd, cwd=repo_root, env=child_env, check=False)
        elapsed = time.monotonic() - start

        if junit_dest is not None and tmp_junit.is_file():
            junit_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tmp_junit, junit_dest)

        group_stats: dict[str, dict[str, int]] = {}
        group_errors: list[str] = []
        totals: dict[str, int] | None = None
        if tmp_junit.is_file():
            try:
                totals = summarize_junit(tmp_junit)
            except (OSError, ET.ParseError):
                totals = None
        if required_groups is not None:
            group_stats, group_errors = verify_required_groups_from_junit(
                tmp_junit, required_groups
            )

    summary_parts = [f"[{tier_label}]"]
    if collected is not None:
        summary_parts.append(f"collected={collected}")
    if totals is not None:
        summary_parts.append(
            f"selected={totals['total']} passed={totals['passed']} "
            f"failed={totals['failed']} errors={totals['errors']} "
            f"skipped={totals['skipped']}"
        )
    budget_note = f" (budget={budget_seconds}s)" if budget_seconds is not None else ""
    summary_parts.append(f"elapsed={elapsed:.1f}s{budget_note}")
    print(" ".join(summary_parts))

    for group, bucket in group_stats.items():
        print(
            f"  group {group}: executed={bucket['executed']} "
            f"passed={bucket['passed']} skipped={bucket['skipped']}"
        )

    if proc.returncode != 0:
        for err in group_errors:
            print(f"ERROR: [{tier_label}] {err}", file=sys.stderr)
        return proc.returncode

    if group_errors:
        for err in group_errors:
            print(f"ERROR: [{tier_label}] {err}", file=sys.stderr)
        return 3

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    cli_argv, extra_pytest_args = _split_extra_pytest_args(
        sys.argv[1:] if argv is None else argv
    )
    parser = _build_parser()
    args = parser.parse_args(cli_argv)

    manifest_path = args.manifest.resolve()
    try:
        config = load_tier_config(manifest_path)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(
            f"ERROR: Failed to load tier manifest {manifest_path}: {exc}",
            file=sys.stderr,
        )
        return 2

    repo_root = REPO_ROOT

    if args.tier == "fast":
        targets = deduplicate_targets(config["fast"]["targets"])
        if args.list_targets:
            errors = validate_manifest_targets(targets, repo_root=repo_root)
            if errors:
                _print_validation_errors(errors)
                return 2
            for target in targets:
                print(target)
            return 0
        return _run_pytest_with_gates(
            tier_label="fast",
            targets=targets,
            repo_root=repo_root,
            extra_pytest_args=extra_pytest_args,
            required_groups=config["fast"].get("required_groups", {}),
            budget_seconds=config["fast"].get("budget_seconds"),
            target_range=config["fast"].get("target_range"),
            check_only=args.check_only,
            preflight_collect=True,
            junit_dest=args.junitxml,
        )

    if args.tier == "changed":
        manifest_globs: list[str] = []
        for rule in config["changed"].get("rules", ()):
            raw_globs = rule.get("optional_globs", ())
            if isinstance(raw_globs, str) or not isinstance(raw_globs, Sequence):
                _print_validation_errors(
                    [f"optional_globs must be a list of glob strings: {raw_globs!r}"]
                )
                return 2
            manifest_globs.extend(raw_globs)
        glob_errors = validate_manifest_globs(manifest_globs, repo_root=repo_root)
        if glob_errors:
            _print_validation_errors(glob_errors)
            return 2

        if args.paths is not None:
            changed_paths = list(args.paths)
        else:
            try:
                changed_paths = discover_git_changed_paths(
                    args.base, repo_root=repo_root
                )
            except RuntimeError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2

        selection = resolve_changed_targets(
            changed_paths,
            config,
            repo_root=repo_root,
            with_fast=args.with_fast,
            strict_escalation=args.strict_escalation,
        )
        if not selection.targets:
            if not args.list_targets:
                print(
                    "[changed] No test targets matched changed paths; "
                    "pass --with-fast to run the fast tier."
                )
            return 0

        if args.list_targets:
            errors = validate_manifest_targets(selection.targets, repo_root=repo_root)
            if errors:
                _print_validation_errors(errors)
                return 2
            for target in selection.targets:
                print(target)
            return 0

        enforce_groups = (
            config["fast"].get("required_groups", {})
            if (args.with_fast or selection.escalated_to_fast)
            else None
        )
        changed_tier_label = (
            "changed+full"
            if selection.escalated_to_full
            else ("changed+fast" if enforce_groups is not None else "changed")
        )
        return _run_pytest_with_gates(
            tier_label=changed_tier_label,
            targets=selection.targets,
            repo_root=repo_root,
            extra_pytest_args=extra_pytest_args,
            required_groups=enforce_groups,
            budget_seconds=None,
            target_range=None,
            check_only=args.check_only,
            preflight_collect=True,
            junit_dest=args.junitxml,
        )

    if args.tier == "full":
        targets = deduplicate_targets(config["full"]["targets"])
        env_overrides: dict[str, str] = {}
        if args.include_browser:
            env_overrides["AN_RUN_BROWSER_SMOKE"] = "1"
        if args.include_visible_browser:
            env_overrides["AN_RUN_VISIBLE_BROWSER_SMOKE"] = "1"
        if args.include_ocr:
            env_overrides["AN_RUN_OCR_SMOKE"] = "1"
        if args.include_image_ocr:
            env_overrides["AN_RUN_IMAGE_OCR_SMOKE"] = "1"
        return _run_pytest_with_gates(
            tier_label="full",
            targets=targets,
            repo_root=repo_root,
            extra_pytest_args=extra_pytest_args,
            required_groups=None,
            budget_seconds=None,
            target_range=None,
            check_only=args.check_only,
            preflight_collect=False,
            junit_dest=args.junitxml,
            env_overrides=env_overrides,
        )

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
