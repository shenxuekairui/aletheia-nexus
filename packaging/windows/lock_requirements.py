"""Resolve and verify Windows cp312/win_amd64 installer inputs from uv.lock.

This module uses Python's standard library only (Python >= 3.11) so it can run
inside build environments without third-party dependencies. It never mutates
``uv.lock`` and fails closed on marker errors, missing wheels, hash mismatches,
stale/drifted wheelhouse files, or unpinned Tesseract binaries.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import re
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

DEFAULT_TARGET_ENV: dict[str, str] = {
    "python_version": "3.12",
    "python_full_version": "3.12.10",
    "os_name": "nt",
    "sys_platform": "win32",
    "platform_system": "Windows",
    "platform_machine": "AMD64",
    "platform_python_implementation": "CPython",
    "implementation_name": "cpython",
    "implementation_version": "3.12.10",
    "platform_release": "",
    "platform_version": "",
}

_VERSION_MARKERS = frozenset(
    {
        "python_version",
        "python_full_version",
        "implementation_version",
    }
)

_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<OP>===|==|!=|<=|>=|~=|<|>)
        |(?P<LPAREN>\()
        |(?P<RPAREN>\))
        |(?P<STR>'[^']*'|"[^"]*")
        |(?P<IDENT>[A-Za-z_][A-Za-z0-9_.]*)
    )
    """,
    re.VERBOSE,
)

_METADATA_NAME_RE = re.compile(r"^Name:\s*(.+)$", re.MULTILINE)
_METADATA_VERSION_RE = re.compile(r"^Version:\s*(.+)$", re.MULTILINE)


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        if hasattr(hashlib, "file_digest"):
            return hashlib.file_digest(handle, "sha256").hexdigest().lower()
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    cleaned = raw.strip()
    if cleaned.endswith(".*"):
        cleaned = cleaned[:-2]
    parts: list[int] = []
    for segment in cleaned.split("."):
        match = re.match(r"^(\d+)", segment)
        if not match:
            break
        parts.append(int(match.group(1)))
    if not parts:
        raise ValueError(f"Invalid version literal in marker: {raw!r}")
    return tuple(parts)


def _compare_versions(lhs: str, op: str, rhs: str) -> bool:
    if op in {"==", "!="} and rhs.endswith(".*"):
        prefix = rhs[:-2]
        matched = lhs == prefix or lhs.startswith(prefix + ".")
        return matched if op == "==" else not matched
    left = _parse_version_tuple(lhs)
    right = _parse_version_tuple(rhs)
    max_len = max(len(left), len(right))
    left_padded = left + (0,) * (max_len - len(left))
    right_padded = right + (0,) * (max_len - len(right))
    if op in {"==", "==="}:
        return left_padded == right_padded
    if op == "!=":
        return left_padded != right_padded
    if op == "<":
        return left_padded < right_padded
    if op == "<=":
        return left_padded <= right_padded
    if op == ">":
        return left_padded > right_padded
    if op == ">=":
        return left_padded >= right_padded
    if op == "~=":
        if len(right) < 2:
            raise ValueError(f"Invalid ~= version comparison: {rhs!r}")
        upper = right[:-2] + (right[-2] + 1,)
        upper_padded = upper + (0,) * (max_len - len(upper))
        return left_padded >= right_padded and left_padded < upper_padded
    raise ValueError(f"Unsupported version operator: {op!r}")


def _compare_marker_values(
    lhs_val: str,
    lhs_is_version: bool,
    op: str,
    rhs_val: str,
    rhs_is_version: bool,
) -> bool:
    if op == "in":
        return lhs_val in rhs_val
    if op == "not in":
        return lhs_val not in rhs_val
    if lhs_is_version or rhs_is_version:
        return _compare_versions(lhs_val, op, rhs_val)
    if op in {"==", "==="}:
        return lhs_val == rhs_val
    if op == "!=":
        return lhs_val != rhs_val
    if op == "<":
        return lhs_val < rhs_val
    if op == "<=":
        return lhs_val <= rhs_val
    if op == ">":
        return lhs_val > rhs_val
    if op == ">=":
        return lhs_val >= rhs_val
    raise ValueError(
        f"Unsupported marker operator {op!r} for {lhs_val!r} and {rhs_val!r}"
    )


