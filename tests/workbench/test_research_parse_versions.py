"""Readable version labels must never substitute the actual material/artifact IDs."""

from pathlib import Path

import pytest
from an_testkit.workbench import research as research_fixture


@pytest.fixture(name="research")
def source_fixture(tmp_path):
    yield from research_fixture.__wrapped__(tmp_path)


def test_version_projection_has_gated_title_and_role_without_changing_identity(
    research,
):
    research.parse(["p1"])
    material = research.versions("p1")[0]
    assert material["title"] == "Alpha catalysis"
    assert material["document_role"] == "ARTICLE"
    assert material["id"] == "p1"
    document = material["versions"][0]["document"]
    assert material["active_artifact"] == document["artifact"]
    assert document["id"] == material["id"]
    pdf = Path(research.library.get("p1")["pdf_path"])
    pdf.write_bytes(pdf.read_bytes() + b" changed after the trusted version")
    with pytest.raises((ValueError, RuntimeError)):
        research.versions("p1")


def test_parse_cache_invalidates_on_parser_version_bump_while_historical_plans_stay_bound(
    research, monkeypatch
):
    import aletheia_nexus.content.parser as content_parser

    first = research.parse(["p1"])
    first_row = first["items"][0]
    first_artifact = Path(first_row["document"]["artifact"])
    first_bytes = first_artifact.read_bytes()
    assert first_row["reused"] is False

    # Same parser version & options -> reused
    second = research.parse(["p1"])
    assert second["items"][0]["reused"] is True
    assert second["items"][0]["document"]["artifact"] == str(first_artifact)

    # Freeze a historical plan pointing at the old artifact
    historical_plan = research.local_plan("历史研究绑定校验", ["p1"])
    assert historical_plan["documents"][0]["artifact"] == str(first_artifact)

    # Upgrade PARSER_VERSION -> active parse() MUST create a new immutable artifact
    # even with new_version=False, while keeping old artifact untouched in history
    monkeypatch.setattr(content_parser, "PARSER_VERSION", "3.10.99-test")
    upgraded = research.parse(["p1"])
    upgraded_row = upgraded["items"][0]
    upgraded_artifact = Path(upgraded_row["document"]["artifact"])
    assert upgraded_row["reused"] is False
    assert upgraded_artifact != first_artifact
    assert upgraded_row["parser"]["version"] == "3.10.99-test"
    assert first_artifact.read_bytes() == first_bytes

    versions = research.versions("p1")[0]["versions"]
    artifacts = [v["document"]["artifact"] for v in versions]
    assert str(first_artifact) in artifacts and str(upgraded_artifact) in artifacts
    assert versions[-1]["parser_version"] == "3.10.99-test"
    assert (
        versions[-1]["execution_fingerprint"]
        == upgraded_row["parser"]["execution_fingerprint"]
    )

    # Historical task remains bound to first_artifact; executing it never overwrites or reparses
    assert historical_plan["documents"][0]["artifact"] == str(first_artifact)
    assert research.execute(historical_plan)["status"] == "PREPARED"
    assert first_artifact.read_bytes() == first_bytes


def test_missing_derived_artifact_invalidates_cache_and_reparses_cleanly(
    research, monkeypatch
):
    import aletheia_nexus.content.parser as content_parser

    first = research.parse(["p1"])
    old_artifact = Path(first["items"][0]["document"]["artifact"])
    assert old_artifact.is_file()

    # Delete ONLY the old derived parsed artifact; original library PDF stays intact
    old_artifact.unlink()
    assert not old_artifact.exists()

    # Normal parse (new_version=False) on same version must recover by re-parsing
    recovered = research.parse(["p1"])
    rec_row = recovered["items"][0]
    assert rec_row["status"] == "PARSED"
    assert rec_row["reused"] is False
    rec_artifact = Path(rec_row["document"]["artifact"])
    assert rec_artifact.is_file() and rec_artifact != old_artifact

    # Also test after parser version bump with deleted prior derived artifact
    rec_artifact.unlink()
    monkeypatch.setattr(content_parser, "PARSER_VERSION", "3.10.100-test")
    upgraded = research.parse(["p1"])
    upg_row = upgraded["items"][0]
    assert upg_row["status"] == "PARSED"
    assert upg_row["reused"] is False
    assert upg_row["parser"]["version"] == "3.10.100-test"
    assert Path(upg_row["document"]["artifact"]).is_file()
