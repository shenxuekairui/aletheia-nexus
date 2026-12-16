"""First-use UI choices are useful, opt-in for costs, and isolated from CLI."""

import re
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
from an_testkit.pdf import write_pdf

from aletheia_nexus.ui_cli import create_context
from aletheia_nexus.workbench import defaults
from aletheia_nexus.workbench.acquisition import _options, get_acquisition_defaults
from aletheia_nexus.workbench.defaults import ui_workflow_defaults
from aletheia_nexus.workbench.labels import PARAMETER_HELP, PARAMETER_LABELS
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.research import WorkbenchResearch
from aletheia_nexus.workbench.research_defaults import research_defaults
from aletheia_nexus.workbench.settings import SettingsStore
from aletheia_nexus.workbench.translation import DEFAULT_OPTIONS, TranslationService


def test_new_ui_uses_public_first_visible_institution_fallback_without_api_consent(
    monkeypatch,
):
    original = get_acquisition_defaults()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "not-an-authorization")
    monkeypatch.setenv("ELSEVIER_API_KEY", "not-an-authorization")
    ui = defaults.ui_acquisition_defaults()
    checked = _options(ui)
    assert checked["public_only"] is False and checked["browser_enabled"] is True
    assert checked["auto_official_api"] is False
    assert (
        checked["interaction_policy"] == "wait" and checked["interaction_timeout"] == 0
    )
    assert checked["bulk_interval"] == 1 and checked["include_si"] is True
    assert checked["resume"] is True and checked["max_item_attempts"] == 1
    browser = checked["browser"]
    assert browser["headless"] is False and browser["interactive"] is True
    assert browser["channel"] is None and browser["launch_mode"] == "auto"
    assert browser["use_system_proxy"] is None and browser["direct_connection"] is False
    assert (
        browser["profile_name"] == "human-handoff" and browser["profile_root"] is None
    )
    assert browser["cdp_endpoint"] is None
    assert get_acquisition_defaults() == original
    assert original["public_only"] is True and original["browser_enabled"] is False
    ui["browser"]["profile_name"] = "changed-only-in-caller"
    assert (
        defaults.ui_acquisition_defaults()["browser"]["profile_name"] == "human-handoff"
    )


def test_new_workflow_parses_natively_without_enabling_ocr_or_paid_titles():
    from aletheia_nexus.workbench.acquisition_workflow import (
        acquisition_workflow_preferences,
    )
    from aletheia_nexus.workbench.research import WorkbenchResearch

    workflow = acquisition_workflow_preferences(defaults.ui_workflow_defaults())
    assert workflow["auto_parse"] is True
    assert workflow["template"] == "{year}-{journal}-{title_zh}"
    assert workflow["title_translation"]["enabled"] is False
    parser = WorkbenchResearch.parser_options()
    assert parser["ocr"] is False and parser["new_version"] is False
    assert parser["max_pages"] == 2000 and parser["max_blocks"] == 200000
    assert "consent" not in workflow["title_translation"]


def test_bootstrap_is_persistent_and_does_not_rewrite_existing_defaults_or_presets(
    tmp_path,
):
    settings = SettingsStore(tmp_path)
    settings.save_preset(
        "acquisition", "仅公开", {"public_only": True, "browser_enabled": False}
    )
    preset = deepcopy(settings.presets("acquisition"))
    result = defaults.bootstrap_ui_defaults(settings)
    assert result["initialized"] == ["acquisition", "acquisition_workflow"]
    assert SettingsStore(tmp_path).get("acquisition")["browser_enabled"] is True
    assert SettingsStore(tmp_path).get("acquisition_workflow")["auto_parse"] is True
    first = settings.path.read_bytes()
    assert defaults.bootstrap_ui_defaults(settings)["initialized"] == []
    assert settings.path.read_bytes() == first
    assert settings.presets("acquisition") == preset


@pytest.mark.parametrize(
    "saved",
    [{}, None, {"public_only": True, "browser_enabled": False}, {"timeout": 12}],
)
def test_any_explicit_saved_acquisition_section_is_preserved(tmp_path, saved):
    settings = SettingsStore(tmp_path)
    settings.set("acquisition", saved)
    settings.set("acquisition_workflow", {"auto_parse": False, "folder": "旧分类"})
    before = settings.path.read_bytes()
    assert defaults.bootstrap_ui_defaults(settings)["initialized"] == []
    assert settings.path.read_bytes() == before
    assert settings.get("acquisition") == saved
    assert settings.get("acquisition_workflow") == {
        "auto_parse": False,
        "folder": "旧分类",
    }