class _MarkerParser:
    def __init__(self, marker: str, env: dict[str, str]) -> None:
        self.marker = marker
        self.env = env
        self.tokens: list[tuple[str, str]] = []
        pos = 0
        while pos < len(marker):
            if marker[pos].isspace():
                pos += 1
                continue
            match = _TOKEN_RE.match(marker, pos)
            if not match:
                raise ValueError(
                    f"Invalid PEP 508 marker syntax near {marker[pos:]!r} in {marker!r}"
                )
            kind = match.lastgroup
            assert kind is not None
            self.tokens.append((kind, match.group(kind)))
            pos = match.end()
        self.index = 0

    def _peek(self) -> tuple[str, str] | None:
        if self.index < len(self.tokens):
            return self.tokens[self.index]
        return None

    def _consume(self) -> tuple[str, str]:
        tok = self.tokens[self.index]
        self.index += 1
        return tok

    def parse(self) -> bool:
        if not self.tokens:
            return True
        result = self._parse_or()
        if self.index != len(self.tokens):
            raise ValueError(
                f"Unexpected trailing marker token {self.tokens[self.index]!r} in {self.marker!r}"
            )
        return result

    def _parse_or(self) -> bool:
        value = self._parse_and()
        while self._peek() == ("IDENT", "or"):
            self._consume()
            rhs = self._parse_and()
            value = value or rhs
        return value

    def _parse_and(self) -> bool:
        value = self._parse_atom()
        while self._peek() == ("IDENT", "and"):
            self._consume()
            rhs = self._parse_atom()
            value = value and rhs
        return value

    def _parse_atom(self) -> bool:
        tok = self._peek()
        if tok is None:
            raise ValueError(f"Unexpected end of marker {self.marker!r}")
        if tok[0] == "LPAREN":
            self._consume()
            inner = self._parse_or()
            closing = self._peek()
            if closing is None or closing[0] != "RPAREN":
                raise ValueError(f"Unclosed '(' in marker {self.marker!r}")
            self._consume()
            return inner
        return self._parse_cmp()

    def _parse_value(self) -> tuple[str, bool]:
        tok = self._peek()
        if tok is None:
            raise ValueError(f"Expected marker value in {self.marker!r}")
        kind, text = self._consume()
        if kind == "STR":
            return text[1:-1], False
        if kind == "IDENT":
            if text not in self.env:
                raise ValueError(
                    f"Unsupported marker variable {text!r} in {self.marker!r}"
                )
            return self.env[text], text in _VERSION_MARKERS
        raise ValueError(f"Unexpected token {tok!r} in marker {self.marker!r}")

    def _parse_op(self) -> str:
        tok = self._peek()
        if tok is None:
            raise ValueError(f"Expected operator in marker {self.marker!r}")
        if tok[0] == "OP":
            self._consume()
            return tok[1]
        if tok == ("IDENT", "in"):
            self._consume()
            return "in"
        if tok == ("IDENT", "not"):
            self._consume()
            nxt = self._peek()
            if nxt != ("IDENT", "in"):
                raise ValueError(f"Expected 'in' after 'not' in marker {self.marker!r}")
            self._consume()
            return "not in"
        raise ValueError(f"Expected operator near {tok!r} in marker {self.marker!r}")

    def _parse_cmp(self) -> bool:
        lhs_val, lhs_is_ver = self._parse_value()
        op = self._parse_op()
        rhs_val, rhs_is_ver = self._parse_value()
        return _compare_marker_values(lhs_val, lhs_is_ver, op, rhs_val, rhs_is_ver)


def evaluate_marker(marker: str, env: dict[str, str] | None = None) -> bool:
    merged_env = dict(DEFAULT_TARGET_ENV)
    if env:
        merged_env.update(env)
    return _MarkerParser(marker, merged_env).parse()


def supported_wheel_tags(
    python_version: str = "3.12",
    platform_tag: str = "win_amd64",
) -> dict[tuple[str, str, str], int]:
    """Return ordered PEP 425 tags for CPython on the target platform."""
    major_s, minor_s = python_version.split(".", 1)
    major = int(major_s)
    minor = int(minor_s)
    ordered: list[tuple[str, str, str]] = []

    cp_tag = f"cp{major}{minor}"
    ordered.append((cp_tag, cp_tag, platform_tag))
    for m in range(minor, 1, -1):
        ordered.append((f"cp{major}{m}", "abi3", platform_tag))
    ordered.append((cp_tag, "none", platform_tag))
    for m in range(minor, -1, -1):
        ordered.append((f"py{major}{m}", "none", platform_tag))
    ordered.append((f"py{major}", "none", platform_tag))

    ordered.append((cp_tag, "none", "any"))
    for m in range(minor, -1, -1):
        ordered.append((f"py{major}{m}", "none", "any"))
    ordered.append((f"py{major}", "none", "any"))

    return {tag: idx for idx, tag in enumerate(ordered)}


