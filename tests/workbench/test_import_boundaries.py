import asyncio
import importlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from aletheia_nexus.cli import entrypoint
from aletheia_nexus.workbench.security import LoopbackGuard


@pytest.mark.parametrize("transport", ["http", "websocket"])
@pytest.mark.parametrize(
    "headers,allowed",
    [
        ({"host": "127.0.0.1:8080"}, True),
        ({"host": "localhost:8080", "origin": "http://localhost:8080"}, True),
        ({"host": "127.0.0.1:8080", "origin": "https://attacker.test"}, False),
        ({"host": "attacker.test:8080"}, False),
        ({"host": "127.0.0.1:8080", "sec-fetch-site": "cross-site"}, False),
        ({"host": "127.0.0.1:8080", "origin": "null"}, False),
    ],
)
def test_http_and_websocket_origin_boundary(headers, allowed, transport):
    called, messages = [], []

    async def inner(scope, receive, send):
        called.append(True)
        if scope.get("path"):
            assert await receive() == handshake
            assert await receive() == disconnect

    async def send(message):
        messages.append(message)

    guard = LoopbackGuard(inner, port=8080)
    asyncio.run(
        guard(
            {
                "type": transport,
                "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
            },
            None,
            send,
        )
    )
    assert bool(called) == allowed
    if not allowed:
        assert messages[0].get("status", messages[0].get("code")) in {403, 1008}
        return

    scope = {
        "type": transport,
        "path": "/_nicegui_ws/socket.io/",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
    }
    handshake = (
        {"type": "http.request", "body": b"first packet", "more_body": True}
        if transport == "http"
        else {"type": "websocket.connect"}
    )
    disconnect = {"type": transport + ".disconnect"}
    events = iter([disconnect, handshake, disconnect])

    async def receive():
        return next(events)

    asyncio.run(guard(scope, receive, send))
    assert len(called) == 1
    if transport == "http":
        assert messages[0]["status"] == 499 and messages[-1]["body"] == b""
    else:
        assert not messages
    asyncio.run(guard(scope, receive, send))
    assert len(called) == 2


def test_ui_help_keeps_existing_cli_lazy(capsys):
    with pytest.raises(SystemExit) as exc:
        entrypoint(["ui", "--help"])
    assert exc.value.code == 0
    assert "127.0.0.1" in capsys.readouterr().out


_MOVED_SERVICE_EXPORTS = {
    "settings": (
        "SCHEMA",
        "SECRET_KEY",
        "atomic_json",
        "state_directory",
        "check_preferences",
        "SettingsStore",
    ),
    "scientific_text": ("scientific_filename_text",),
    "supplement_formats": (
        "MIME_SUFFIXES",
        "reject_reference_only_archive",
        "response_filename_suffix",
        "resolve_extension",
    ),
    "supplement_interaction": ("SIWaitStopped", "SIInteraction"),
    "supplement_inventory": (
        "SCHEMA",
        "DELIVERED",
        "CLEAR",
        "candidate_id",
        "record_source",
        "record_delivery",
        "incomplete_discovery_errors",
        "reconcile_inventory",
        "reconcile_delivery",
    ),
    "supplement_markup": (
        "LIMIT",
        "MAX_LINKS",
        "SupplementMarkup",
        "structured_articles",
        "structured_links",
    ),
    "supplement_aliases": ("enrich_official_aliases",),
    "supplement_plos": ("storage_url_allowed",),
    "supplement_repositories": (
        "file_url_allowed",
        "discover_pmc_attachments",
        "discover_pmc_version_attachments",
    ),
    "supplement_figshare": (
        "API",
        "BASIS",
        "PUBLISHER_BASIS",
        "PUBLISHERS",
        "MAX_RECORDS",
        "MAX_FILES",
        "MAX_JSON_BYTES",
        "file_url_allowed",
        "discover_acs_attachments",
        "discover_publisher_attachments",
    ),
    "supplement_pages": ("expand_supplement_pages",),
    "supplements_browser": (
        "SupplementBrowserError",
        "SupplementBrowserTransport",
    ),
    "supplement_browser_repository": (
        "read_pmc_evidence",
        "read_public_manifest",
    ),
    "supplements": (
        "attachment_role",
        "discover_attachments",
        "supplement_outcome",
        "validate_downloaded_attachment",
        "discover_supplement_candidates",
        "acquire_supplements",
    ),
    "library": (
        "SCHEMA",
        "TEMPLATES",
        "FIELDS",
        "DEFAULT_VIEWS",
        "collect_import_paths",
        "LibraryService",
    ),
    "standalone_supplements": (
        "SCHEMA",
        "ROOT",
        "ROLES",
        "StandaloneSupplementService",
    ),
    "acquisition_input": (
        "is_bracket_group",
        "parse_text_input",
        "structured_entries",
        "build_input_preview",
        "normalize_request",
    ),
    "input_normalization": (
        "MAX_INPUT_CHARACTERS",
        "MAX_INPUT_BYTES",
        "MAX_OUTPUT_TOKENS",
        "STRATEGY",
        "DEFAULT_OPTIONS",
        "NORMALIZATION_PROMPT",
        "RESPONSE_SCHEMA",
        "input_normalization_options",
        "normalization_options",
        "validate_input_text",
        "InputNormalizationService",
    ),
}