def test_context_initializes_ui_preferences_without_starting_browser_or_model(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access.browser import BrowserSession
    from aletheia_nexus.processing.provider import DeepSeekProvider

    def forbidden(*_, **__):
        pytest.fail("Context bootstrap must not start browsers or model requests")

    monkeypatch.setattr(BrowserSession, "_ensure_started", forbidden)
    monkeypatch.setattr(DeepSeekProvider, "generate", forbidden)
    context = create_context(tmp_path / "library", tmp_path / "workspace")
    try:
        assert context.settings.get("acquisition")["public_only"] is False
        assert context.settings.get("acquisition_workflow")["auto_parse"] is True
        assert context.jobs.list() == []
    finally:
        context.jobs.close(wait=True)
        context.research.close()


def test_first_use_wait_is_unlimited_at_real_acquisition_adapter_boundary(
    tmp_path, monkeypatch
):
    from aletheia_nexus.acquire.access import batch
    from aletheia_nexus.acquire.access.browser import BrowserSession
    from aletheia_nexus.acquire.access.models import ChallengeKind, ChallengeReport
    from aletheia_nexus.workbench.acquisition import AcquisitionService

    observed = []

    class Context:
        def checkpoint(self, *, pump=None):
            pass

        def progress(self, *args, **kwargs):
            pass

        def record(self, *args, **kwargs):
            pass

        def should_skip(self, *args):
            return False

        def wait_interaction(self, details, *, timeout, pump=None):
            pytest.fail("Automatic first-use waiting must not block on a UI click")

        def begin_interaction(self, details):
            observed.append((details, None))

        def poll_interaction(self, *, pump=None):
            return "skip"

        def finish_interaction(self, resolution):
            pass

    def forbidden(*args, **kwargs):
        pytest.fail("This deterministic test must not launch a browser")

    def fetch(request, *, browser_session, **kwargs):
        assert browser_session.config.headless is False
        assert browser_session.config.interactive is True
        assert browser_session.config.wait_for_interaction is True
        browser_session.config.interaction_callback(
            ChallengeReport(ChallengeKind.AUTHENTICATION),
            "https://publisher.example/login",
        )
        browser_session.config.interaction_poll_callback(
            "poll",
            ChallengeReport(ChallengeKind.AUTHENTICATION),
            "https://publisher.example/login",
        )
        pytest.fail("An explicit user skip must leave the current attempt")

    monkeypatch.setattr(BrowserSession, "_ensure_started", forbidden)
    monkeypatch.setattr(batch, "_acquire_item", fetch)
    report = AcquisitionService(tmp_path).run(
        ["10.1000/default-login"], defaults.ui_acquisition_defaults(), Context()
    )
    assert report["items"][0]["status"] == "SKIPPED"
    assert len(observed) == 1 and observed[0][1] is None
    assert observed[0][0]["stage"] == "browser_interaction"


def test_readiness_distinguishes_dependency_detection_from_browser_and_rights(
    tmp_path, monkeypatch
):
    ui = defaults.ui_acquisition_defaults()
    before = deepcopy(ui)
    monkeypatch.setattr(defaults, "find_spec", lambda _: None)
    missing = defaults.browser_readiness(ui)
    assert (
        missing["status"] == "DEPENDENCY_MISSING"
        and missing["dependency_installed"] is False
    )
    assert (
        missing["runtime_checked"] is False
        and missing["institutional_access_verified"] is False
    )
    assert "install" in missing["install_command"]
    monkeypatch.setattr(defaults, "find_spec", lambda _: object())
    detected = defaults.browser_readiness(ui)
    assert detected["status"] == "READY_TO_ATTEMPT"
    assert (
        detected["runtime_checked"] is False
        and detected["institutional_access_verified"] is False
    )
    assert ui == before
    ui["browser"]["executable_path"] = str(tmp_path / "missing-browser.exe")
    assert defaults.browser_readiness(ui)["status"] == "EXECUTABLE_MISSING"


def test_readiness_keeps_explicit_public_and_headless_preferences(monkeypatch):
    monkeypatch.setattr(defaults, "find_spec", lambda _: object())
    public = get_acquisition_defaults()
    assert defaults.browser_readiness(public)["status"] == "DISABLED"
    ui = defaults.ui_acquisition_defaults()
    ui["browser"]["headless"] = True
    assert defaults.browser_readiness(ui)["status"] == "MANUAL_LOGIN_NOT_VISIBLE"
    assert ui["browser"]["headless"] is True


def test_browser_readiness_chinese_fields_and_custom_executable_validation(
    tmp_path, monkeypatch
):
    from an_testkit.browser_fakes import browser_path_fixture

    fake_exe = browser_path_fixture(tmp_path, monkeypatch)

    monkeypatch.setattr(defaults, "find_spec", lambda _: object())
    monkeypatch.setattr(
        defaults, "fixed_installed_browser", lambda: ("msedge", fake_exe)
    )
    monkeypatch.setattr(defaults, "fixed_portable_browser", lambda: None)

    ui = defaults.ui_acquisition_defaults()
    ready = defaults.browser_readiness(ui)
    assert ready["status"] == "READY_TO_ATTEMPT"
    assert ready["tone"] == "ok"
    assert ready["status_label"]
    assert ready["detected_executable"] == str(fake_exe)
    assert len(ready["actions"]) == 3
    assert "browser-install" in ready["actions"][2]

    # Missing installed and portable browser -> warn tone with 3-step actions
    monkeypatch.setattr(defaults, "fixed_installed_browser", lambda: None)
    missing_rt = defaults.browser_readiness(ui)
    assert missing_rt["status"] == "READY_TO_ATTEMPT"
    assert missing_rt["tone"] == "warn"
    assert missing_rt["detected_executable"] is None
    assert len(missing_rt["actions"]) == 3

    # Disabled mode -> neutral tone
    disabled = defaults.browser_readiness(get_acquisition_defaults())
    assert disabled["status"] == "DISABLED"
    assert disabled["tone"] == "neutral"
    assert len(disabled["actions"]) == 3

    # validate_custom_browser_executable accepts regular file, rejects missing/dir/symlink
    for invalid in ("sample.txt", "notes.exe"):
        path = tmp_path / invalid
        path.write_bytes(b"not a browser")
        with pytest.raises(ValueError, match="浏览器"):
            defaults.validate_custom_browser_executable(path)
    assert defaults.validate_custom_browser_executable("") is None
    assert defaults.validate_custom_browser_executable(None) is None
    assert defaults.validate_custom_browser_executable(str(fake_exe)) == str(fake_exe)
    with pytest.raises(ValueError, match="不存在"):
        defaults.validate_custom_browser_executable(str(tmp_path / "missing.exe"))
    with pytest.raises(ValueError, match="常规文件"):
        defaults.validate_custom_browser_executable(str(tmp_path))
    monkeypatch.setattr(defaults, "is_reparse_point", lambda p: p == fake_exe)
    with pytest.raises(ValueError, match="符号链接"):
        defaults.validate_custom_browser_executable(str(fake_exe))


def _parameter_leaves(values, prefix=""):
    for key, value in values.items():
        full = f"{prefix}.{key}" if prefix else key
        yield key, full
        if isinstance(value, dict):
            yield from _parameter_leaves(value, full)


def test_supported_parameter_names_and_explanations_are_chinese():
    for values in (
        get_acquisition_defaults(),
        WorkbenchResearch.parser_options(),
        DEFAULT_OPTIONS,
    ):
        for key, full in _parameter_leaves(values):
            title = PARAMETER_LABELS.get(full, PARAMETER_LABELS.get(key, ""))
            assert re.search(r"[\u4e00-\u9fff]", title), full
            if key not in {"model", "browser", "currency"}:
                help_text = PARAMETER_HELP.get(full, PARAMETER_HELP.get(key, ""))
                assert re.search(r"[\u4e00-\u9fff]", help_text), full


def test_allow_fake_ip_labels_and_expert_level():
    from aletheia_nexus.workbench.acquisition_labels import PARAMETER_LEVELS

    for key in ("allow_fake_ip", "browser.allow_fake_ip"):
        assert re.search(r"[\u4e00-\u9fff]", PARAMETER_LABELS[key])
        assert re.search(r"[\u4e00-\u9fff]", PARAMETER_HELP[key])
        assert PARAMETER_LEVELS[key] == "专家"


def test_new_naming_default_prefers_saved_chinese_and_falls_back_without_charges(
    tmp_path,
):
    library = LibraryService(tmp_path / "library")
    source = tmp_path / "incoming-0.pdf"
    write_pdf(source, title="Fixture title 0")
    paper = library.import_pdf(source, title="Fixture title 0")

    def forbidden(_):
        pytest.fail("Focused edit/cache tests must never send HTTP")

    service = TranslationService(
        library, tmp_path / "workspace", transport=httpx.MockTransport(forbidden)
    )
    library.update_metadata(paper["id"], year=2026, journal="Fixture journal")
    template = ui_workflow_defaults()["template"]
    before = Path(paper["pdf_path"]).read_bytes()
    fallback = library.preview_rename([paper["id"]], template)
    assert (
        fallback["items"][0]["new_name"] == "2026-Fixture journal-Fixture title 0.pdf"
    )
    service.edit(paper["id"], "人工中文标题", confirmed=True)
    chinese = library.preview_rename([paper["id"]], template)
    assert chinese["items"][0]["new_name"] == "2026-Fixture journal-人工中文标题.pdf"
    assert Path(paper["pdf_path"]).read_bytes() == before


def test_defaults_preserve_previous_ui_values_and_detach_caller_data():
    defaults_map = research_defaults()
    assert defaults_map["model"]["name"] == "deepseek-flash"
    assert defaults_map["model"]["max_retries"] == 0
    assert defaults_map["budget"]["max_calls"] == 10
    assert defaults_map["budget"]["max_cost"] == 2.0
    assert defaults_map["budget"]["max_supplement_rounds"] == 0
    assert defaults_map["planning_max_cost"] == 0.5
    supplied = {"model": {"name": "fixture-name"}, "budget": {"max_cost": 0.7}}
    before = deepcopy(supplied)
    checked = research_defaults(supplied)
    checked["model"]["name"] = "changed-return"
    assert supplied == before
    assert research_defaults()["model"]["name"] == "deepseek-flash"


@pytest.mark.parametrize(
    "value",
    [
        {"consent": True},
        {"allow_remote": True},
        {"extra_pages_authorized": True},
        {"model": {"max_retries": 4}},
        {"model": {"timeout_seconds": 0}},
        {"budget": {"max_repair_rounds": 2}},
        {"budget": {"max_supplement_rounds": 4}},
        {"budget": {"max_cost": 0}},
        {"model": {"output_cost_per_million": -1}},
        {"planning_max_cost": True},
        {"planning_max_cost": float("nan")},
        {"planning_max_cost": -1},
        {"budget": []},
    ],
)
def test_invalid_settings_and_authorization_fields_are_rejected(value):
    with pytest.raises(ValueError):
        research_defaults(value)


def test_windows_installer_packaging_invariants():
    import tomllib

    root = Path(__file__).resolve().parents[2]
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]
    assert version == "0.9.0"

    pkg_dir = root / "packaging" / "windows"
    iss = (pkg_dir / "aletheia-nexus.iss").read_text(encoding="utf-8")
    ps1 = (pkg_dir / "build_installer.ps1").read_text(encoding="utf-8")
    launch_cmd = (pkg_dir / "launch_workbench.cmd").read_text(encoding="utf-8")
    cli_cmd = (pkg_dir / "aletheia-nexus.cmd").read_text(encoding="utf-8")

    assert f'#define MyAppVersion "{version}"' in iss
    assert "PrivilegesRequired=lowest" in iss
    assert "DefaultDirName={localappdata}\\Programs\\Aletheia Nexus" in iss
    assert "溯光（Aletheia Nexus）" in iss
    assert "chrome-win64" not in iss.lower()
    assert "chrome-win64" not in ps1.lower()
    assert "playwright install" not in ps1.lower()
    assert "chi_sim.traineddata" in ps1
    assert "poppler" in ps1.lower()
    assert "3.12.10" in ps1 and "embed-amd64.zip" in ps1

    # UninstallDelete must never target user data directories
    uninstall_section = "\n".join(
        line
        for line in iss.split("[UninstallDelete]", 1)[1].splitlines()
        if line.strip() and not line.strip().startswith(";")
    )
    for forbidden in ("library", "workspace", ".aletheia-nexus", "{userprofile}"):
        assert forbidden not in uninstall_section.lower()

    for cmd_text in (launch_cmd, cli_cmd):
        # Untracked bytecode survives uninstall and blocks a clean reinstall.
        assert 'python.exe" -B -m aletheia_nexus.' in cmd_text
        assert 'set "PYTHONPATH="' in cmd_text
        assert 'set "PYTHONHOME="' in cmd_text
        assert 'set "VIRTUAL_ENV="' in cmd_text
        assert "poppler\\Library\\bin" in cmd_text
        assert "tesseract" in cmd_text