def _parse_wheel_tags(wheel_filename: str) -> list[tuple[str, str, str]]:
    if not wheel_filename.endswith(".whl"):
        raise ValueError(f"Not a wheel filename: {wheel_filename!r}")
    parts = wheel_filename[:-4].split("-")
    if len(parts) < 5:
        raise ValueError(f"Malformed wheel filename: {wheel_filename!r}")
    py_tags = parts[-3].split(".")
    abi_tags = parts[-2].split(".")
    plat_tags = parts[-1].split(".")
    return list(itertools.product(py_tags, abi_tags, plat_tags))


def select_wheel_for_package(
    pkg: dict[str, Any],
    tag_ranks: dict[tuple[str, str, str], int],
) -> dict[str, Any]:
    best_rank: int | None = None
    best_wheel: dict[str, Any] | None = None
    for wheel in pkg.get("wheels", []):
        url = str(wheel.get("url", ""))
        filename = url.rsplit("/", 1)[-1]
        if not filename:
            continue
        tags = _parse_wheel_tags(filename)
        ranks = [tag_ranks[t] for t in tags if t in tag_ranks]
        if not ranks:
            continue
        rank = min(ranks)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_wheel = {
                "filename": filename,
                "url": url,
                "hash": str(wheel.get("hash", "")),
                "size": int(wheel.get("size", 0)),
            }
    if best_wheel is None:
        raise RuntimeError(
            f"No compatible wheel in uv.lock for {pkg.get('name')}=={pkg.get('version')}"
        )
    raw_hash = best_wheel["hash"]
    if not raw_hash.startswith("sha256:"):
        raise RuntimeError(
            f"Expected sha256 wheel hash in uv.lock for {best_wheel['filename']}, got {raw_hash!r}"
        )
    best_wheel["sha256"] = raw_hash.split(":", 1)[1].lower()
    if not re.fullmatch(r"[0-9a-f]{64}", best_wheel["sha256"]):
        raise RuntimeError(
            f"Invalid sha256 digest in uv.lock for {best_wheel['filename']}: {raw_hash!r}"
        )
    return best_wheel


@dataclass(frozen=True)
class LockedWheelPackage:
    name: str
    normalized_name: str
    version: str
    wheel_filename: str
    wheel_sha256: str
    wheel_size: int
    wheel_url: str