@pytest.mark.parametrize("module_name,symbols", sorted(_MOVED_SERVICE_EXPORTS.items()))
def test_workbench_shims_reexport_and_alias_services(module_name, symbols):
    wb_mod = importlib.import_module(f"aletheia_nexus.workbench.{module_name}")
    svc_mod = importlib.import_module(f"aletheia_nexus.services.{module_name}")
    assert wb_mod is svc_mod
    assert set(symbols).issubset(set(svc_mod.__all__))
    for symbol in symbols:
        assert getattr(wb_mod, symbol) is getattr(svc_mod, symbol)


def test_storage_paths_and_acquisition_reexports():
    import aletheia_nexus.services.acquisition_input as svc_input
    import aletheia_nexus.services.storage_paths as svc_paths
    import aletheia_nexus.storage_paths as root_paths
    import aletheia_nexus.workbench.acquisition as wb_acq

    for symbol in (
        "user_data_dir",
        "StoragePaths",
        "PathPreferences",
        "relocate_path",
        "relocate_values",
    ):
        assert getattr(svc_paths, symbol) is getattr(root_paths, symbol)
    assert wb_acq.normalize_request is svc_input.normalize_request


def test_monkeypatch_on_workbench_shim_applies_to_services(monkeypatch):
    import aletheia_nexus.services.library as svc_library
    import aletheia_nexus.workbench.library as wb_library

    marker = object()
    monkeypatch.setattr(wb_library, "collect_import_paths", marker)
    assert svc_library.collect_import_paths is marker


def test_normalize_request_coerces_sequence_fields_defensively():
    from dataclasses import fields

    from aletheia_nexus.core.paper_request import PaperRequest
    from aletheia_nexus.services.acquisition_input import normalize_request

    payload = {
        "doi": "10.1000/test-seed",
        "authors": "Alice; Bob",
        "tags": ["tag-a", "tag-b"],
    }
    request_fields = {f.name for f in fields(PaperRequest)}
    if "seed_urls" in request_fields:
        payload["seed_urls"] = "https://example.org/1.pdf; https://example.org/2.pdf"
    if "publication_type" in request_fields:
        payload["publication_type"] = "Thesis"

    req = normalize_request(payload)
    assert req.authors == ("Alice", "Bob")
    assert req.tags == ("tag-a", "tag-b")
    if "seed_urls" in request_fields:
        assert req.seed_urls == (
            "https://example.org/1.pdf",
            "https://example.org/2.pdf",
        )
    if "publication_type" in request_fields:
        assert req.publication_type == "thesis"


def test_headless_entries_and_helpers_run_without_nicegui(tmp_path):
    script = """
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.modules["nicegui"] = None

import aletheia_nexus.browser_awake_cli as browser_awake_cli
import aletheia_nexus.cli as cli
import aletheia_nexus.content.export
import aletheia_nexus.core.atomic
import aletheia_nexus.core.diagnostics
import aletheia_nexus.core.logging_utils
import aletheia_nexus.mcp_server as mcp_server
import aletheia_nexus.processing.engine
import aletheia_nexus.processing_cli as processing_cli
import aletheia_nexus.research_acquisition as research_acquisition
import aletheia_nexus.research_ask as research_ask
import aletheia_nexus.services as services
import aletheia_nexus.services.input_normalization
import aletheia_nexus.si_cli as si_cli
import aletheia_nexus.storage_paths as storage_paths
import aletheia_nexus.ui_cli as ui_cli
import aletheia_nexus.workbench as workbench
import aletheia_nexus.workbench.acquisition_workflow
import aletheia_nexus.workbench.defaults
import aletheia_nexus.workbench.jobs
import aletheia_nexus.workbench.normalization_api
import aletheia_nexus.workbench.settings
from aletheia_nexus.research_app import ResearchApplication
from aletheia_nexus.services.acquisition_input import normalize_request
from aletheia_nexus.services.input_normalization import InputNormalizationService
from aletheia_nexus.services.library import LibraryService
from aletheia_nexus.services.standalone_supplements import StandaloneSupplementService

for mod_name in services.__all__:
    __import__(f"aletheia_nexus.services.{mod_name}")

root = Path(sys.argv[1])
lib_dir = root / "library"
ws_dir = root / "workspace"
lib_dir.mkdir(parents=True, exist_ok=True)
ws_dir.mkdir(parents=True, exist_ok=True)

resolved = storage_paths.PathPreferences(root).resolve(library=lib_dir, workspace=ws_dir)
lib = LibraryService(resolved.library, resolved.library_state_dir)
scan_res = lib.scan()
si_res = StandaloneSupplementService(lib).list()
norm_svc = InputNormalizationService(resolved.workspace)
req = normalize_request(
    {"doi": "10.1000/isolated", "authors": "Alice; Bob", "tags": "t1; t2"}
)
plan = research_acquisition.public_acquisition_plan(
    SimpleNamespace(workspace=ws_dir),
    {"papers": [{"doi": "10.1000/isolated"}]},
)

app = ResearchApplication([lib_dir], ws_dir)
try:
    app.library = lib
    app.storage_paths = resolved.strings()
finally:
    app.close()

for fn, args in (
    (cli.entrypoint, ["--help"]),
    (si_cli.main, ["--help"]),
    (processing_cli.main, ["--help"]),
    (research_ask.main, ["ask", "--help"]),
    (browser_awake_cli.main, ["--help"]),
    (ui_cli.main, ["--help"]),
    (mcp_server.main, ["--help"]),
):
    try:
        fn(args)
    except SystemExit as exc:
        assert exc.code == 0, (fn, exc.code)

assert ui_cli.main(["--no-open"]) == 2

assert sys.modules["nicegui"] is None
assert "fastapi" not in sys.modules
assert "aletheia_nexus.workbench.web" not in sys.modules
assert not hasattr(workbench, "web")
print(json.dumps({
    "total": scan_res["total"],
    "pending": si_res["pending"],
    "authors": list(req.authors),
    "tags": list(req.tags),
    "plan_count": len(plan["payload"]["papers"]),
    "norm_dir": str(norm_svc.directory),
}))
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script, str(tmp_path)],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["total"] == 0
    assert payload["pending"] == 0
    assert payload["authors"] == ["Alice", "Bob"]
    assert payload["tags"] == ["t1", "t2"]
    assert payload["plan_count"] == 1


def test_headless_entries_never_attempt_nicegui_lookup_via_metapath_and_alias_order():
    script = """