def resolve_locked_packages(
    lock_path: Path,
    *,
    root_package: str = "aletheia-nexus",
    extras: tuple[str, ...] = ("ui", "ocr"),
    target_env: dict[str, str] | None = None,
    python_version: str = "3.12",
    platform_tag: str = "win_amd64",
) -> list[LockedWheelPackage]:
    """Resolve all third-party locked wheels for ``root_package[extras]`` from ``uv.lock``."""
    env = dict(DEFAULT_TARGET_ENV)
    if target_env:
        env.update(target_env)

    lock_data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages_by_name: dict[str, list[dict[str, Any]]] = {}
    for pkg in lock_data.get("package", []):
        packages_by_name.setdefault(normalize_name(pkg["name"]), []).append(pkg)

    root_norm = normalize_name(root_package)
    root_candidates = packages_by_name.get(root_norm, [])
    if len(root_candidates) != 1:
        raise RuntimeError(
            f"Expected unique root package {root_package!r} in {lock_path}, found {len(root_candidates)}"
        )

    def _pick_pkg(dep: dict[str, Any]) -> dict[str, Any]:
        dep_norm = normalize_name(dep["name"])
        candidates = packages_by_name.get(dep_norm, [])
        if not candidates:
            raise RuntimeError(f"Dependency {dep['name']!r} not found in {lock_path}")
        if "version" in dep:
            matched = [p for p in candidates if p.get("version") == dep["version"]]
            if len(matched) != 1:
                raise RuntimeError(
                    f"Expected unique {dep['name']}=={dep['version']} in {lock_path}, found {len(matched)}"
                )
            return matched[0]
        if len(candidates) != 1:
            raise RuntimeError(
                f"Ambiguous unpinned dependency {dep['name']!r} in {lock_path}: "
                f"{[p.get('version') for p in candidates]}"
            )
        return candidates[0]

    selected_pkgs: dict[str, dict[str, Any]] = {}
    visited_pkg_extras: set[tuple[str, str]] = set()
    queue: list[tuple[dict[str, Any], tuple[str, ...]]] = [
        (root_candidates[0], tuple(normalize_name(e) for e in extras))
    ]

    while queue:
        pkg, req_extras = queue.pop(0)
        pkg_norm = normalize_name(pkg["name"])
        if pkg_norm in selected_pkgs:
            if selected_pkgs[pkg_norm]["version"] != pkg["version"]:
                raise RuntimeError(
                    f"Conflicting versions selected for {pkg_norm}: "
                    f"{selected_pkgs[pkg_norm]['version']} vs {pkg['version']}"
                )
        else:
            selected_pkgs[pkg_norm] = pkg

        dep_entries: list[dict[str, Any]] = []
        if ("__base__", pkg_norm) not in visited_pkg_extras:
            visited_pkg_extras.add(("__base__", pkg_norm))
            dep_entries.extend(pkg.get("dependencies", []))

        opt_deps = pkg.get("optional-dependencies", {})
        normalized_opt_deps = {normalize_name(k): v for k, v in opt_deps.items()}
        for extra_name in req_extras:
            if (extra_name, pkg_norm) in visited_pkg_extras:
                continue
            visited_pkg_extras.add((extra_name, pkg_norm))
            if extra_name not in normalized_opt_deps:
                raise RuntimeError(
                    f"Extra {extra_name!r} not found on package {pkg['name']!r} in {lock_path}"
                )
            dep_entries.extend(normalized_opt_deps[extra_name])

        for dep in dep_entries:
            marker = dep.get("marker")
            if marker is not None and not evaluate_marker(str(marker), env):
                continue
            child_pkg = _pick_pkg(dep)
            child_extras = tuple(normalize_name(e) for e in dep.get("extra", []))
            queue.append((child_pkg, child_extras))

    tag_ranks = supported_wheel_tags(
        python_version=python_version,
        platform_tag=platform_tag,
    )
    resolved: list[LockedWheelPackage] = []
    for pkg_norm in sorted(selected_pkgs):
        if pkg_norm == root_norm:
            continue
        pkg = selected_pkgs[pkg_norm]
        wheel = select_wheel_for_package(pkg, tag_ranks)
        resolved.append(
            LockedWheelPackage(
                name=str(pkg["name"]),
                normalized_name=pkg_norm,
                version=str(pkg["version"]),
                wheel_filename=wheel["filename"],
                wheel_sha256=wheel["sha256"],
                wheel_size=wheel["size"],
                wheel_url=wheel["url"],
            )
        )
    return resolved


def format_requirements_txt(
    packages: list[LockedWheelPackage],
    *,
    extras: tuple[str, ...] = ("ui", "ocr"),
    python_version: str = "3.12",
    platform_tag: str = "win_amd64",
) -> str:
    lines = [
        "# Auto-generated from uv.lock by packaging/windows/lock_requirements.py",
        f"# Target: cp{python_version.replace('.', '')} / {platform_tag} / extras={','.join(extras)}",
    ]
    for pkg in sorted(packages, key=lambda item: item.normalized_name):
        lines.append(f"{pkg.name}=={pkg.version} --hash=sha256:{pkg.wheel_sha256}")
    return "\n".join(lines) + "\n"


def _is_project_wheel(filename: str, project_prefix: str = "aletheia_nexus-") -> bool:
    return filename.startswith(project_prefix) and filename.endswith(".whl")


def purge_stale_wheels(
    wheel_dir: Path,
    packages: list[LockedWheelPackage],
    *,
    allow_project_wheel: bool = True,
) -> list[str]:
    """Remove any third-party wheel in ``wheel_dir`` not matching ``packages`` + SHA-256."""
    expected = {pkg.wheel_filename: pkg.wheel_sha256 for pkg in packages}
    removed: list[str] = []
    if not wheel_dir.is_dir():
        return removed
    for whl in sorted(wheel_dir.glob("*.whl")):
        if allow_project_wheel and _is_project_wheel(whl.name):
            continue
        expected_sha = expected.get(whl.name)
        if expected_sha is None or sha256_file(whl) != expected_sha:
            whl.unlink()
            removed.append(whl.name)
    return removed


def verify_wheelhouse(
    wheel_dir: Path,
    packages: list[LockedWheelPackage],
    *,
    require_project_wheel: bool = True,
) -> dict[str, Any]:
    """Verify every expected wheel exists with exact SHA-256 and no drifted wheels exist."""
    if not wheel_dir.is_dir():
        raise RuntimeError(f"Wheelhouse directory does not exist: {wheel_dir}")

    expected = {pkg.wheel_filename: pkg for pkg in packages}
    actual_wheels = {whl.name: whl for whl in sorted(wheel_dir.glob("*.whl"))}
    project_wheels = [name for name in actual_wheels if _is_project_wheel(name)]

    if require_project_wheel and len(project_wheels) != 1:
        raise RuntimeError(
            f"Expected exactly 1 project wheel in {wheel_dir}, found {project_wheels}"
        )

    stale = [
        name
        for name in actual_wheels
        if name not in expected and not _is_project_wheel(name)
    ]
    missing: list[str] = []
    mismatched: list[str] = []
    verified_third_party: list[dict[str, Any]] = []

    for filename in sorted(expected):
        pkg = expected[filename]
        path = actual_wheels.get(filename)
        if path is None:
            missing.append(filename)
            continue
        actual_sha = sha256_file(path)
        if actual_sha != pkg.wheel_sha256:
            mismatched.append(
                f"{filename}: expected {pkg.wheel_sha256}, got {actual_sha}"
            )
            continue
        verified_third_party.append(
            {
                "name": pkg.name,
                "version": pkg.version,
                "filename": filename,
                "size": path.stat().st_size,
                "sha256": actual_sha,
            }
        )

    if stale or missing or mismatched:
        problems: list[str] = []
        if stale:
            problems.append(f"stale/unpinned wheels={stale}")
        if missing:
            problems.append(f"missing wheels={missing}")
        if mismatched:
            problems.append(f"sha256 mismatches={mismatched}")
        raise RuntimeError("Wheelhouse verification failed: " + "; ".join(problems))

    project_wheel_info: dict[str, Any] | None = None
    if project_wheels:
        pw = actual_wheels[project_wheels[0]]
        project_wheel_info = {
            "filename": pw.name,
            "size": pw.stat().st_size,
            "sha256": sha256_file(pw),
        }

    return {
        "project_wheel": project_wheel_info,
        "third_party_count": len(verified_third_party),
        "third_party_wheels": verified_third_party,
    }