import importlib
import importlib.abc
import sys

attempts = []

class BlockNiceGUI(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if (
            fullname == "nicegui"
            or fullname.startswith("nicegui.")
            or fullname == "aletheia_nexus.workbench.web"
            or fullname.startswith("aletheia_nexus.workbench.web.")
        ):
            attempts.append(fullname)
            raise ImportError(f"blocked: {fullname}")
        return None

sys.meta_path.insert(0, BlockNiceGUI())

import aletheia_nexus.browser_awake_cli
import aletheia_nexus.cli
import aletheia_nexus.content.export
import aletheia_nexus.core.atomic
import aletheia_nexus.core.diagnostics
import aletheia_nexus.core.logging_utils
import aletheia_nexus.mcp_server
import aletheia_nexus.processing.engine
import aletheia_nexus.processing_cli
import aletheia_nexus.research_acquisition
import aletheia_nexus.research_ask
import aletheia_nexus.services as services
import aletheia_nexus.services.input_normalization
import aletheia_nexus.si_cli
import aletheia_nexus.storage_paths
import aletheia_nexus.ui_cli
import aletheia_nexus.workbench as workbench
import aletheia_nexus.workbench.acquisition_workflow
import aletheia_nexus.workbench.defaults
import aletheia_nexus.workbench.jobs
import aletheia_nexus.workbench.normalization_api
import aletheia_nexus.workbench.settings

for mod_name in services.__all__:
    svc = importlib.import_module(f"aletheia_nexus.services.{mod_name}")
    if mod_name != "storage_paths":
        wb = getattr(workbench, mod_name)
        assert wb is svc, mod_name
        assert sys.modules[f"aletheia_nexus.workbench.{mod_name}"] is svc

assert "fastapi" not in sys.modules
assert attempts == [], f"Unexpected lazy import attempts: {attempts}"
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_ui_extra_includes_browser_python_dependency_but_core_stays_optional():
    project = tomllib.loads(
        (Path(__file__).parents[2] / "pyproject.toml").read_text("utf-8")
    )["project"]
    extras = project["optional-dependencies"]
    assert extras["browser"][0] in extras["ui"]
    assert all(
        "playwright" not in dep.lower() and "nicegui" not in dep.lower()
        for dep in project["dependencies"]
    )


@pytest.mark.parametrize("stdio_encoding", ["utf-8", "cp1252:strict"])
def test_core_cli_help_does_not_load_nicegui_or_playwright(stdio_encoding):
    code = """
import importlib.abc,sys,json
class BlockOptional(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in {'nicegui','playwright'}:
   raise ImportError('Optional UI/browser unavailable in core test')
sys.meta_path.insert(0,BlockOptional())
from aletheia_nexus.cli import entrypoint
try: entrypoint(['--help'])
except SystemExit as exc: assert exc.code==0
assert not {'nicegui','playwright'} & set(sys.modules)
print(json.dumps({'core_lazy':True}))
"""
    environment = {**os.environ, "PYTHONIOENCODING": stdio_encoding}
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
        check=True,
    )
    assert "溯光" in result.stdout and "Aletheia Nexus" in result.stdout
    assert json.loads(result.stdout.splitlines()[-1]) == {"core_lazy": True}