def verify_tesseract_dir(
    tesseract_dir: Path,
    manifest_path: Path,
    *,
    chi_sim_path: Path | None = None,
) -> dict[str, Any]:
    """Verify host or staged Tesseract directory against ``tesseract_manifest.json``."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not tesseract_dir.is_dir():
        raise RuntimeError(f"Tesseract directory not found: {tesseract_dir}")

    pinned_files: dict[str, dict[str, Any]] = manifest.get("files", {})
    if not pinned_files:
        raise RuntimeError(f"Empty files map in Tesseract manifest: {manifest_path}")

    pinned_dlls = {
        rel for rel in pinned_files if "/" not in rel and rel.lower().endswith(".dll")
    }
    actual_dlls = {
        p.name
        for p in tesseract_dir.iterdir()
        if p.is_file() and p.suffix.lower() == ".dll"
    }
    extra_dlls = sorted(actual_dlls - pinned_dlls)
    if extra_dlls:
        raise RuntimeError(
            f"Unpinned extra DLL(s) detected in {tesseract_dir}: {extra_dlls}"
        )

    for sub_prefix in ("tessdata/configs/", "tessdata/tessconfigs/"):
        pinned_sub = {rel for rel in pinned_files if rel.startswith(sub_prefix)}
        sub_dir = tesseract_dir / Path(sub_prefix.rstrip("/"))
        if not sub_dir.is_dir():
            raise RuntimeError(f"Missing Tesseract subdirectory: {sub_dir}")
        actual_sub = {f"{sub_prefix}{p.name}" for p in sub_dir.iterdir() if p.is_file()}
        extra_sub = sorted(actual_sub - pinned_sub)
        if extra_sub:
            raise RuntimeError(f"Unpinned extra file(s) in {sub_dir}: {extra_sub}")

    verified_files: list[dict[str, Any]] = []
    for rel_path in sorted(pinned_files):
        entry = pinned_files[rel_path]
        target = tesseract_dir / Path(rel_path)
        if not target.is_file():
            raise RuntimeError(f"Missing pinned Tesseract file: {target}")
        actual_size = target.stat().st_size
        expected_size = int(entry["size"])
        if actual_size != expected_size:
            raise RuntimeError(
                f"Size mismatch for {target}: expected {expected_size}, got {actual_size}"
            )
        actual_sha = sha256_file(target)
        expected_sha = str(entry["sha256"]).lower()
        if actual_sha != expected_sha:
            raise RuntimeError(
                f"SHA-256 mismatch for {target}: expected {expected_sha}, got {actual_sha}"
            )
        verified_files.append(
            {"path": rel_path, "size": actual_size, "sha256": actual_sha}
        )

    chi_sim_info: dict[str, Any] | None = None
    ext_chi = manifest.get("external_tessdata", {}).get("chi_sim.traineddata")
    if chi_sim_path is not None and ext_chi is not None:
        if not chi_sim_path.is_file():
            raise RuntimeError(f"Missing chi_sim.traineddata: {chi_sim_path}")
        actual_chi_size = chi_sim_path.stat().st_size
        expected_chi_size = ext_chi.get("size")
        if expected_chi_size is not None and actual_chi_size != int(expected_chi_size):
            raise RuntimeError(
                f"Size mismatch for {chi_sim_path}: expected {expected_chi_size}, got {actual_chi_size}"
            )
        actual_sha = sha256_file(chi_sim_path)
        expected_sha = str(ext_chi["sha256"]).lower()
        if actual_sha != expected_sha:
            raise RuntimeError(
                f"SHA-256 mismatch for {chi_sim_path}: expected {expected_sha}, got {actual_sha}"
            )
        chi_sim_info = {
            "path": "tessdata/chi_sim.traineddata",
            "size": actual_chi_size,
            "sha256": actual_sha,
        }

    return {
        "version": manifest.get("version"),
        "source": manifest.get("source"),
        "license": manifest.get("license"),
        "manifest_sha256": sha256_file(manifest_path),
        "verified_file_count": len(verified_files),
        "verified_files": verified_files,
        "chi_sim": chi_sim_info,
    }


def normalize_staged_launchers(staging: Path) -> None:
    """Drop pip --target wrappers and only their generated RECORD rows."""
    staging = staging.resolve(strict=True)
    site = staging / "python" / "Lib" / "site-packages"
    if staging.name != "staging" or site.resolve(strict=True) != site:
        raise ValueError("Expected the installer staging site-packages")
    if list(site.glob("aletheia_nexus-*.dist-info/direct_url.json")):
        raise ValueError("Local build URL found in staged distribution")
    names: set[str] = set()
    changes = {}
    for record in site.glob("*.dist-info/RECORD"):
        if record.resolve(strict=True) != record:
            raise ValueError("Unexpected redirected distribution metadata")
        with record.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.reader(stream))
        kept = []
        for row in rows:
            match = re.fullmatch(
                r"(?:\.\./\.\./)?(?:bin|Scripts)/([\w.+-]+\.exe)", row[0], re.I
            )
            if match:
                names.add(match[1])
            else:
                kept.append(row)
        if len(kept) != len(rows):
            changes[record] = kept
    for folder in (site / "bin", site / "Scripts"):
        if not folder.exists():
            continue
        if folder.resolve(strict=True) != folder:
            raise ValueError("Unexpected redirected launcher directory")
        for launcher in folder.iterdir():
            if (
                launcher.name not in names
                or launcher.is_symlink()
                or not launcher.is_file()
            ):
                raise ValueError("Unexpected file in staged launcher directory")
            launcher.unlink()
        folder.rmdir()
    for record, rows in changes.items():
        with record.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(rows)


def collect_staged_distributions(site_packages_dir: Path) -> list[dict[str, str]]:
    """Read exact installed distributions from ``.dist-info/METADATA``."""
    distributions: list[dict[str, str]] = []
    for meta_path in sorted(site_packages_dir.glob("*.dist-info/METADATA")):
        text = meta_path.read_text(encoding="utf-8", errors="replace")
        name_m = _METADATA_NAME_RE.search(text)
        ver_m = _METADATA_VERSION_RE.search(text)
        name = name_m.group(1).strip() if name_m else meta_path.parent.name
        version = ver_m.group(1).strip() if ver_m else ""
        distributions.append(
            {
                "name": name,
                "normalized_name": normalize_name(name),
                "version": version,
                "metadata_sha256": sha256_file(meta_path),
            }
        )
    distributions.sort(key=lambda item: (item["normalized_name"], item["version"]))
    return distributions


def emit_staging_manifest(
    *,
    output_path: Path,
    app_version: str,
    lock_path: Path,
    staging_dir: Path,
    wheel_dir: Path,
    python_zip: Path,
    poppler_zip: Path,
    chi_sim_file: Path,
    tesseract_manifest_path: Path,
    build_tools_dir: Path | None = None,
    extras: tuple[str, ...] = ("ui", "ocr"),
) -> dict[str, Any]:
    """Verify staged site-packages/runtime and emit normalized ``staging-manifest.json``."""
    packages = resolve_locked_packages(lock_path, extras=extras)
    wheelhouse_info = verify_wheelhouse(wheel_dir, packages, require_project_wheel=True)

    site_packages = staging_dir / "python" / "Lib" / "site-packages"
    if not site_packages.is_dir():
        raise RuntimeError(f"Staged site-packages not found: {site_packages}")

    staged_dists = collect_staged_distributions(site_packages)
    staged_dist_map = {d["normalized_name"]: d["version"] for d in staged_dists}
    for pkg in packages:
        staged_ver = staged_dist_map.get(pkg.normalized_name)
        if staged_ver != pkg.version:
            raise RuntimeError(
                f"Staged distribution mismatch for {pkg.name}: "
                f"expected {pkg.version} from uv.lock, got {staged_ver!r}"
            )
    if staged_dist_map.get("aletheia-nexus") != app_version:
        raise RuntimeError(
            f"Staged aletheia-nexus version mismatch: expected {app_version!r}, "
            f"got {staged_dist_map.get('aletheia-nexus')!r}"
        )

    an_pkg_dir = site_packages / "aletheia_nexus"
    an_py_files: list[dict[str, Any]] = []
    if an_pkg_dir.is_dir():
        for py_file in sorted(an_pkg_dir.rglob("*.py")):
            rel = py_file.relative_to(site_packages).as_posix()
            an_py_files.append(
                {
                    "path": rel,
                    "size": py_file.stat().st_size,
                    "sha256": sha256_file(py_file),
                }
            )

    poppler_bin = staging_dir / "poppler" / "Library" / "bin"
    poppler_files = [
        {
            "path": p.relative_to(staging_dir).as_posix(),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in sorted(poppler_bin.rglob("*"))
        if p.is_file()
    ]

    tesseract_stage = staging_dir / "tesseract"
    tesseract_verified = verify_tesseract_dir(
        tesseract_stage,
        tesseract_manifest_path,
        chi_sim_path=tesseract_stage / "tessdata" / "chi_sim.traineddata",
    )

    pth_path = staging_dir / "python" / "python312._pth"
    build_tool_wheels: list[dict[str, Any]] = []
    if build_tools_dir is not None and build_tools_dir.is_dir():
        for whl in sorted(build_tools_dir.glob("*.whl")):
            build_tool_wheels.append(
                {
                    "filename": whl.name,
                    "size": whl.stat().st_size,
                    "sha256": sha256_file(whl),
                }
            )

    all_staged_files = [p for p in staging_dir.rglob("*") if p.is_file()]
    manifest: dict[str, Any] = {
        "schema": "aletheia-nexus/windows-staging-manifest/v1",
        "app_version": app_version,
        "uv_lock_sha256": sha256_file(lock_path),
        "extras": list(extras),
        "target": {
            "python_version": "3.12",
            "python_full_version": "3.12.10",
            "platform": "win_amd64",
            "abi": "cp312",
        },
        "assets": {
            "python_embed": {
                "version": "3.12.10",
                "filename": python_zip.name,
                "size": python_zip.stat().st_size,
                "sha256": sha256_file(python_zip),
                "pth_sha256": sha256_file(pth_path) if pth_path.is_file() else None,
            },
            "poppler": {
                "tag": "v26.09.0-0",
                "filename": poppler_zip.name,
                "size": poppler_zip.stat().st_size,
                "sha256": sha256_file(poppler_zip),
                "staged_file_count": len(poppler_files),
                "staged_files": poppler_files,
            },
            "chi_sim_traineddata": {
                "filename": chi_sim_file.name,
                "size": chi_sim_file.stat().st_size,
                "sha256": sha256_file(chi_sim_file),
            },
            "tesseract": tesseract_verified,
            "build_tools": build_tool_wheels,
        },
        "wheelhouse": wheelhouse_info,
        "staged_distributions": staged_dists,
        "aletheia_nexus_runtime_py": {
            "file_count": len(an_py_files),
            "files": an_py_files,
        },
        "launchers": [
            {
                "path": name,
                "size": (staging_dir / name).stat().st_size,
                "sha256": sha256_file(staging_dir / name),
            }
            for name in ("launch_workbench.cmd", "aletheia-nexus.cmd", "LICENSE")
            if (staging_dir / name).is_file()
        ],
        "staging_files_summary": {
            "total_files": len(all_staged_files),
            "total_bytes": sum(p.stat().st_size for p in all_staged_files),
        },
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return manifest


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resolve and verify Windows cp312/win_amd64 dependencies from uv.lock."
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=Path("uv.lock"),
        help="Path to uv.lock",
    )
    parser.add_argument(
        "--extras",
        default="ui,ocr",
        help="Comma-separated extras to resolve (default: ui,ocr)",
    )
    parser.add_argument("--requirements-out", type=Path, default=None)
    parser.add_argument("--manifest-out", type=Path, default=None)
    parser.add_argument("--normalize-staged-launchers", type=Path)
    parser.add_argument("--purge-stale", type=Path, default=None)
    parser.add_argument("--verify-wheelhouse", type=Path, default=None)
    parser.add_argument("--no-require-project-wheel", action="store_true")
    parser.add_argument("--verify-tesseract", type=Path, default=None)
    parser.add_argument("--tesseract-manifest", type=Path, default=None)
    parser.add_argument("--chi-sim-file", type=Path, default=None)
    parser.add_argument("--emit-staging-manifest", type=Path, default=None)
    parser.add_argument("--app-version", default="")
    parser.add_argument("--staging-dir", type=Path, default=None)
    parser.add_argument("--wheel-dir", type=Path, default=None)
    parser.add_argument("--python-zip", type=Path, default=None)
    parser.add_argument("--poppler-zip", type=Path, default=None)
    parser.add_argument("--build-tools-dir", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    extras = tuple(e.strip() for e in args.extras.split(",") if e.strip())

    packages = resolve_locked_packages(args.lock_file, extras=extras)

    if args.normalize_staged_launchers is not None:
        normalize_staged_launchers(args.normalize_staged_launchers)

    if args.requirements_out is not None:
        args.requirements_out.parent.mkdir(parents=True, exist_ok=True)
        args.requirements_out.write_text(
            format_requirements_txt(packages, extras=extras),
            encoding="utf-8",
        )

    if args.manifest_out is not None:
        args.manifest_out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "aletheia-nexus/windows-wheelhouse-lock/v1",
            "uv_lock_sha256": sha256_file(args.lock_file),
            "extras": list(extras),
            "target": {
                "python_version": "3.12",
                "python_full_version": "3.12.10",
                "platform": "win_amd64",
                "abi": "cp312",
            },
            "package_count": len(packages),
            "packages": [asdict(pkg) for pkg in packages],
        }
        args.manifest_out.write_text(
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    if args.purge_stale is not None:
        removed = purge_stale_wheels(args.purge_stale, packages)
        if removed:
            print(f"Purged {len(removed)} stale wheel(s): {', '.join(removed)}")

    if args.verify_wheelhouse is not None:
        summary = verify_wheelhouse(
            args.verify_wheelhouse,
            packages,
            require_project_wheel=not args.no_require_project_wheel,
        )
        print(
            f"Verified {summary['third_party_count']} locked third-party wheel(s) against uv.lock"
        )

    if args.verify_tesseract is not None:
        if args.tesseract_manifest is None:
            raise SystemExit("--tesseract-manifest is required with --verify-tesseract")
        tess_info = verify_tesseract_dir(
            args.verify_tesseract,
            args.tesseract_manifest,
            chi_sim_path=args.chi_sim_file,
        )
        print(
            f"Verified Tesseract {tess_info['version']} ({tess_info['verified_file_count']} pinned files)"
        )

    if args.emit_staging_manifest is not None:
        required = (
            args.app_version,
            args.staging_dir,
            args.wheel_dir,
            args.python_zip,
            args.poppler_zip,
            args.chi_sim_file,
            args.tesseract_manifest,
        )
        if any(not item for item in required):
            raise SystemExit(
                "--emit-staging-manifest requires --app-version, --staging-dir, "
                "--wheel-dir, --python-zip, --poppler-zip, --chi-sim-file, and --tesseract-manifest"
            )
        assert args.staging_dir is not None
        assert args.wheel_dir is not None
        assert args.python_zip is not None
        assert args.poppler_zip is not None
        assert args.chi_sim_file is not None
        assert args.tesseract_manifest is not None
        manifest = emit_staging_manifest(
            output_path=args.emit_staging_manifest,
            app_version=args.app_version,
            lock_path=args.lock_file,
            staging_dir=args.staging_dir,
            wheel_dir=args.wheel_dir,
            python_zip=args.python_zip,
            poppler_zip=args.poppler_zip,
            chi_sim_file=args.chi_sim_file,
            tesseract_manifest_path=args.tesseract_manifest,
            build_tools_dir=args.build_tools_dir,
            extras=extras,
        )
        print(
            f"Emitted staging manifest: {args.emit_staging_manifest} "
            f"({manifest['staging_files_summary']['total_files']} staged files, "
            f"{manifest['aletheia_nexus_runtime_py']['file_count']} AN runtime .py files)"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
